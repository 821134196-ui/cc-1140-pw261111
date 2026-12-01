"""Tests for the artifact ledger, rollback determinism, and readback proofs."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from deployc.errors import StoreError, TargetError, VerificationError
from deployc.model import tree_sha
from deployc.render import InputSet
from deployc.server import TargetServer
from deployc.store import Ledger, parse_artifact_id, parse_release_id
from deployc.target import TargetClient, verify_readback

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "examples" / "templates"
ENVS = ROOT / "examples" / "envs"


class IdTests(unittest.TestCase):
    def test_artifact_ids(self) -> None:
        for text, expected in [
            ("A0001", 1),
            ("a7", 7),
            ("0001", 1),
            ("12", 12),
            (12, 12),
        ]:
            self.assertEqual(parse_artifact_id(text), expected)
        for bad in ("A", "x", "A-1", 0, -3):
            with self.assertRaises(StoreError):
                parse_artifact_id(bad)

    def test_release_ids(self) -> None:
        self.assertEqual(parse_release_id("R0003"), 3)
        with self.assertRaises(StoreError):
            parse_release_id("Q1")


class LedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="deployc-test-")
        self.ledger = Ledger(Path(self.tmp) / "ledger")
        self.test_env = InputSet(
            template_path=str(TEMPLATES / "base-v2.yaml"),
            base_path=str(TEMPLATES / "base-v1.yaml"),
            overlay_paths=[str(ENVS / "test.yaml")],
            env="test",
        )
        self.prod_env = InputSet(
            template_path=str(TEMPLATES / "base-v2.yaml"),
            base_path=str(TEMPLATES / "base-v1.yaml"),
            overlay_paths=[str(ENVS / "prod.yaml")],
            env="prod",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_publish_is_immutable_and_monotonic(self) -> None:
        first = self.ledger.publish_from_file(self.test_env, policy="env-wins")
        second = self.ledger.publish_from_file(self.prod_env, policy="env-wins")
        self.assertEqual(first.id, "A0001")
        self.assertEqual(second.id, "A0002")
        # Records are created with O_EXCL, so an existing artifact cannot be
        # overwritten even if a caller tries.
        from deployc.store import _write_json_exclusive

        path = self.ledger.artifact_path(first.number)
        with self.assertRaises(StoreError):
            _write_json_exclusive(path, {"id": "A0001", "hijacked": True})
        self.assertEqual(self.ledger.get_artifact("A0001").sha, first.sha)

    def test_artifact_embeds_inputs_and_config(self) -> None:
        artifact = self.ledger.publish_from_file(self.test_env, policy="env-wins")
        data = artifact.data
        self.assertEqual(data["inputs"]["template"]["path"], str(TEMPLATES / "base-v2.yaml"))
        self.assertIn("splits:", data["inputs"]["template"]["text"])
        self.assertIn("delete:", data["inputs"]["overlays"][0]["text"])
        self.assertEqual(tree_sha(data["config"]), data["config_sha256"])
        self.assertNotIn("db.dsn", data["config"]["db"])

    def test_re_render_is_byte_identical(self) -> None:
        artifact = self.ledger.publish_from_file(self.test_env, policy="env-wins")
        outcome = artifact.re_render()
        self.assertEqual(outcome.tree, artifact.config)
        self.assertEqual(outcome.sha, artifact.sha)

    def test_re_render_survives_source_mutation_and_deletion(self) -> None:
        artifact = self.ledger.publish_from_file(self.test_env, policy="env-wins")
        saved = Path(self.tmp) / "saved"
        saved.mkdir()
        template_src = Path(artifact.inputs["template"]["path"])
        backup = saved / "template.yaml"
        shutil.copy(template_src, backup)
        overlay_src = Path(artifact.inputs["overlays"][0]["path"])
        overlay_backup = saved / "overlay.yaml"
        shutil.copy(overlay_src, overlay_backup)
        try:
            with template_src.open("a", encoding="utf-8") as handle:
                handle.write("\n# changed after publish\n")
            overlay_src.unlink()
            # Re-render never reads the live files: it uses embedded snapshots.
            outcome = artifact.re_render()
            self.assertEqual(outcome.sha, artifact.sha)
            self.assertEqual(outcome.tree, artifact.config)
        finally:
            shutil.copy(backup, template_src)
            shutil.copy(overlay_backup, overlay_src)

    def test_tampered_artifact_is_detected(self) -> None:
        artifact = self.ledger.publish_from_file(self.test_env, policy="env-wins")
        path = self.ledger.artifact_path(artifact.number)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["config"]["app"]["replicas"] = 99
        path.unlink()
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(StoreError):
            self.ledger.get_artifact("A0001")

    def test_release_transition_rules(self) -> None:
        artifact = self.ledger.publish_from_file(self.test_env, policy="env-wins")
        release = self.ledger.create_release(artifact)
        self.assertEqual(release.status, "pending")
        self.ledger.transition(release, "deploying")
        release = self.ledger.get_release(release.id)
        self.assertEqual(release.status, "deploying")
        deployed = self.ledger.transition(
            release, "deployed", deployed_sha256=artifact.sha, readback_sha256=artifact.sha
        )
        self.assertEqual(deployed.status, "deployed")
        with self.assertRaises(StoreError):
            self.ledger.transition(deployed, "pending")
        self.assertEqual(self.ledger.effective("test")["artifact"], artifact.id)


class TargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="deployc-target-test-")
        self.state_path = str(Path(self.tmp) / "state.json")
        self.server = TargetServer(state_path=self.state_path).start()
        self.client = TargetClient(self.server.url)

    def tearDown(self) -> None:
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_deploy_and_readback_recomputes_sha(self) -> None:
        config = {"app": {"name": "orders", "replicas": 1}}
        sha = tree_sha(config)
        response = self.client.deploy(env="test", config=config, release="R0001",
                                      expected_sha256=sha)
        self.assertEqual(response["sha256"], sha)
        readback = self.client.readback("test")
        self.assertEqual(readback["sha256"], sha)
        self.assertTrue(readback["server_recomputed"])
        # A corrupted stored document changes the server-recomputed hash.
        state = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
        state["envs"]["test"]["config"]["app"]["replicas"] = 9
        Path(self.state_path).write_text(json.dumps(state), encoding="utf-8")
        self.server.stop()
        self.server = TargetServer(state_path=self.state_path).start()
        corrupted = TargetClient(self.server.url).readback("test")
        self.assertNotEqual(corrupted["sha256"], sha)

    def test_expected_sha_mismatch_is_refused(self) -> None:
        config = {"a": 1}
        with self.assertRaises(TargetError) as ctx:
            self.client.deploy(env="test", config=config, expected_sha256="0" * 64)
        self.assertIn("sha_mismatch", ctx.exception.message)

    def test_unknown_env_is_404(self) -> None:
        with self.assertRaises(TargetError):
            self.client.readback("nope")

    def test_verification_success_and_tamper(self) -> None:
        config = {"app": {"name": "orders", "replicas": 1}, "db": {"host": "h"}}
        sha = tree_sha(config)
        self.client.deploy(env="test", config=config, release="R0001", expected_sha256=sha)
        report = verify_readback(
            self.client,
            env="test",
            expected_config=config,
            expected_sha256=sha,
            release="R0001",
            artifact="A0001",
        )
        self.assertTrue(report.ok)
        tampered = json.loads(json.dumps(config))
        tampered["db"]["host"] = "evil"
        self.client.deploy(env="test", config=tampered, release="R0002",
                           expected_sha256=tree_sha(tampered))
        with self.assertRaises(VerificationError) as ctx:
            verify_readback(
                self.client,
                env="test",
                expected_config=config,
                expected_sha256=sha,
                release="R0002",
                artifact="A0001",
            )
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertEqual(ctx.exception.report["diff"][0]["path"], "db.host")


class EndToEndRollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="deployc-e2e-")
        self.ledger = Ledger(Path(self.tmp) / "ledger")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_publish_deploy_verify_rollback(self) -> None:
        input_set = InputSet(
            template_path=str(TEMPLATES / "base-v2.yaml"),
            base_path=str(TEMPLATES / "base-v1.yaml"),
            overlay_paths=[str(ENVS / "prod.yaml")],
            env="prod",
        )
        artifact = self.ledger.publish_from_file(input_set, policy="env-wins")
        with TargetServer() as server:
            client = TargetClient(server.url)
            release = self.ledger.create_release(artifact, target=server.url)
            release = self.ledger.transition(release, "deploying")
            client.deploy(env="prod", config=artifact.config, release=release.id,
                          expected_sha256=artifact.sha)
            release = self.ledger.transition(release, "deployed",
                                             deployed_sha256=artifact.sha,
                                             readback_sha256=artifact.sha)
            report = verify_readback(
                client, env="prod", expected_config=artifact.config,
                expected_sha256=artifact.sha, release=release.id, artifact=artifact.id,
            )
            self.assertTrue(report.ok)

            # Half a release: a second deploy lands, the release is failed.
            second = self.ledger.create_release(artifact, target=server.url, supersedes=release.id)
            self.ledger.transition(second, "deploying")
            broken = json.loads(json.dumps(artifact.config))
            broken["app"]["replicas"] = "gone"
            client.deploy(env="prod", config=broken, release=second.id,
                          expected_sha256=tree_sha(broken))
            failed = self.ledger.transition(second, "failed", note="verification failed")
            self.assertEqual(failed.status, "failed")

            # Roll back using the ORIGINAL artifact number.
            self.assertEqual(self.ledger.effective("prod")["release"], release.id)
            rerendered = artifact.re_render()
            self.assertEqual(rerendered.sha, artifact.sha)
            client.deploy(env="prod", config=artifact.config, release="R-rollback",
                          expected_sha256=artifact.sha)
            final = client.readback("prod")
            self.assertEqual(final["sha256"], artifact.sha)
            self.assertEqual(final["config"], artifact.config)


if __name__ == "__main__":
    unittest.main()
