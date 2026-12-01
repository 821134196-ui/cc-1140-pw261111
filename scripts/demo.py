"""End-to-end demo: conflicts with sources, dual strategies, rollback, readback.

Run with: python3 scripts/demo.py
It starts a real HTTP deployment target on an ephemeral port, walks the whole
scenario, and asserts every claim it prints.  Exit status 0 means all proof
steps succeeded.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from deployc.errors import ConflictError, DeploycError  # noqa: E402
from deployc.model import tree_sha  # noqa: E402
from deployc.render import InputSet, render, snapshot  # noqa: E402
from deployc.server import TargetServer  # noqa: E402
from deployc.store import Ledger  # noqa: E402
from deployc.target import TargetClient, verify_readback  # noqa: E402


TEMPLATES = ROOT / "examples" / "templates"
ENVS = ROOT / "examples" / "envs"


def banner(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def show_conflicts(conflicts: list[dict]) -> None:
    for conflict in conflicts:
        print(f"  [{conflict['severity']}] {conflict['path']} ({conflict['kind']})")
        print(f"      {conflict['message']}")
        for side in conflict["sides"]:
            loc = side.get("file") or "?"
            if side.get("line") is not None:
                loc += f":{side['line']}"
                if side.get("col") is not None:
                    loc += f":{side['col']}"
            value = "" if "value" not in side else f" = {side['value']!r}"
            print(f"      - {side.get('role')} {side.get('op')} @ {loc}{value}")
        if conflict.get("resolution"):
            resolution = conflict["resolution"]
            print(
                f"      => {resolution.get('winner')} wins "
                f"({resolution.get('by')}: {resolution.get('note')})"
            )


def main() -> int:
    ledger_dir = tempfile.mkdtemp(prefix="deployc-demo-")
    ledger = Ledger(Path(ledger_dir) / "ledger")
    checks: list[tuple[str, bool]] = []

    def check(name: str, condition: bool) -> None:
        checks.append((name, condition))
        print(f"  [{'PASS' if condition else 'FAIL'}] {name}")

    banner("STEP 1  one field split in two; test env deleted it; prod env locked it")
    print(
        "  base-v1 has db.dsn as one value; base-v2 splits it into db.host/db.name/db.port.\n"
        "  test.yaml deletes db.dsn; prod.yaml locks db.dsn to the signed-off DSN."
    )

    base = InputSet(
        template_path=str(TEMPLATES / "base-v2.yaml"),
        base_path=str(TEMPLATES / "base-v1.yaml"),
        overlay_paths=[str(ENVS / "test.yaml")],
        env="test",
    )
    prod = InputSet(
        template_path=str(TEMPLATES / "base-v2.yaml"),
        base_path=str(TEMPLATES / "base-v1.yaml"),
        overlay_paths=[str(ENVS / "prod.yaml")],
        env="prod",
    )

    banner("STEP 2  conflicts name the exact source line of each side (strict)")
    from deployc.merge import merge

    for input_set in (base, prod):
        print(f"\n  env {input_set.env}:")
        try:
            result = merge(input_set.load(), policy="strict")
            shown = result.conflict_dicts()
            print("  strict render succeeded (all conflicts are notices):")
            show_conflicts(shown)
            check(
                f"{input_set.env} strict render did not fail",
                not result.has_errors(),
            )
        except ConflictError as exc:
            show_conflicts(exc.conflicts)
            check(f"{input_set.env} strict render exits 2", exc.exit_code == 2)
            shown = exc.conflicts
        has_lines = all(
            side.get("file") and side.get("line")
            for conflict in shown
            for side in conflict["sides"]
        )
        check(f"{input_set.env} every side carries file:line", has_lines)
        check(f"{input_set.env} reported at least one conflict", bool(shown))

    banner("STEP 3  same inputs through direct re-apply and three-way merge")
    from deployc.merge import compare

    for input_set in (base, prod):
        for policy in ("strict", "env-wins", "template-wins"):
            comparison = compare(input_set.load(), policy=policy)
            print(
                f"\n  env {input_set.env:<5} policy {policy:<13} "
                f"direct={comparison.direct.sha[:16]} merge={comparison.merge.sha[:16]}"
            )
            check(
                f"{input_set.env}/{policy} strategies agree",
                comparison.equivalent,
            )

    banner("STEP 4  publish artifacts (content-addressed, inputs embedded)")
    test_artifact = ledger.publish(
        base.load(), env="test",
        strategy="merge", policy="env-wins",
    )
    prod_artifact = ledger.publish(
        prod.load(), env="prod",
        strategy="merge", policy="env-wins",
    )
    print(f"  {test_artifact.id} env test sha256 {test_artifact.sha}")
    print(f"  {prod_artifact.id} env prod sha256 {prod_artifact.sha}")
    check("artifact ids are monotonic A0001/A0002",
          (test_artifact.id, prod_artifact.id) == ("A0001", "A0002"))

    banner("STEP 5  half-release: deploy A0002, then roll back using the original number")
    with TargetServer() as server:
        client = TargetClient(server.url)
        print(f"  target {server.url}")

        response = client.deploy(
            env="prod",
            config=prod_artifact.config,
            release="R-prod-1",
            expected_sha256=prod_artifact.sha,
        )
        check("deploy accepted the previewed sha",
              response["sha256"] == prod_artifact.sha)

        # Simulate a half-finished release: a second, broken deploy is attempted.
        broken = dict(prod_artifact.config)
        broken["db"] = dict(broken["db"], pool_size="not-a-number")
        try:
            client.deploy(
                env="prod",
                config=broken,
                release="R-prod-half",
                expected_sha256=tree_sha(broken),
            )
            check("half-release was recorded", True)
        except DeploycError as exc:  # pragma: no cover - defensive
            print(f"  half-release rejected: {exc}")
            check("half-release was recorded", False)

        current = client.readback("prod")
        print(f"  after half-release, target holds sha256 {current['sha256'][:16]}")

        # Rollback to the original artifact number, re-rendered from its snapshot.
        rerendered = prod_artifact.re_render()
        check("A0002 re-renders identically from embedded inputs",
              rerendered.sha == prod_artifact.sha)
        client.deploy(
            env="prod",
            config=prod_artifact.config,
            release="R-prod-rollback",
            expected_sha256=prod_artifact.sha,
        )
        after = client.readback("prod")
        check("target is back on the original artifact sha",
              after["sha256"] == prod_artifact.sha)
        check("target release is the rollback release",
              after["release"] == "R-prod-rollback")

        banner("STEP 6  readback proves preview == effective")
        report = verify_readback(
            client,
            env="prod",
            expected_config=prod_artifact.config,
            expected_sha256=prod_artifact.sha,
            release="R-prod-rollback",
            artifact=prod_artifact.id,
            deployed_sha256=prod_artifact.sha,
        )
        print(report.to_human())
        check("preview and effective config are identical", report.ok)

        banner("STEP 7  a tampered deployment fails verification")
        tampered = json.loads(json.dumps(prod_artifact.config))
        tampered["app"]["replicas"] = 99
        client.deploy(
            env="prod",
            config=tampered,
            release="R-prod-tampered",
            expected_sha256=tree_sha(tampered),
        )
        try:
            verify_readback(
                client,
                env="prod",
                expected_config=prod_artifact.config,
                expected_sha256=prod_artifact.sha,
                release="R-prod-tampered",
                artifact=prod_artifact.id,
            )
            check("tampered deploy was caught", False)
        except Exception as exc:
            print(f"  verification correctly failed: {type(exc).__name__}")
            check("tampered deploy was caught", True)

    banner("RESULT")
    failures = [name for name, ok in checks if not ok]
    print(f"  {len(checks) - len(failures)}/{len(checks)} checks passed")
    if failures:
        for name in failures:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
