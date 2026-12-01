"""Dotted-path helpers and flatten/unflatten for config trees.

A *leaf* is a scalar, an array, or an empty object/array.  Objects are
containers and are represented in the flattened form solely by their leaves.
Paths are dotted; a literal dot or backslash inside a key is backslash-escaped.
"""

from __future__ import annotations

from typing import Any, Mapping, Iterable

from .errors import InputError

MISSING = object()


def escape_segment(segment: str) -> str:
    return segment.replace("\\", "\\\\").replace(".", "\\.")


def join_path(segments: Iterable[str]) -> str:
    return ".".join(escape_segment(s) for s in segments)


def parse_path(path: str) -> tuple[str, ...]:
    if not isinstance(path, str):
        raise InputError(f"path must be a string, got {type(path).__name__}")
    if path == "":
        raise InputError("empty config path is not allowed")
    segments: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(path):
        char = path[i]
        if char == "\\":
            if i + 1 >= len(path):
                raise InputError(f"path {path!r} ends with an escape character")
            nxt = path[i + 1]
            if nxt not in (".", "\\"):
                raise InputError(
                    f"path {path!r} has unsupported escape sequence '\\{nxt}'"
                )
            current.append(nxt)
            i += 2
            continue
        if char == ".":
            if not current:
                raise InputError(f"path {path!r} has an empty segment")
            segments.append("".join(current))
            current = []
            i += 1
            continue
        current.append(char)
        i += 1
    if not current:
        raise InputError(f"path {path!r} has an empty segment")
    segments.append("".join(current))
    return tuple(segments)


def is_under(path: str, prefix: str) -> bool:
    """True when ``path`` is ``prefix`` itself or a child of it."""
    return path == prefix or path.startswith(prefix + ".")


def _is_leaf(value: Any) -> bool:
    if isinstance(value, Mapping):
        return len(value) == 0
    if isinstance(value, (list, tuple)):
        return True
    return not isinstance(value, (dict, set))


def flatten(tree: Mapping[str, Any], *, prefix: tuple[str, ...] = ()) -> dict[str, Any]:
    """Return ``{dotted path: leaf value}`` for every leaf of ``tree``."""
    out: dict[str, Any] = {}
    for key, value in tree.items():
        if not isinstance(key, str):
            raise InputError(f"config keys must be strings, got {key!r}")
        full = prefix + (key,)
        if isinstance(value, Mapping) and value:
            out.update(flatten(value, prefix=full))
        else:
            out[join_path(full)] = value
    return out


def unflatten(leaves: Mapping[str, Any]) -> dict[str, Any]:
    """Inverse of :func:`flatten`.  Raises on path prefix collisions."""
    root: dict[str, Any] = {}
    for path, value in leaves.items():
        segments = parse_path(path)
        node = root
        for seg in segments[:-1]:
            nxt = node.get(seg, MISSING)
            if nxt is MISSING:
                nxt = node[seg] = {}
            elif not isinstance(nxt, dict):
                raise InputError(
                    f"path {path!r} collides with scalar value at "
                    f"{join_path(segments[: segments.index(seg) + 1])!r}"
                )
            node = nxt
        key = segments[-1]
        if key in node:
            raise InputError(f"duplicate config key {path!r}")
        node[key] = value
    return root


def get(tree: Mapping[str, Any], segments: Iterable[str]) -> Any:
    node: Any = tree
    for index, seg in enumerate(_tuple(segments)):
        if not isinstance(node, Mapping):
            return MISSING
        if seg not in node:
            return MISSING
        node = node[seg]
    return node


def _tuple(segments: Iterable[str]) -> tuple[str, ...]:
    return tuple(segments) if not isinstance(segments, str) else parse_path(segments)


def delete(tree: dict[str, Any], segments: Iterable[str]) -> bool:
    """Remove a leaf.  Prunes empty container ancestors; True if anything went."""
    segments = _tuple(segments)
    stack: list[tuple[dict[str, Any], str]] = []
    node: Any = tree
    for seg in segments[:-1]:
        if not isinstance(node, dict) or seg not in node:
            return False
        stack.append((node, seg))
        node = node[seg]
    last = segments[-1]
    if not isinstance(node, dict) or last not in node:
        return False
    del node[last]
    for parent, key in reversed(stack):
        if isinstance(parent.get(key), dict) and not parent[key]:
            del parent[key]
        else:
            break
    return True
