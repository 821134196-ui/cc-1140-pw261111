"""Config values, provenance, and canonical hashing."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .errors import InputError
from .paths import flatten, unflatten, parse_path


@dataclass(frozen=True)
class Prov:
    """Where a value came from.

    ``role`` names the input layer ("template", "prev-template",
    "overlay:<env>", or "artifact:<id>" for values inherited from an
    artifact's embedded snapshot).  ``op`` is the operation that produced
    the value: set / split / delete / lock / keep.
    """

    role: str
    file: str | None = None
    line: int | None = None
    col: int | None = None
    op: str = "set"
    note: str | None = None

    def describe(self) -> str:
        parts = [self.role]
        if self.file:
            loc = self.file
            if self.line is not None:
                loc = f"{loc}:{self.line}"
                if self.col is not None:
                    loc = f"{loc}:{self.col}"
            parts.append(loc)
        parts.append(self.op)
        if self.note:
            parts.append(self.note)
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role, "op": self.op}
        for key in ("file", "line", "col", "note"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        return out


@dataclass
class Entry:
    """A config leaf plus its provenance."""

    value: Any
    prov: Prov

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "source": self.prov.to_dict()}


@dataclass
class Layer:
    """A flattened layer: leaf path -> entry, with the original tree."""

    name: str
    entries: dict[str, Entry] = field(default_factory=dict)
    tree: dict[str, Any] | None = None

    def paths(self) -> Iterable[str]:
        return self.entries.keys()

    def tree_value(self) -> dict[str, Any]:
        if self.tree is not None:
            return self.tree
        return unflatten({path: entry.value for path, entry in self.entries.items()})

    @classmethod
    def from_tree(cls, tree: Mapping[str, Any], prov_for: Any, name: str = "") -> "Layer":
        leaves = flatten(tree)
        entries: dict[str, Entry] = {}
        for path, value in leaves.items():
            entries[path] = Entry(value=value, prov=prov_for(path))
        return cls(name=name, entries=entries, tree=dict(tree))


def entry_tree(entries: Mapping[str, Entry]) -> dict[str, Any]:
    return unflatten({path: entry.value for path, entry in entries.items()})


def canonical_bytes(tree: Mapping[str, Any]) -> bytes:
    """Deterministic JSON encoding used for hashing.

    Keys sorted, no insignificant whitespace, UTF-8 preserved.  This is the
    single definition of "the config" for artifacts and readback checks.
    """
    try:
        text = json.dumps(
            tree,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except ValueError as exc:
        raise InputError(f"config is not canonicalisable: {exc}") from None
    return text.encode("utf-8")


def tree_sha(tree: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(tree)).hexdigest()


def canonical_text(tree: Mapping[str, Any]) -> str:
    """Pretty canonical form for previews (stable ordering, 2-space indent)."""
    return json.dumps(tree, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def diff_trees(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Path-level differences between two trees, for verification reports."""
    left_leaves = flatten(left)
    right_leaves = flatten(right)
    changes: list[dict[str, Any]] = []
    for path in sorted(set(left_leaves) | set(right_leaves)):
        lval = left_leaves.get(path, _ABSENT)
        rval = right_leaves.get(path, _ABSENT)
        if lval is _ABSENT:
            changes.append({"path": path, "kind": "missing_left", "right": rval})
        elif rval is _ABSENT:
            changes.append({"path": path, "kind": "missing_right", "left": lval})
        elif lval != rval:
            changes.append(
                {"path": path, "kind": "changed", "left": lval, "right": rval}
            )
    return changes


_ABSENT = object()


def prov_from_artifact_snapshot(role: str, file: str | None, line: int | None) -> Prov:
    return Prov(role=role, file=file, line=line, op="keep")


def validate_path(path: str) -> tuple[str, ...]:
    return parse_path(path)
