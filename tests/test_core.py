"""Tests for path handling, the YAML subset parser, and templates."""

from __future__ import annotations

import unittest

from deployc.errors import InputError
from deployc.miniyaml import parse_text
from deployc.paths import MISSING, delete, flatten, get, is_under, join_path, parse_path, unflatten
from deployc.template import compute_split_value, expand_splits, template_from_text


class PathTests(unittest.TestCase):
    def test_parse_simple(self) -> None:
        self.assertEqual(parse_path("a.b.c"), ("a", "b", "c"))

    def test_escaped_dot_and_backslash(self) -> None:
        self.assertEqual(parse_path(r"a\.b.c"), ("a.b", "c"))
        self.assertEqual(parse_path(r"a\\b"), ("a\\b",))
        self.assertEqual(join_path(("a.b", "c")), r"a\.b.c")

    def test_rejects_empty_segments(self) -> None:
        for bad in ("", "a..b", ".a", "a."):
            with self.assertRaises(InputError, msg=bad):
                parse_path(bad)
        with self.assertRaises(InputError):
            parse_path("a\\")

    def test_flatten_unflatten_roundtrip(self) -> None:
        tree = {"a": {"b": 1, "c": [1, 2]}, "d": {}, "e": {"f": {"g": None}}}
        leaves = flatten(tree)
        self.assertEqual(leaves, {"a.b": 1, "a.c": [1, 2], "d": {}, "e.f.g": None})
        self.assertEqual(unflatten(leaves), tree)

    def test_get_delete(self) -> None:
        tree = {"a": {"b": {"c": 1}}, "d": 2}
        self.assertEqual(get(tree, ("a", "b", "c")), 1)
        self.assertIs(get(tree, ("a", "x")), MISSING)
        self.assertTrue(delete(tree, ("a", "b", "c")))
        self.assertEqual(tree, {"a": {}, "d": 2} if False else {"d": 2})
        self.assertFalse(delete(tree, ("a", "b", "c")))

    def test_is_under(self) -> None:
        self.assertTrue(is_under("a.b", "a"))
        self.assertTrue(is_under("a", "a"))
        self.assertFalse(is_under("ab", "a"))


class MiniyamlTests(unittest.TestCase):
    def test_maps_lists_scalars(self) -> None:
        doc = parse_text(
            """
            name: orders
            port: 8080
            ratio: 0.5
            enabled: true
            nothing: null
            list: [a, b, 3]
            nested:
              x: 1
            items:
              - name: one
                weight: 2
              - name: two
            """
        )
        self.assertEqual(
            doc.value,
            {
                "name": "orders",
                "port": 8080,
                "ratio": 0.5,
                "enabled": True,
                "nothing": None,
                "list": ["a", "b", 3],
                "nested": {"x": 1},
                "items": [{"name": "one", "weight": 2}, {"name": "two"}],
            },
        )

    def test_quotes_and_comments(self) -> None:
        doc = parse_text(
            """
            # leading comment
            a: "has # not a comment"
            b: 'single'
            c: plain # trailing comment
            """
        )
        self.assertEqual(doc.value["a"], "has # not a comment")
        self.assertEqual(doc.value["b"], "single")
        self.assertEqual(doc.value["c"], "plain")

    def test_locations_are_exact(self) -> None:
        text = "a:\n  b: 1\n  c:\n    d: 2\n"
        doc = parse_text(text, "f.yaml")
        self.assertEqual(doc.locate("a.b"), (2, 3))
        self.assertEqual(doc.locate("a.c.d"), (4, 5))

    def test_duplicate_key_rejected(self) -> None:
        with self.assertRaises(InputError) as ctx:
            parse_text("a: 1\na: 2\n", "f.yaml")
        self.assertEqual(ctx.exception.line, 2)

    def test_bad_indent_reports_line(self) -> None:
        with self.assertRaises(InputError) as ctx:
            parse_text("a: 1\n  b: 2\n", "f.yaml")
        self.assertIn("indent", ctx.exception.message)
        self.assertEqual(ctx.exception.line, 2)

    def test_tabs_rejected(self) -> None:
        with self.assertRaises(InputError):
            parse_text("a:\n\tb: 1\n", "f.yaml")


class TemplateTests(unittest.TestCase):
    def test_split_expansion(self) -> None:
        template = template_from_text(
            """
            app: {name: orders}
            db:
              dsn: "postgres://u:p@db.internal:5432/main"
            splits:
              db.dsn:
                into:
                  db.host: {from: host}
                  db.name: {from: path}
                  db.port: {from: port}
            """,
            "tpl.yaml",
        )
        leaves, provs = template.layer()
        outcome = expand_splits(leaves, provs, template.splits)
        self.assertEqual(outcome.leaves["db.host"], "db.internal")
        self.assertEqual(outcome.leaves["db.name"], "main")
        self.assertEqual(outcome.leaves["db.port"], "5432")
        self.assertNotIn("db.dsn", outcome.leaves)
        self.assertIn("db.dsn", outcome.removed)
        # provenance points at the "into" entry, not the old field
        self.assertEqual(outcome.provenance["db.host"].op, "split")
        self.assertEqual(outcome.provenance["db.host"].line, 8)

    def test_split_requires_source(self) -> None:
        with self.assertRaises(InputError):
            template_from_text(
                """
                a: 1
                splits:
                  missing.path:
                    into:
                      x: {from: value}
                """,
                "tpl.yaml",
            )

    def test_split_unknown_fields_rejected(self) -> None:
        with self.assertRaises(InputError):
            template_from_text(
                """
                a: 1
                splits:
                  a:
                    into:
                      b: {frm: value}
                """,
                "tpl.yaml",
            )

    def test_split_drop_false_keeps_old_field(self) -> None:
        template = template_from_text(
            """
            a: 1
            splits:
              a:
                into:
                  b: {from: value}
                drop: false
            """,
            "tpl.yaml",
        )
        outcome = template.expanded()
        self.assertEqual(outcome.leaves, {"a": 1, "b": 1})

    def test_compute_split_value_format(self) -> None:
        self.assertEqual(
            compute_split_value("db.internal:5432", {"from": "host", "format": "host={part}"}),
            "host=db.internal",
        )
        self.assertEqual(
            compute_split_value("plain", {"from": "tenant"}),
            "tenant",
        )


if __name__ == "__main__":
    unittest.main()
