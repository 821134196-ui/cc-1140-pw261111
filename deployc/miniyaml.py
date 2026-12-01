"""A small, location-aware YAML subset parser for deployc inputs.

Supported syntax -- enough for configuration, deliberately not YAML:

    key: value                # comment
    key:                      # nested map by indentation
      nested: value
    key: [a, b, 3]            # inline list
    key:
      - item                  # block list of scalars/inline maps
      - name: x
        port: 8080
    key: |                    # literal block scalar
      line one

Scalars: single- or double-quoted strings (double quotes support the usual
escapes), integers, floats, true/false/null/yes/no, and bare strings.  No
anchors, aliases, tags, or multi-document streams.  Duplicate keys inside
one mapping are rejected.

Every key and every sequence item records its own 1-based line and column,
accessible through :meth:`Node.locate`, so error reports and conflict
provenance can point at the exact declaration that produced a value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .errors import InputError
from .paths import parse_path

_INT_RE = re.compile(r"[-+]?\d+$")
_FLOAT_RE = re.compile(r"[-+]?\d*\.\d+([eE][-+]?\d+)?$|[-+]?\d+[eE][-+]?\d+$")


@dataclass
class Node:
    """A parsed value plus a location map for every nested key/item."""

    value: Any
    line: int
    col: int
    locations: dict[tuple[str, ...], tuple[int, int]] = field(default_factory=dict)

    def locate(self, path: str | Iterable[str]) -> tuple[int, int]:
        """(line, column) of the key named by ``path``; root if unknown."""
        segments = tuple(parse_path(path)) if isinstance(path, str) else tuple(path)
        return self.locations.get(segments, (self.line, self.col))


@dataclass
class _Line:
    indent: int
    text: str
    line: int


def _strip_comment(raw: str) -> str:
    """Remove a trailing comment, respecting quotes."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(raw):
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "#" and (i == 0 or raw[i - 1] in " \t"):
            break
        out.append(ch)
        i += 1
    return "".join(out).rstrip()


def _split_key(text: str, line_no: int) -> tuple[str, str, int]:
    """Split ``key: rest`` honouring quotes.  Returns (key, rest, key column)."""
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == ":":
            if i + 1 < len(text) and text[i + 1] not in " \t":
                i += 1
                continue
            key_raw = text[:i].strip()
            rest = text[i + 1 :].lstrip()
            key_col = text.index(key_raw) + 1 if key_raw else 1
            return _unquote_key(key_raw, line_no), rest, key_col
        i += 1
    raise InputError("expected 'key: value'", line=line_no)


def _unquote_key(raw: str, line_no: int) -> str:
    if not raw:
        raise InputError("empty key", line=line_no)
    if raw[0] in "'\"":
        value = _parse_scalar(raw, line_no, 0)
        if not isinstance(value, str):
            raise InputError("quoted key must decode to a string", line=line_no)
        return value
    return raw


def _parse_scalar(text: str, line_no: int, col: int) -> Any:
    text = text.strip()
    if not text:
        return None
    if text[0] == '"':
        if len(text) < 2 or text[-1] != '"':
            raise InputError("unterminated double-quoted string", line=line_no, col=col)
        return _unescape(text[1:-1], line_no, col)
    if text[0] == "'":
        if len(text) < 2 or text[-1] != "'":
            raise InputError("unterminated single-quoted string", line=line_no, col=col)
        return text[1:-1].replace("''", "'")
    lowered = text.lower()
    if lowered in ("null", "~"):
        return None
    if lowered in ("true", "yes"):
        return True
    if lowered in ("false", "no"):
        return False
    if lowered == ".nan":
        return float("nan")
    if lowered == ".inf":
        return float("inf")
    if lowered == "-.inf":
        return float("-inf")
    if _INT_RE.match(text):
        return int(text)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "f": "\f",
    "0": "\0",
    "\\": "\\",
    '"': '"',
    "/": "/",
    " ": " ",
}


def _unescape(body: str, line_no: int, col: int) -> str:
    out: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(body):
            raise InputError("string ends with a bare backslash", line=line_no, col=col)
        nxt = body[i + 1]
        if nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            i += 2
        elif nxt == "u" and i + 6 <= len(body):
            hexpart = body[i + 2 : i + 6]
            if not all(c in "0123456789abcdefABCDEF" for c in hexpart):
                raise InputError(f"bad \\u escape {hexpart!r}", line=line_no, col=col)
            out.append(chr(int(hexpart, 16)))
            i += 6
        else:
            raise InputError(f"unknown escape '\\{nxt}'", line=line_no, col=col)
    return "".join(out)


