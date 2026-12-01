"""Tests for overlays, conflict classification, and strategy equivalence."""

from __future__ import annotations

import unittest

from deployc.errors import ConflictError, InputError
from deployc.merge import MergeInput, compare, merge
from deployc.overlay import overlay_from_text
from deployc.template import template_from_text

BASE_V1 = """
app:
  name: orders
  replicas: 2
db:
  dsn: "postgres://app:s3cret@db.internal:5432/orders"
  pool_size: 10
"""

BASE_V2 = """
app:
  name: orders
  replicas: 2
db:
  dsn: "postgres://app:s3cret@db.internal:5432/orders"
  pool_size: 10
splits:
  db.dsn:
    into:
      db.host: {from: host}
      db.name: {from: path}
      db.port: {from: port}
"""

TEST_ENV = """
name: test
set:
  app.replicas: 1
delete:
  db.dsn: moved to per-field settings
"""

PROD_ENV = """
name: prod
set:
  app.replicas: 4
lock:
  db.dsn: "postgres://app:s3cret@db.internal:5432/orders"
"""


def inputs(overlay_text: str) -> MergeInput:
    return MergeInput(
        template=template_from_text(BASE_V2, "base-v2.yaml"),
        base=template_from_text(BASE_V1, "base-v1.yaml"),
        overlays=[overlay_from_text(overlay_text, "env.yaml", "env")],
    )


class OverlayTests(unittest.TestCase):
    def test_parse_ops_and_locations(self) -> None:
        overlay = overlay_from_text(TEST_ENV, "test.yaml")
        self.assertEqual(overlay.name, "test")
        kinds = [(op.op, op.path) for op in overlay.ops]
        self.assertEqual(kinds, [("set", "app.replicas"), ("delete", "db.dsn")])
        delete_op = overlay.ops[1]
        self.assertEqual((delete_op.line, delete_op.col), (6, 3))
        self.assertEqual(delete_op.prov.note, "moved to per-field settings")

    def test_delete_list_form(self) -> None:
        overlay = overlay_from_text(
            "name: x\ndelete:\n  - a.b\n  - c.d\n", "x.yaml"
        )
        self.assertEqual([(op.op, op.path) for op in overlay.ops],
                         [("delete", "a.b"), ("delete", "c.d")])

    def test_unknown_top_level_key(self) -> None:
        with self.assertRaises(InputError):
            overlay_from_text("name: x\nsets:\n  a: 1\n", "x.yaml")

    def test_empty_overlay_rejected(self) -> None:
        with self.assertRaises(InputError):
            overlay_from_text("name: x\n", "x.yaml")


