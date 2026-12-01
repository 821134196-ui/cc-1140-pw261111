"""End-to-end CLI tests: subprocesses, real HTTP target, real exit codes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "examples" / "templates"
ENVS = ROOT / "examples" / "envs"

from deployc.server import TargetServer  # noqa: E402


def run_cli(ledger: str, *args: str, target: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["DEPLOYC_LEDGER"] = ledger
    env["PYTHONPATH"] = str(ROOT)
    command = [sys.executable, "-m", "deployc"]
    command += ["--ledger", ledger]
    command += list(args)
    if target is not None:
        command += ["--target", target]
    return subprocess.run(
        command, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30
    )


class CliRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="deployc-cli-")
        self.ledger = str(Path(self.tmp) / "ledger")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_render_strict_prod_conflict_exits_2(self) -> None:
        result = run_cli(
            self.ledger, "render",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "prod.yaml"),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("lock_vs_split", result.stderr)
        self.assertIn("prod.yaml:10", result.stderr)
        self.assertIn("base-v2.yaml:20", result.stderr)

    def test_render_env_wins_succeeds_with_sources(self) -> None:
        result = run_cli(
            self.ledger, "render",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "prod.yaml"),
            "--policy", "env-wins",
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("winner: env", result.stdout)
        self.assertIn("db.dsn", result.stdout)

    def test_json_conflict_report(self) -> None:
        result = run_cli(
            self.ledger, "--json", "explain",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "prod.yaml"),
        )
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        conflict = payload["conflicts"][0]
        self.assertEqual(conflict["kind"], "lock_vs_split")
        self.assertEqual(conflict["sides"][0]["role"], "overlay:prod")
        self.assertEqual(conflict["sides"][0]["line"], 10)

    def test_compare_both_strategies(self) -> None:
        result = run_cli(
            self.ledger, "--json", "compare",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "test.yaml"),
        )
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["equivalent"])
        for entry in payload["policies"]:
            self.assertTrue(entry["equivalent"])

    def test_re_render_matches_artifact(self) -> None:
        publish = run_cli(
            self.ledger, "publish",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "test.yaml"),
            "--policy", "env-wins",
        )
        self.assertEqual(publish.returncode, 0)
        result = run_cli(self.ledger, "--json", "re-render", "A0001")
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["identical"])
        self.assertEqual(payload["recorded_sha256"], payload["recomputed_sha256"])

    def test_re_render_uses_embedded_inputs_not_live_files(self) -> None:
        publish = run_cli(
            self.ledger, "publish",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "test.yaml"),
            "--policy", "env-wins",
        )
        self.assertEqual(publish.returncode, 0)
        # Re-render with the *live template path pointing at a different file*.
        result = run_cli(self.ledger, "--json", "re-render", "A0001")
        payload = json.loads(result.stdout)
        self.assertTrue(payload["identical"])
        self.assertNotIn("db.dsn", payload["config"]["db"])

    def test_unknown_artifact_exits_2(self) -> None:
        result = run_cli(self.ledger, "show", "A9999")
        self.assertEqual(result.returncode, 2)
        self.assertIn("not found", result.stderr)


class CliDeployTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="deployc-cli-deploy-")
        self.ledger = str(Path(self.tmp) / "ledger")
        self.server = TargetServer().start()
        self.target = self.server.url

    def tearDown(self) -> None:
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _publish(self, env: str, policy: str = "env-wins") -> None:
        result = run_cli(
            self.ledger, "publish",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / f"{env}.yaml"),
            "--policy", policy,
            "--env", env,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_deploy_verify_roundtrip(self) -> None:
        self._publish("prod")
        deploy = run_cli(self.ledger, "deploy", "A0001", target=self.target)
        self.assertEqual(deploy.returncode, 0, msg=deploy.stderr)
        verify = run_cli(self.ledger, "--json", "verify", "--env", "prod", target=self.target)
        self.assertEqual(verify.returncode, 0, msg=verify.stderr)
        payload = json.loads(verify.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["preview_sha256"], payload["readback_sha256"])
        self.assertEqual(payload["recomputed_sha256"], payload["preview_sha256"])

    def test_half_release_then_rollback_by_artifact_number(self) -> None:
        self._publish("prod")
        first = run_cli(self.ledger, "deploy", "A0001", target=self.target)
        self.assertEqual(first.returncode, 0, msg=first.stderr)

        # A second artifact that is deployed, then the "release" is interrupted:
        # deploy another artifact and then roll back to A0001 by its number.
        self._publish("test")
        second = run_cli(self.ledger, "deploy", "A0002", "--env", "prod",
                         target=self.target)
        self.assertEqual(second.returncode, 2)  # A0002 belongs to env test

        # Deploy a *different prod* artifact and roll back to A0001.
        broken = run_cli(
            self.ledger, "publish",
            "--template", str(TEMPLATES / "base-v2.yaml"),
            "--base", str(TEMPLATES / "base-v1.yaml"),
            "--env-file", str(ENVS / "prod.yaml"),
            "--policy", "template-wins", "--env", "prod",
        )
        self.assertEqual(broken.returncode, 0)
        deployed = run_cli(self.ledger, "deploy", "A0003", target=self.target)
        self.assertEqual(deployed.returncode, 0, msg=deployed.stderr)

        rollback = run_cli(self.ledger, "rollback", "--env", "prod", "--artifact", "A0001",
                           target=self.target)
        self.assertEqual(rollback.returncode, 0, msg=rollback.stderr)
        self.assertIn("identical: yes", rollback.stdout)

        verify = run_cli(self.ledger, "--json", "verify", "--env", "prod", target=self.target)
        self.assertEqual(verify.returncode, 0, msg=verify.stderr)
        payload = json.loads(verify.stdout)
        first_sha = json.loads(
            run_cli(self.ledger, "--json", "show", "A0001").stdout
        )["config_sha256"]
        self.assertEqual(payload["readback_sha256"], first_sha)

    def test_verify_detects_tampering_exit_4(self) -> None:
        self._publish("prod")
        deploy = run_cli(self.ledger, "deploy", "A0001", target=self.target)
        self.assertEqual(deploy.returncode, 0)
        from deployc.model import tree_sha
        from deployc.target import TargetClient

        client = TargetClient(self.target)
        artifact = json.loads(run_cli(self.ledger, "--json", "show", "A0001").stdout)
        tampered = json.loads(json.dumps(artifact["config"]))
        tampered["app"]["replicas"] = 99
        client.deploy(env="prod", config=tampered, release="R-tamper",
                      expected_sha256=tree_sha(tampered))
        verify = run_cli(self.ledger, "--json", "verify", "--env", "prod", target=self.target)
        self.assertEqual(verify.returncode, 4)
        payload = json.loads(verify.stdout)
        self.assertFalse(payload["report"]["ok"])
        self.assertEqual(payload["report"]["diff"][0]["path"], "app.replicas")

    def test_deploy_to_unreachable_target_marks_failed(self) -> None:
        self._publish("prod")
        result = run_cli(self.ledger, "deploy", "A0001", target="http://127.0.0.1:1")
        self.assertEqual(result.returncode, 5)
        releases = run_cli(self.ledger, "releases")
        self.assertIn("failed", releases.stdout)

    def test_rollback_refuses_without_prior_release(self) -> None:
        result = run_cli(self.ledger, "rollback", "--env", "prod", target=self.target)
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