def _split_flow(body: str, line_no: int) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    current: list[str] = []
    for ch in body:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
            current.append(ch)
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    if quote:
        raise InputError("unterminated string in flow collection", line=line_no)
    if depth != 0:
        raise InputError("unbalanced brackets in flow collection", line=line_no)
    parts.append("".join(current))
    return parts


def _parse_flow_list(text: str, line_no: int, col: int) -> list[Any]:
    stripped = text.strip()
    if not stripped.startswith("[") or not stripped.endswith("]"):
        raise InputError("unterminated flow sequence", line=line_no, col=col)
    body = stripped[1:-1].strip()
    if not body:
        return []
    items: list[Any] = []
    for raw in _split_flow(body, line_no):
        raw = raw.strip()
        if not raw:
            raise InputError("empty item in flow sequence", line=line_no, col=col)
        if raw.startswith("{"):
            items.append(_parse_flow_map(raw, line_no, col))
        elif raw.startswith("["):
            items.append(_parse_flow_list(raw, line_no, col))
        else:
            items.append(_parse_scalar(raw, line_no, col))
    return items


def _parse_flow_map(text: str, line_no: int, col: int) -> dict[str, Any]:
    stripped = text.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        raise InputError("unterminated flow mapping", line=line_no, col=col)
    body = stripped[1:-1].strip()
    if not body:
        return {}
    out: dict[str, Any] = {}
    for raw in _split_flow(body, line_no):
        key, rest, _ = _split_key(raw.strip(), line_no)
        if key in out:
            raise InputError(f"duplicate key {key!r}", line=line_no)
        out[key] = _parse_inline_value(rest, line_no, col)
    return out


def _parse_inline_value(text: str, line_no: int, col: int) -> Any:
    text = text.strip()
    if text.startswith("["):
        return _parse_flow_list(text, line_no, col)
    if text.startswith("{"):
        return _parse_flow_map(text, line_no, col)
    return _parse_scalar(text, line_no, col)


def _looks_like_mapping(text: str, line_no: int) -> bool:
    try:
        _split_key(text, line_no)
        return True
    except InputError:
        return False


