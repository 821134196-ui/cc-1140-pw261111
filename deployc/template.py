"""Template loading and schema-migration (field-split) expansion.

A template may declare migrations under a reserved top-level key ``splits``::

    splits:
      db.dsn:                        # old leaf path (dotted)
        into:                        # every target must be filled
          db.host: {from: host}
          db.name: {from: path}
        drop: true                   # remove the old leaf after splitting

Each target spec understands:

``from``    -- ``value`` (whole old scalar), a named part of a URL-ish string
               (``host``, ``port``, ``path``, ``query``, ``scheme``, ``userinfo``,
               ``first``, ``last``), or a literal value.
``format``  -- a ``str.format`` pattern applied to the computed value with
               fields ``value`` and ``part`` plus any recognised parts.

The declaration is inert data at each merge layer: expansion only happens at
render time, so an overlay that *locks* the old field is still observable as
a lock on the pre-split path.  That is exactly what makes the conflict
provable and reportable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .errors import InputError
from .miniyaml import Node, parse_text
from .model import Entry, Prov
from .paths import MISSING, flatten, get, join_path, parse_path

SPLITS_KEY = "splits"
_SPEC_FIELDS = {"from", "format"}
_PARTS = ("value", "host", "port", "path", "query", "scheme", "userinfo", "first", "last")


@dataclass
class SplitTarget:
    path: str
    spec: dict[str, Any]
    line: int
    col: int


@dataclass
class Split:
    old_path: str
    targets: list[SplitTarget]
    drop: bool
    line: int
    col: int
    file: str


@dataclass
class Template:
    file: str
    text: str
    tree: dict[str, Any]
    splits: list[Split]
    node: Node

    def layer(self) -> tuple[dict[str, Any], dict[str, Prov]]:
        leaves: dict[str, Any] = {}
        provs: dict[str, Prov] = {}
        for segments, value in _flatten_segments(self.tree):
            path = join_path(segments)
            leaves[path] = value
            line, col = self.node.locate(segments)
            provs[path] = Prov(
                role="template", file=self.file, line=line, col=col, op="set"
            )
        return leaves, provs

    def leaves(self) -> dict[str, Any]:
        """Template values before split expansion."""
        return self.layer()[0]

    def split_for(self, path: str) -> Split | None:
        for split in self.splits:
            if split.old_path == path:
                return split
        return None

    def expanded(self) -> "SplitOutcome":
        leaves, provs = self.layer()
        return expand_splits(leaves, provs, self.splits)


@dataclass
class SplitOutcome:
    leaves: dict[str, Any]
    provenance: dict[str, Prov]
    removed: dict[str, Entry]
    added: dict[str, Entry]


def _flatten_segments(
    tree: Mapping[str, Any], prefix: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], Any]]:
    out: list[tuple[tuple[str, ...], Any]] = []
    for key, value in tree.items():
        full = prefix + (key,)
        if isinstance(value, Mapping) and value:
            out.extend(_flatten_segments(value, full))
        else:
            out.append((full, value))
    return out


def _string_parts(value: Any) -> dict[str, str]:
    if not isinstance(value, str):
        raise InputError(f"cannot split non-string value {value!r} into parts")
    parts: dict[str, str] = {"value": value}
    if value:
        parts["first"] = value[0]
        parts["last"] = value[-1]
    if "://" in value:
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise InputError(f"cannot parse {value!r} as a URL: {exc}") from None
        if parsed.scheme:
            parts["scheme"] = parsed.scheme
        host = parsed.hostname or ""
        parts["host"] = host
        if port is not None:
            parts["port"] = str(port)
        if parsed.username is not None:
            userinfo = parsed.username
            if parsed.password is not None:
                userinfo += ":" + parsed.password
            parts["userinfo"] = userinfo
        parts["path"] = parsed.path.lstrip("/")
        parts["query"] = parsed.query
        parts["fragment"] = parsed.fragment
    else:
        hostpart, sep, portpart = value.rpartition(":")
        if sep and portpart.isdigit():
            parts["host"], parts["port"] = hostpart, portpart
        else:
            parts["host"] = value
    return parts


def compute_split_value(old_value: Any, spec: Mapping[str, Any]) -> Any:
    source = spec.get("from", "value")
    fmt = spec.get("format")
    if isinstance(source, str) and source in _PARTS:
        if source == "value":
            computed: Any = old_value
        else:
            parts = _string_parts(old_value)
            if source not in parts:
                raise InputError(f"cannot take part {source!r} from value {old_value!r}")
            computed = parts[source]
    else:
        computed = source
    if fmt is not None:
        if not isinstance(fmt, str):
            raise InputError("split 'format' must be a string")
        fields: dict[str, Any] = {"value": old_value, "part": computed}
        if isinstance(old_value, str):
            fields.update(_string_parts(old_value))
        try:
            computed = fmt.format(**fields)
        except KeyError as exc:
            raise InputError(f"split format references unknown field {exc}") from None
        except (IndexError, ValueError) as exc:
            raise InputError(f"split format is invalid: {exc}") from None
    return computed


def _parse_splits(node: Node, file: str, tree: dict[str, Any]) -> list[Split]:
    raw = tree.get(SPLITS_KEY, MISSING)
    if raw is MISSING:
        return []
    if not isinstance(raw, dict) or not raw:
        raise InputError(
            f"{SPLITS_KEY!r} must be a non-empty mapping of old path -> migration",
            file=file,
            line=node.locate((SPLITS_KEY,))[0],
        )
    splits: list[Split] = []
    for old_path, spec in raw.items():
        try:
            parse_path(old_path)
        except InputError as exc:
            raise InputError(
                exc.message, file=file, line=node.locate((SPLITS_KEY, old_path))[0]
            ) from None
        line, col = node.locate((SPLITS_KEY, old_path))
        if not isinstance(spec, dict):
            raise InputError(
                f"split declaration for {old_path!r} must be a mapping",
                file=file,
                line=line,
            )
        unknown = set(spec) - {"into", "drop"}
        if unknown:
            raise InputError(
                f"split declaration for {old_path!r} has unknown keys: {sorted(unknown)}",
                file=file,
                line=line,
            )
        into = spec.get("into")
        if not isinstance(into, dict) or not into:
            raise InputError(
                f"split declaration for {old_path!r} needs a non-empty 'into' mapping",
                file=file,
                line=line,
            )
        drop = spec.get("drop", True)
        if not isinstance(drop, bool):
            raise InputError(
                f"split declaration for {old_path!r}: 'drop' must be a boolean",
                file=file,
                line=line,
            )
        targets: list[SplitTarget] = []
        for new_path, target_spec in into.items():
            try:
                parse_path(new_path)
            except InputError as exc:
                raise InputError(exc.message, file=file, line=line) from None
            tline, tcol = node.locate((SPLITS_KEY, old_path, "into", new_path))
            if isinstance(target_spec, dict):
                bad = set(target_spec) - _SPEC_FIELDS
                if bad:
                    raise InputError(
                        f"split target {new_path!r} of {old_path!r} has unknown keys: "
                        f"{sorted(bad)}",
                        file=file,
                        line=tline,
                    )
                if "from" not in target_spec:
                    raise InputError(
                        f"split target {new_path!r} of {old_path!r} needs 'from'",
                        file=file,
                        line=tline,
                    )
                computed = dict(target_spec)
            else:
                computed = {"from": target_spec}
            targets.append(SplitTarget(path=new_path, spec=computed, line=tline, col=tcol))
        splits.append(
            Split(
                old_path=old_path,
                targets=targets,
                drop=drop,
                line=line,
                col=col,
                file=file,
            )
        )
    return splits


def template_from_text(text: str, source: str) -> Template:
    node = parse_text(text, source=source)
    tree = node.value
    if not isinstance(tree, dict) or not tree:
        raise InputError("template root must be a non-empty mapping", file=source, line=node.line)
    splits = _parse_splits(node, source, tree)
    clean = {k: v for k, v in tree.items() if k != SPLITS_KEY}
    if not clean and splits:
        raise InputError(
            "template has splits but no configuration", file=source, line=node.line
        )
    for split in splits:
        if get(clean, parse_path(split.old_path)) is MISSING:
            raise InputError(
                f"split source {split.old_path!r} does not exist in the template",
                file=source,
                line=split.line,
            )
    return Template(file=source, text=text, tree=clean, splits=splits, node=node)


def load_template(path: str) -> Template:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise InputError("file not found", file=path) from None
    except OSError as exc:
        raise InputError(str(exc), file=path) from None
    return template_from_text(text, source=path)


def expand_splits(
    leaves: Mapping[str, Any],
    provenance: Mapping[str, Prov],
    splits: list[Split],
) -> SplitOutcome:
    """Apply every declared split to a ``{path: value}`` view.

    The old leaf is removed (unless ``drop: false``) and target leaves are
    computed from the old value.  Provenance for new leaves points at the
    ``into`` declaration; provenance for the removed old leaf points at the
    split declaration, so a conflict can name both the migration and the
    overlay entry that collided with it.
    """
    out = dict(leaves)
    provs = dict(provenance)
    removed: dict[str, Entry] = {}
    added: dict[str, Entry] = {}
    for split in splits:
        if split.old_path not in out:
            continue
        old_value = out[split.old_path]
        old_prov = provs.get(split.old_path)
        for target in split.targets:
            try:
                value = compute_split_value(old_value, target.spec)
            except InputError as exc:
                raise InputError(
                    f"split of {split.old_path!r} -> {target.path!r}: {exc.message}",
                    file=split.file,
                    line=target.line,
                    col=target.col,
                ) from None
            out[target.path] = value
            provs[target.path] = Prov(
                role="template",
                file=split.file,
                line=target.line,
                col=target.col,
                op="split",
                note=f"from {split.old_path}",
            )
            added[target.path] = Entry(
                value=value,
                prov=Prov(
                    role="template",
                    file=split.file,
                    line=target.line,
                    col=target.col,
                    op="split",
                    note=f"from {split.old_path}",
                ),
            )
        if split.drop:
            del out[split.old_path]
            removed[split.old_path] = Entry(
                value=old_value,
                prov=Prov(
                    role="template",
                    file=split.file,
                    line=split.line,
                    col=split.col,
                    op="split",
                    note="replaced by "
                    + ", ".join(target.path for target in split.targets),
                ),
            )
            provs.pop(split.old_path, None)
    return SplitOutcome(leaves=out, provenance=provs, removed=removed, added=added)


def describe_split(split: Split) -> str:
    return f"splits {split.old_path} into " + ", ".join(
        target.path for target in split.targets
    )
