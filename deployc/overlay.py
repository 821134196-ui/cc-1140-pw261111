"""Environment overlays: ``set`` / ``delete`` / ``lock`` operations.

An overlay is a YAML document whose top level holds any of::

    name: test-env              # optional; defaults to the file stem
    set:
      app.replicas: 2
      app.timeout: 30
    delete:
      - db.legacy_dsn
    lock:
      feature.rollout: 0.5

Every key under ``set`` / ``lock`` and every item under ``delete`` is a
dotted *leaf* path.  Entries are applied in document order; each carries a
provenance record naming this overlay, its file, and the exact line/column
of the entry, so conflict reports can say precisely which line of which
overlay pushed which value.

``lock`` means "pin": the value must not be changed by later layers, must
not be deleted, and must not be removed by a template migration.  A lock
whose pinned value equals the current value still asserts that protection.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .errors import InputError
from .miniyaml import Node, parse_text
from .model import Prov
from .paths import MISSING, parse_path

OPS = ("set", "delete", "lock")


@dataclass
class OverlayOp:
    path: str
    op: str  # set | delete | lock
    value: Any
    prov: Prov
    line: int
    col: int

    def describe(self) -> str:
        return f"{self.op} {self.path}" + (
            "" if self.op == "delete" else f" = {self.value!r}"
        )


@dataclass
class Overlay:
    name: str
    file: str
    text: str
    ops: list[OverlayOp]

    @property
    def role(self) -> str:
        return f"overlay:{self.name}"

    def leaves(self) -> dict[str, Any]:
        """Simple value view (last write wins), ignoring locks/deletes."""
        out: dict[str, Any] = {}
        for op in self.ops:
            if op.op == "delete":
                out.pop(op.path, None)
            else:
                out[op.path] = op.value
        return out

    def provs(self) -> dict[str, Prov]:
        out: dict[str, Prov] = {}
        for op in self.ops:
            if op.op == "delete":
                out.pop(op.path, None)
            else:
                out[op.path] = op.prov
        return out


def overlay_from_text(text: str, source: str, default_name: str | None = None) -> Overlay:
    node = parse_text(text, source=source)
    root = node.value
    if root is None:
        root = {}
    if not isinstance(root, dict):
        raise InputError("overlay root must be a mapping", file=source, line=node.line)
    unknown = set(root) - {"name", "set", "delete", "lock"}
    if unknown:
        raise InputError(
            f"overlay has unknown top-level keys: {sorted(unknown)}",
            file=source,
            line=node.locate(tuple(sorted(unknown)[0]))[0],
        )
    name = root.get("name", default_name)
    if name is None:
        stem = Path(source).stem
        name = stem
    if not isinstance(name, str) or not name.strip():
        raise InputError(
            "'name' must be a non-empty string",
            file=source,
            line=node.locate(("name",))[0],
        )
    role = f"overlay:{name}"
    ops: list[OverlayOp] = []

    set_block = root.get("set", MISSING)
    if set_block is not MISSING:
        if not isinstance(set_block, dict):
            raise InputError(
                "'set' must be a mapping of dotted path -> value",
                file=source,
                line=node.locate(("set",))[0],
            )
        for path, value in set_block.items():
            _check_path(path, node, source, ("set", path))
            line, col = node.locate(("set", path))
            ops.append(
                OverlayOp(
                    path=path,
                    op="set",
                    value=value,
                    prov=Prov(role=role, file=source, line=line, col=col, op="set"),
                    line=line,
                    col=col,
                )
            )

    delete_block = root.get("delete", MISSING)
    if delete_block is not MISSING:
        if isinstance(delete_block, dict):
            items: list[tuple[str, str | None]] = []
            for path, reason in delete_block.items():
                if reason is not None and not isinstance(reason, str):
                    raise InputError(
                        f"delete reason for {path!r} must be a string",
                        file=source,
                        line=node.locate(("delete", path))[0],
                    )
                items.append((path, reason))
        elif isinstance(delete_block, list):
            items = []
            for index, item in enumerate(delete_block):
                if not isinstance(item, str) or not item:
                    raise InputError(
                        "delete items must be non-empty dotted paths",
                        file=source,
                        line=node.locate(("delete", str(index)))[0],
                    )
                items.append((item, None))
        else:
            raise InputError(
                "'delete' must be a list of paths or a mapping path -> reason",
                file=source,
                line=node.locate(("delete",))[0],
            )
        for path, reason in items:
            seg = path if isinstance(delete_block, dict) else items.index((path, reason))
            key = path if isinstance(delete_block, dict) else str(seg)
            _check_path(path, node, source, ("delete", key))
            line, col = node.locate(("delete", key))
            ops.append(
                OverlayOp(
                    path=path,
                    op="delete",
                    value=MISSING,
                    prov=Prov(
                        role=role,
                        file=source,
                        line=line,
                        col=col,
                        op="delete",
                        note=reason,
                    ),
                    line=line,
                    col=col,
                )
            )

    lock_block = root.get("lock", MISSING)
    if lock_block is not MISSING:
        if not isinstance(lock_block, dict):
            raise InputError(
                "'lock' must be a mapping of dotted path -> pinned value",
                file=source,
                line=node.locate(("lock",))[0],
            )
        for path, value in lock_block.items():
            _check_path(path, node, source, ("lock", path))
            line, col = node.locate(("lock", path))
            ops.append(
                OverlayOp(
                    path=path,
                    op="lock",
                    value=value,
                    prov=Prov(role=role, file=source, line=line, col=col, op="lock"),
                    line=line,
                    col=col,
                )
            )

    if not ops:
        raise InputError(
            "overlay has no set, delete, or lock entries",
            file=source,
            line=node.line,
        )
    ops.sort(key=lambda op: (op.line, op.col))
    return Overlay(name=name, file=source, text=text, ops=ops)


def _check_path(path: Any, node: Node, source: str, where: tuple[str, ...]) -> None:
    if not isinstance(path, str):
        raise InputError("overlay paths must be strings", file=source)
    try:
        parse_path(path)
    except InputError as exc:
        raise InputError(
            exc.message, file=source, line=node.locate(where)[0]
        ) from None
    for other in ("set", "delete", "lock"):
        pass


def load_overlay(path: str, name: str | None = None) -> Overlay:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise InputError("file not found", file=path) from None
    except OSError as exc:
        raise InputError(str(exc), file=path) from None
    return overlay_from_text(text, source=path, default_name=name)


def ops_by_path(overlays: Iterable[Overlay]) -> dict[str, list[OverlayOp]]:
    grouped: dict[str, list[OverlayOp]] = {}
    for overlay in overlays:
        for op in overlay.ops:
            grouped.setdefault(op.path, []).append(op)
    return grouped