class _Parser:
    def __init__(self, lines: list[_Line], source: str) -> None:
        self.lines = lines
        self.source = source
        self.locations: dict[tuple[str, ...], tuple[int, int]] = {}

    def parse(self) -> Node:
        if not self.lines:
            return Node({}, 1, 1, {})
        node, idx = self._parse_block(0, self.lines[0].indent, ())
        if idx != len(self.lines):
            line = self.lines[idx]
            raise InputError(
                "unexpected indentation", file=self.source, line=line.line
            )
        node.locations = self.locations
        return node

    def _parse_block(self, idx: int, indent: int, prefix: tuple[str, ...]) -> tuple[Node, int]:
        first = self.lines[idx]
        if first.text.startswith("- ") or first.text == "-":
            return self._parse_seq(idx, indent, prefix)
        return self._parse_map(idx, indent, prefix)

    def _parse_map(self, idx: int, indent: int, prefix: tuple[str, ...]) -> tuple[Node, int]:
        result: dict[str, Any] = {}
        start = self.lines[idx]
        while idx < len(self.lines):
            line = self.lines[idx]
            if line.indent != indent:
                if line.indent < indent:
                    break
                raise InputError(
                    "unexpected indentation", file=self.source, line=line.line
                )
            if line.text.startswith("- "):
                raise InputError(
                    "list item where a mapping key was expected",
                    file=self.source,
                    line=line.line,
                )
            key, rest, key_col = _split_key(line.text, line.line)
            if key in result:
                raise InputError(
                    f"duplicate key {key!r}", file=self.source, line=line.line
                )
            self.locations[prefix + (key,)] = (line.line, line.indent + key_col)
            node_line, node_col = line.line, line.indent + key_col
            if rest.startswith("|") or rest.startswith(">"):
                value, idx = self._parse_block_scalar(idx + 1, indent, rest)
                result[key] = value
                continue
            if rest == "":
                nxt = idx + 1
                if nxt >= len(self.lines):
                    result[key] = None
                    idx = nxt
                    continue
                nline = self.lines[nxt]
                if nline.indent > indent:
                    node, idx = self._parse_block(nxt, nline.indent, prefix + (key,))
                    result[key] = node.value
                    continue
                if nline.indent == indent and (nline.text.startswith("- ") or nline.text == "-"):
                    node, idx = self._parse_seq(nxt, indent, prefix + (key,))
                    result[key] = node.value
                    continue
                result[key] = None
                idx = nxt
                continue
            result[key] = _parse_inline_value(
                rest, line.line, line.indent + key_col + len(key) + 1
            )
            idx += 1
        return Node(result, start.line, start.indent + 1), idx

    def _parse_seq(self, idx: int, indent: int, prefix: tuple[str, ...]) -> tuple[Node, int]:
        items: list[Any] = []
        start = self.lines[idx]
        while idx < len(self.lines):
            line = self.lines[idx]
            if line.indent != indent or not (line.text.startswith("- ") or line.text == "-"):
                if line.indent < indent:
                    break
                if line.indent > indent:
                    raise InputError(
                        "unexpected indentation", file=self.source, line=line.line
                    )
                break
            index = len(items)
            marker_col = line.indent + 1
            self.locations[prefix + (str(index),)] = (line.line, marker_col)
            body = line.text[2:]
            body_col = line.indent + 3
            if body.strip() == "":
                nxt = idx + 1
                if nxt >= len(self.lines) or self.lines[nxt].indent <= indent:
                    items.append(None)
                    idx = nxt
                    continue
                node, idx = self._parse_block(nxt, self.lines[nxt].indent, prefix + (str(index),))
                items.append(node.value)
                continue
            if _looks_like_mapping(body, line.line):
                key, rest, key_col = _split_key(body, line.line)
                inner: dict[str, Any] = {}
                item_prefix = prefix + (str(index),)
                self.locations[item_prefix + (key,)] = (line.line, body_col + key_col - 1)
                if rest == "":
                    nxt = idx + 1
                    inner[key] = None
                    if nxt < len(self.lines) and self.lines[nxt].indent > indent:
                        node, nxt = self._parse_block(nxt, self.lines[nxt].indent, item_prefix + (key,))
                        inner[key] = node.value
                    idx = nxt
                else:
                    inner[key] = _parse_inline_value(rest, line.line, body_col + key_col)
                    idx += 1
                    if idx < len(self.lines) and self.lines[idx].indent > indent:
                        extra, idx = self._parse_map(idx, self.lines[idx].indent, item_prefix)
                        for k, v in extra.value.items():
                            if k in inner:
                                raise InputError(
                                    f"duplicate key {k!r}",
                                    file=self.source,
                                    line=self.lines[idx - 1].line,
                                )
                            inner[k] = v
                items.append(inner)
                continue
            items.append(_parse_inline_value(body, line.line, body_col))
            idx += 1
        return Node(items, start.line, start.indent + 1), idx

    def _parse_block_scalar(self, idx: int, parent_indent: int, marker: str) -> tuple[str, int]:
        fold = marker.startswith(">")
        chomping = "clip"
        explicit = marker[1:].strip()
        if explicit:
            if "-" in explicit:
                chomping = "strip"
            elif "+" in explicit:
                chomping = "keep"
        if idx >= len(self.lines):
            return "", idx
        content_indent = self.lines[idx].indent
        chunks: list[str] = []
        while (
            idx < len(self.lines)
            and self.lines[idx].indent >= content_indent
            and self.lines[idx].indent > parent_indent
        ):
            chunks.append(self.lines[idx].text)
            idx += 1
        value = " ".join(chunks) if fold else "\n".join(chunks)
        if chunks and chomping != "strip":
            value += "\n"
        return value, idx


def _preprocess(text: str, source: str) -> list[_Line]:
    lines: list[_Line] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        leading = raw[: len(raw) - len(raw.lstrip(" \t"))]
        if "\t" in leading:
            raise InputError(
                "tabs are not allowed for indentation", file=source, line=number
            )
        stripped = _strip_comment(raw)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        lines.append(_Line(indent=indent, text=stripped[indent:], line=number))
    return lines


def parse_text(text: str, source: str = "<string>") -> Node:
    """Parse a document, returning the root :class:`Node`."""
    lines = _preprocess(text, source)
    if not lines:
        return Node({}, 1, 1, {})
    parser = _Parser(lines, source)
    try:
        return parser.parse()
    except InputError as exc:
        raise InputError(
            exc.message, file=exc.file or source, line=exc.line, col=exc.col
        ) from None


def load(path: str) -> Node:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        raise InputError("file not found", file=path) from None
    except OSError as exc:
        raise InputError(str(exc), file=path) from None
    return parse_text(text, source=path)


def load_text(text: str, source: str) -> Node:
    return parse_text(text, source=source)