class ConflictTests(unittest.TestCase):
    def test_delete_vs_split_is_a_notice_and_both_sides_are_removed(self) -> None:
        merge_input = inputs(TEST_ENV)
        result = merge(merge_input, policy="strict")
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual((conflict.path, conflict.kind), ("db.dsn", "delete_vs_split"))
        self.assertEqual(conflict.severity, "notice")
        roles = {side["role"] for side in conflict.sides}
        self.assertTrue(any(r.startswith("overlay:") for r in roles))
        self.assertIn("template", roles)
        self.assertNotIn("db.dsn", result.leaves)
        self.assertIn("db.host", result.leaves)

    def test_lock_vs_split_is_an_error_with_precise_sources(self) -> None:
        merge_input = inputs(PROD_ENV)
        with self.assertRaises(ConflictError) as ctx:
            merge(merge_input, policy="strict")
        conflict = ctx.exception.conflicts[0]
        self.assertEqual(conflict["path"], "db.dsn")
        self.assertEqual(conflict["kind"], "lock_vs_split")
        self.assertEqual(conflict["severity"], "error")
        lock_side = next(s for s in conflict["sides"] if s["role"].startswith("overlay:"))
        template_side = next(s for s in conflict["sides"] if s["role"] == "template")
        self.assertEqual(lock_side["file"], "env.yaml")
        self.assertEqual(lock_side["line"], 6)
        self.assertEqual(template_side["file"], "base-v2.yaml")
        self.assertEqual(template_side["line"], 9)
        self.assertIn("split into", conflict["message"])
        # The classifier even shows how the pinned value maps forward.
        self.assertIn("db.host=", conflict["message"])

    def test_env_wins_keeps_the_locked_field(self) -> None:
        merge_input = inputs(PROD_ENV)
        result = merge(merge_input, policy="env-wins")
        self.assertEqual(result.leaves["db.dsn"], "postgres://app:s3cret@db.internal:5432/orders")
        self.assertNotIn("db.host", result.leaves)
        self.assertNotIn("db.port", result.leaves)
        resolution = result.conflicts[0].resolution
        self.assertEqual(resolution["winner"], "env")

    def test_template_wins_applies_the_split(self) -> None:
        merge_input = inputs(PROD_ENV)
        result = merge(merge_input, policy="template-wins")
        self.assertNotIn("db.dsn", result.leaves)
        self.assertEqual(result.leaves["db.port"], "5432")
        resolution = result.conflicts[0].resolution
        self.assertEqual(resolution["winner"], "template")

    def test_set_vs_split(self) -> None:
        merge_input = inputs("name: env\nset:\n  db.dsn: other\n")
        with self.assertRaises(ConflictError) as ctx:
            merge(merge_input, policy="strict")
        self.assertEqual(ctx.exception.conflicts[0]["kind"], "set_vs_split")

    def test_stale_overlay_against_base_only_path(self) -> None:
        # The v1 template has cache.ttl; v2 drops it entirely.
        v2_dropped = """
app:
  name: orders
db:
  dsn: "postgres://app:s3cret@db.internal:5432/orders"
splits:
  db.dsn:
    into:
      db.host: {from: host}
      db.name: {from: path}
"""
        v1 = BASE_V1 + "\ncache:\n  ttl: 60\n"
        merge_input = MergeInput(
            template=template_from_text(v2_dropped, "v2.yaml"),
            base=template_from_text(v1, "v1.yaml"),
            overlays=[overlay_from_text("name: env\nset:\n  cache.ttl: 90\n", "env.yaml")],
        )
        with self.assertRaises(ConflictError) as ctx:
            merge(merge_input, policy="strict")
        self.assertEqual(ctx.exception.conflicts[0]["kind"], "stale_overlay")

    def test_delete_vs_lock_within_env(self) -> None:
        merge_input = inputs(
            "name: env\nlock:\n  app.name: orders\ndelete:\n  - app.name\n"
        )
        with self.assertRaises(ConflictError) as ctx:
            merge(merge_input, policy="strict")
        kinds = {conflict["kind"] for conflict in ctx.exception.conflicts}
        self.assertIn("delete_vs_lock", kinds)

    def test_lock_vs_later_set(self) -> None:
        merge_input = inputs(
            "name: env\nlock:\n  app.name: orders\nset:\n  app.name: other\n"
        )
        with self.assertRaises(ConflictError) as ctx:
            merge(merge_input, policy="strict")
        kinds = {conflict["kind"] for conflict in ctx.exception.conflicts}
        self.assertIn("lock_vs_change", kinds)

    def test_env_lock_against_template_value_change(self) -> None:
        v1 = """
app:
  name: orders
  replicas: 2
db:
  dsn: "postgres://app:s3cret@db.internal:5432/orders"
splits:
  db.dsn:
    into:
      db.host: {from: host}
      db.name: {from: path}
"""
        v2 = v1.replace("replicas: 2", "replicas: 5")
        merge_input = MergeInput(
            template=template_from_text(v2, "v2.yaml"),
            base=template_from_text(v1, "v1.yaml"),
            overlays=[overlay_from_text("name: env\nlock:\n  app.replicas: 2\n", "env.yaml")],
        )
        with self.assertRaises(ConflictError) as ctx:
            merge(merge_input, policy="strict")
        self.assertEqual(ctx.exception.conflicts[0]["kind"], "lock_vs_change")
        self.assertIn("changes it from 2", ctx.exception.conflicts[0]["message"])


class EquivalenceTests(unittest.TestCase):
    """The core claim: both strategies, same inputs, same outcome."""

    def _compare_all(self, merge_input: MergeInput) -> None:
        for policy in ("strict", "env-wins", "template-wins"):
            comparison = compare(merge_input, policy=policy)
            self.assertTrue(
                comparison.equivalent, msg=f"policy {policy}: {comparison.to_dict()}"
            )
            self.assertEqual(comparison.direct.sha, comparison.merge.sha)
            self.assertEqual(
                [c["path"] for c in comparison.direct.conflict_dicts()],
                [c["path"] for c in comparison.merge.conflict_dicts()],
            )

    def test_test_env_delete(self) -> None:
        self._compare_all(inputs(TEST_ENV))

    def test_prod_env_lock(self) -> None:
        self._compare_all(inputs(PROD_ENV))

    def test_both_overlays_together(self) -> None:
        merge_input = MergeInput(
            template=template_from_text(BASE_V2, "base-v2.yaml"),
            base=template_from_text(BASE_V1, "base-v1.yaml"),
            overlays=[
                overlay_from_text(TEST_ENV, "test.yaml"),
                overlay_from_text(PROD_ENV, "prod.yaml"),
            ],
        )
        self._compare_all(merge_input)

    def test_no_base(self) -> None:
        merge_input = MergeInput(
            template=template_from_text(BASE_V2, "base-v2.yaml"),
            base=None,
            overlays=[overlay_from_text(TEST_ENV, "env.yaml")],
        )
        self._compare_all(merge_input)

    def test_no_overlay(self) -> None:
        merge_input = MergeInput(
            template=template_from_text(BASE_V2, "base-v2.yaml"),
            base=template_from_text(BASE_V1, "base-v1.yaml"),
            overlays=[],
        )
        self._compare_all(merge_input)

    def test_v1_template_without_splits(self) -> None:
        merge_input = MergeInput(
            template=template_from_text(BASE_V1, "base-v1.yaml"),
            base=template_from_text(BASE_V1, "base-v1.yaml"),
            overlays=[overlay_from_text(PROD_ENV, "env.yaml")],
        )
        self._compare_all(merge_input)


if __name__ == "__main__":
    unittest.main()
