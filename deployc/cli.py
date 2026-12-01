"""Command-line interface for deployc.

Exit codes (documented in the README and stable for scripting):

    0   success
    1   unexpected internal failure
    2   bad input, strict-policy conflicts, or ledger inconsistency
    4   readback verification failed
    5   deployment target rejected the request or was unreachable
"""

from __future__ import annotations

import json
import sys
from typing import Any, Sequence

from . import __version__
from .errors import (
    ConflictError,
    DeploycError,
    InputError,
    StoreError,
    TargetError,
    VerificationError,
)
from .merge import POLICIES, Comparison, MergeInput, compare, merge
from .model import canonical_text
from .overlay import load_overlay
from .render import InputSet, inputs_from_snapshot, render, snapshot
from .store import Artifact, Ledger, Release, default_ledger, parse_artifact_id, parse_release_id
from .target import TargetClient, verify_readback
from .template import load_template


# --------------------------------------------------------------------------
# output helpers
# --------------------------------------------------------------------------


class _Out:
    def __init__(self, json_mode: bool, quiet: bool) -> None:
        self.json_mode = json_mode
        self.quiet = quiet

    def emit(self, data: Any, text: str | None = None) -> None:
        if self.json_mode:
            print(json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False))
        elif text is not None and not self.quiet:
            print(text)

    def line(self, text: str = "") -> None:
        if self.json_mode:
            return
        if not self.quiet:
            print(text)


def _conflicts_human(conflicts: Sequence[dict[str, Any]]) -> str:
    from .merge import KIND_DESCRIPTIONS

    if not conflicts:
        return "no conflicts"
    lines = [f"{len(conflicts)} conflict(s):"]
    for conflict in conflicts:
        sides = conflict["sides"]
        lines.append(
            f"  [{conflict['severity']}] {conflict['path']} ({conflict['kind']}): "
            f"{conflict['message']}"
        )
        for side in sides:
            location = side.get("file") or "?"
            if side.get("line") is not None:
                location += f":{side['line']}"
                if side.get("col") is not None:
                    location += f":{side['col']}"
            value = "" if "value" not in side else f" = {side['value']!r}"
            note = f"   # {side['note']}" if side.get("note") else ""
            lines.append(f"      - {side.get('role')} {side.get('op')} @ {location}{value}{note}")
        if conflict.get("resolution"):
            resolution = conflict["resolution"]
            lines.append(
                f"      => winner: {resolution.get('winner')} "
                f"({resolution.get('by')}: {resolution.get('note')})"
            )
        description = KIND_DESCRIPTIONS.get(conflict["kind"])
        if description:
            lines.append(f"      ({description})")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# input construction
# --------------------------------------------------------------------------


def _input_set(args: Any) -> InputSet:
    template = getattr(args, "template", None)
    if not template:
        raise InputError("--template is required")
    overlays = list(getattr(args, "env_file", None) or [])
    env = getattr(args, "env", None) or _infer_env(overlays)
    return InputSet(
        template_path=template,
        base_path=getattr(args, "base", None),
        overlay_paths=overlays,
        env=env,
    )


def _infer_env(overlay_paths: Sequence[str]) -> str:
    for path in overlay_paths:
        try:
            overlay = load_overlay(path)
        except InputError:
            continue
        return overlay.name
    from pathlib import Path

    if overlay_paths:
        return Path(overlay_paths[0]).stem
    return "default"


def _policy(args: Any) -> str:
    policy = getattr(args, "policy", "strict")
    if policy not in POLICIES:
        raise InputError(f"unknown policy {policy!r}; expected one of {', '.join(POLICIES)}")
    return policy


def _strategy(args: Any) -> str:
    strategy = getattr(args, "strategy", "merge")
    if strategy not in ("merge", "direct"):
        raise InputError(f"unknown strategy {strategy!r}; expected 'merge' or 'direct'")
    return strategy


# --------------------------------------------------------------------------
# render / explain / compare
# --------------------------------------------------------------------------


def cmd_render(args: Any, out: _Out, ledger: Ledger) -> int:
    input_set = _input_set(args)
    inputs = input_set.load()
    outcome = render(
        inputs, env=input_set.env, strategy=_strategy(args), policy=_policy(args)
    )
    conflicts = outcome.conflicts()
    payload = outcome.to_dict()
    if args.json:
        out.emit(payload)
    elif args.output:
        from pathlib import Path

        Path(args.output).write_text(canonical_text(outcome.tree), encoding="utf-8")
        out.line(f"wrote {args.output}  sha256 {outcome.sha}")
    else:
        out.line(canonical_text(outcome.tree).rstrip())
    if conflicts:
        if not args.quiet and not args.json:
            out.line("")
        out.line(_conflicts_human(conflicts))
    if not args.json:
        out.line(f"sha256 {outcome.sha}  strategy {outcome.result.strategy}  policy {outcome.result.policy}")
    return 0


def cmd_explain(args: Any, out: _Out, ledger: Ledger) -> int:
    input_set = _input_set(args)
    inputs = input_set.load()
    policy = _policy(args)
    strategy = _strategy(args)
    try:
        result = merge(inputs, policy=policy, strategy=strategy)
    except ConflictError as exc:
        conflicts = exc.conflicts
        if args.json:
            out.emit({"conflicts": conflicts, "policy": policy, "strategy": strategy})
        else:
            out.line(_conflicts_human(conflicts))
            out.line(f"sha256 (not rendered): strict policy failed")
        return exc.exit_code
    payload = {
        "env": input_set.env,
        "strategy": strategy,
        "policy": policy,
        "sha256": result.sha,
        "conflicts": result.conflict_dicts(),
        "notes": result.notes,
        "provenance": result.provenance_dict(),
    }
    if args.json:
        out.emit(payload)
    else:
        out.line(_conflicts_human(result.conflict_dicts()))
        if result.notes:
            out.line("")
            out.line("merge notes:")
            for note in result.notes:
                out.line(f"  {note['path']}: {note['did']}  ({note['by']})")
        out.line("")
        out.line("provenance for every effective leaf:")
        for path in sorted(result.provenance):
            out.line(f"  {path} = {result.leaves[path]!r}")
            out.line(f"      from {result.provenance[path].describe()}")
        out.line(f"sha256 {result.sha}  strategy {strategy}  policy {policy}")
    return 0 if not [c for c in result.conflict_dicts() if c["severity"] == "error"] or policy != "strict" else 2


def cmd_compare(args: Any, out: _Out, ledger: Ledger) -> int:
    input_set = _input_set(args)
    inputs = input_set.load()
    policies = list(args.policies) if args.policies else ["strict", "env-wins", "template-wins"]
    results: list[dict[str, Any]] = []
    all_ok = True
    for policy in policies:
        if policy not in POLICIES:
            raise InputError(f"unknown policy {policy!r}")
        comparison = compare(inputs, policy=policy)
        all_ok = all_ok and comparison.equivalent
        results.append({"policy": policy, **comparison.to_dict()})
    payload = {
        "env": input_set.env,
        "inputs": input_set.describe(),
        "strategies": ["direct", "merge"],
        "equivalent": all_ok,
        "policies": results,
    }
    if args.json:
        out.emit(payload)
    else:
        out.line(f"inputs: template={input_set.template_path or '<artifact>'} base={input_set.base_path} envs={input_set.overlay_paths}")
        for result in results:
            verdict = "EQUIVALENT" if result["equivalent"] else "DIFFERENT"
            out.line(
                f"  policy {result['policy']}: {verdict}  "
                f"direct sha256 {result['direct']['sha']}  "
                f"merge sha256 {result['merge']['sha']}"
            )
            if result["tree_diff"]:
                for change in result["tree_diff"]:
                    out.line(f"      tree diff {change}")
            if result["conflict_diff"]:
                for change in result["conflict_diff"]:
                    out.line(f"      conflict diff {change}")
        out.line("RESULT: " + ("both strategies agree on the same inputs" if all_ok else "strategies disagree"))
    return 0 if all_ok else 2


# --------------------------------------------------------------------------
# artifact commands
# --------------------------------------------------------------------------


def cmd_publish(args: Any, out: _Out, ledger: Ledger) -> int:
    input_set = _input_set(args)
    policy = _policy(args)
    strategy = _strategy(args)
    inputs = input_set.load()
    result = merge(inputs, policy=policy, strategy=strategy)
    artifact = ledger.publish(inputs, env=input_set.env, strategy=strategy, policy=policy)
    payload = {
        "artifact": artifact.id,
        "env": artifact.env,
        "sha256": artifact.sha,
        "strategy": strategy,
        "policy": policy,
        "conflicts": artifact.data["conflicts"],
        "ledger": str(ledger.root),
    }
    if args.json:
        out.emit(payload)
    else:
        out.line(f"published artifact {artifact.id} for env {artifact.env}")
        out.line(f"  sha256 {artifact.sha}")
        out.line(f"  config file {ledger.artifact_text_path(artifact.number)}")
        out.line(f"  ledger {ledger.root}")
        if artifact.data["conflicts"]:
            if not args.quiet:
                out.line("")
            out.line(_conflicts_human(artifact.data["conflicts"]))
    return 0


def _artifact_or_fail(ledger: Ledger, ref: str, out: _Out, as_json: bool) -> Artifact:
    artifact = ledger.get_artifact(ref)
    return artifact


def cmd_show(args: Any, out: _Out, ledger: Ledger) -> int:
    artifact = ledger.get_artifact(args.artifact)
    if args.json:
        out.emit(artifact.data)
        return 0
    out.line(f"artifact {artifact.id}  env {artifact.env}  sha256 {artifact.sha}")
    out.line(f"  created {artifact.created_at}  strategy {artifact.data['strategy']}  policy {artifact.data['policy']}")
    inputs = artifact.inputs
    out.line(f"  template {inputs['template']['path']}  sha256 {inputs['template']['sha256']}")
    if inputs.get("base"):
        out.line(f"  base     {inputs['base']['path']}  sha256 {inputs['base']['sha256']}")
    for overlay in inputs.get("overlays", []):
        out.line(f"  overlay  {overlay['path']} ({overlay['name']})  sha256 {overlay['sha256']}")
    if artifact.data["conflicts"]:
        out.line("")
        out.line(_conflicts_human(artifact.data["conflicts"]))
    out.line("")
    out.line("options in the artifact's config (what actually shipped):")
    out.line(canonical_text(artifact.config).rstrip())
    return 0


def cmd_re_render(args: Any, out: _Out, ledger: Ledger) -> int:
    """Re-render an artifact purely from its embedded input snapshot."""
    artifact = ledger.get_artifact(args.artifact)
    outcome = artifact.re_render()
    matches = outcome.sha == artifact.sha
    payload = {
        "artifact": artifact.id,
        "env": artifact.env,
        "recorded_sha256": artifact.sha,
        "recomputed_sha256": outcome.sha,
        "identical": matches,
        "config": outcome.tree,
    }
    if args.json:
        out.emit(payload)
    else:
        out.line(f"re-rendering artifact {artifact.id} from its embedded input snapshot")
        out.line(f"  template {artifact.inputs['template']['path']}")
        if artifact.inputs.get("base"):
            out.line(f"  base     {artifact.inputs['base']['path']}")
        for overlay in artifact.inputs.get("overlays", []):
            out.line(f"  overlay  {overlay['path']} ({overlay['name']})")
        out.line(f"  recorded sha256   {artifact.sha}")
        out.line(f"  recomputed sha256 {outcome.sha}")
        if args.output:
            from pathlib import Path

            Path(args.output).write_text(canonical_text(outcome.tree), encoding="utf-8")
            out.line(f"  wrote {args.output}")
        else:
            out.line("")
            out.line(canonical_text(outcome.tree).rstrip())
        out.line("")
        out.line("RESULT: byte-identical" if matches else "RESULT: MISMATCH")
    return 0 if matches else 2


def cmd_artifacts(args: Any, out: _Out, ledger: Ledger) -> int:
    artifacts = ledger.list_artifacts()
    payload = [
        {
            "artifact": artifact.id,
            "env": artifact.env,
            "sha256": artifact.sha,
            "created_at": artifact.created_at,
            "strategy": artifact.data["strategy"],
            "policy": artifact.data["policy"],
            "conflicts": len(artifact.data["conflicts"]),
        }
        for artifact in artifacts
    ]
    if args.json:
        out.emit(payload)
    else:
        if not artifacts:
            out.line("no artifacts")
        for entry in payload:
            out.line(
                f"{entry['artifact']}  {entry['env']:<8} {entry['sha256'][:16]}  "
                f"{entry['created_at']}  {entry['strategy']}/{entry['policy']}  "
                f"{entry['conflicts']} conflict(s)"
            )
    return 0


# --------------------------------------------------------------------------
# release lifecycle
# ----------------------------------------------------------------------------------


def _client_from_args(args: Any) -> TargetClient:
    return TargetClient(args.target, token=getattr(args, "token", None))


def cmd_deploy(args: Any, out: _Out, ledger: Ledger) -> int:
    """Deploy an artifact.  Status: pending -> deploying -> deployed/failed.

    If the target rejects or is unreachable *after* the attempt began, the
    release is marked ``failed`` (never silently pending), and the ledger's
    effective state is left untouched.  ``rollback`` covers the case where
    the target accepted the config but readback failed.
    """
    artifact = ledger.get_artifact(args.artifact)
    if args.env and args.env != artifact.env:
        raise StoreError(
            f"artifact {artifact.id} targets env {artifact.env!r}, not {args.env!r}"
        )
    env = artifact.env
    previous = ledger.previous_deployed(env)
    release = ledger.create_release(
        artifact,
        target=args.target,
        supersedes=previous.id if previous else None,
        rollback_of=getattr(args, "rollback_of", None),
    )
    out.line(f"release {release.id}: {release.status} (artifact {artifact.id}, env {env})")

    if args.dry_run:
        out.line("dry run: not contacting the target")
        if args.json:
            out.emit({"release": release.to_public(), "artifact": artifact.id, "dry_run": True})
        return 0

    client = _client_from_args(args)
    release = ledger.transition(
        release, "deploying", note=f"posting artifact {artifact.id} to {args.target}"
    )
    try:
        response = client.deploy(
            env=env,
            config=artifact.config,
            release=release.id,
            expected_sha256=artifact.sha,
        )
    except TargetError as exc:
        failed = ledger.transition(release, "failed", note=f"target error: {exc.message}")
        if args.json:
            out.emit({"release": failed.to_public(), "error": exc.message})
        else:
            out.line(f"release {failed.id} FAILED: {exc.message}")
        return exc.exit_code

    deployed_sha = response.get("sha256")
    updated = ledger.transition(
        release,
        "deployed",
        note="target accepted the config",
        deployed_sha256=deployed_sha,
        readback_sha256=deployed_sha,
    )
    payload = {
        "release": updated.to_public(),
        "artifact": artifact.id,
        "deployed_sha256": deployed_sha,
        "preview_sha256": artifact.sha,
        "match": deployed_sha == artifact.sha,
    }
    if args.json:
        out.emit(payload)
    else:
        out.line(f"release {updated.id} DEPLOYED to {args.target} env {env}")
        out.line(f"  preview  sha256 {artifact.sha}")
        out.line(f"  deployed sha256 {deployed_sha}")
        out.line("  target accepted exactly the previewed config" if deployed_sha == artifact.sha else "  MISMATCH")
    return 0 if deployed_sha == artifact.sha else 4


def cmd_rollback(args: Any, out: _Out, ledger: Ledger) -> int:
    """Roll an environment back to a prior release (or its artifact)."""
    env = args.env
    current = ledger.effective(env)
    target_release: Release | None = None

    if args.release:
        candidate = ledger.get_release(args.release)
        if candidate.env != env:
            raise StoreError(f"release {candidate.id} belongs to env {candidate.env!r}")
        if candidate.status != "deployed":
            raise StoreError(
                f"release {candidate.id} is {candidate.status}; only deployed releases can be rolled back to"
            )
        target_release = candidate
    elif args.artifact:
        artifact = ledger.get_artifact(args.artifact)
        if artifact.env != env:
            raise StoreError(f"artifact {artifact.id} belongs to env {artifact.env!r}")
        for release in reversed(ledger.list_releases(env)):
            if release.artifact_id == artifact.id and release.status == "deployed":
                target_release = release
                break
        if target_release is None:
            raise StoreError(
                f"artifact {artifact.id} was never deployed to {env!r}; "
                "publish + deploy it, or roll back to a release that did"
            )
    else:
        target_release = ledger.previous_deployed(env)
        if target_release is None:
            raise StoreError(f"no deployed release to roll {env!r} back to")

    if current and current.get("release") == target_release.id:
        out.line(f"env {env} is already on release {target_release.id}")
        if args.json:
            out.emit({"env": env, "release": target_release.id, "noop": True})
        return 0

    artifact = ledger.get_artifact(target_release.artifact_id)
    # Determinism is the point: rollback uses the *original* artifact number.
    rerendered = artifact.re_render()
    if rerendered.sha != artifact.sha:
        raise StoreError(
            f"artifact {artifact.id} no longer re-renders to its own SHA; refusing to roll back"
        )

    out.line(f"rolling env {env} back to release {target_release.id} (artifact {artifact.id})")
    out.line(f"  re-rendered artifact {artifact.id} -> sha256 {rerendered.sha} (identical: yes)")

    if args.dry_run:
        if args.json:
            out.emit({"env": env, "release": target_release.id, "artifact": artifact.id, "dry_run": True})
        return 0

    client = _client_from_args(args)
    rollback_release = ledger.create_release(
        artifact,
        target=args.target,
        rollback_of=target_release.id,
    )
    rollback_release = ledger.transition(
        rollback_release,
        "deploying",
        note=f"rollback to {target_release.id} using the original artifact number",
    )
    try:
        response = client.deploy(
            env=env,
            config=artifact.config,
            release=rollback_release.id,
            expected_sha256=artifact.sha,
        )
    except TargetError as exc:
        failed = ledger.transition(rollback_release, "failed", note=f"target error: {exc.message}")
        if args.json:
            out.emit({"release": failed.to_public(), "error": exc.message})
        else:
            out.line(f"rollback release {failed.id} FAILED: {exc.message}")
        return exc.exit_code
    deployed_sha = response.get("sha256")
    updated = ledger.transition(
        rollback_release,
        "deployed",
        note=f"rolled back from {current.get('release') if current else None} to {target_release.id}",
        deployed_sha256=deployed_sha,
        readback_sha256=deployed_sha,
    )
    # Mark the release we rolled back from.
    superseded = ledger.get_release(current["release"]) if current and current.get("release") else None
    if superseded is not None and superseded.status == "deployed":
        ledger.transition(superseded, "rolled_back", note=f"superseded by rollback release {updated.id}")

    if args.json:
        out.emit({
            "env": env,
            "rollback_release": updated.to_public(),
            "rolled_back_to": target_release.id,
            "artifact": artifact.id,
            "sha256": deployed_sha,
            "match": deployed_sha == artifact.sha,
        })
    else:
        out.line(f"rollback release {updated.id} DEPLOYED: env {env} is back on artifact {artifact.id}")
        out.line(f"  sha256 {deployed_sha}  (matches original artifact: {deployed_sha == artifact.sha})")
    return 0 if deployed_sha == artifact.sha else 4


def cmd_verify(args: Any, out: _Out, ledger: Ledger) -> int:
    env = args.env
    release: Release | None
    if args.release:
        release = ledger.get_release(args.release)
    else:
        current = ledger.effective(env)
        if current is None:
            raise StoreError(f"no effective release recorded for env {env!r}")
        release = ledger.get_release(current["release"])
    if release.env != env:
        raise StoreError(f"release {release.id} belongs to env {release.env!r}, not {env!r}")

    artifact = ledger.get_artifact(release.artifact_id)
    rerendered = artifact.re_render()
    if rerendered.sha != artifact.sha:
        raise StoreError(f"artifact {artifact.id} cannot reproduce its own SHA")

    client = _client_from_args(args)
    report = verify_readback(
        client,
        env=env,
        expected_config=artifact.config,
        expected_sha256=artifact.sha,
        release=release.id,
        artifact=artifact.id,
        deployed_sha256=release.deployed_sha,
    )
    if args.json:
        out.emit(report.to_dict())
    else:
        out.line(f"verifying release {release.id} of {env} against {args.target}")
        out.line(f"  artifact {artifact.id} re-renders to {rerendered.sha}")
        out.line(report.to_human())
    return 0 if report.ok else 4


def cmd_releases(args: Any, out: _Out, ledger: Ledger) -> int:
    releases = ledger.list_releases(args.env)
    payload = [release.to_public() for release in releases]
    if args.json:
        out.emit(payload)
    else:
        if not releases:
            out.line("no releases")
        for release in releases:
            match = ""
            if release.deployed_sha:
                match = "  match" if release.deployed_sha == release.preview_sha else "  MISMATCH"
            out.line(
                f"{release.id}  env {release.env:<8} artifact {release.artifact_id}  "
                f"{release.status:<12} preview {release.preview_sha[:16]}{match}"
            )
    return 0


def cmd_effective(args: Any, out: _Out, ledger: Ledger) -> int:
    env = args.env
    effective = ledger.effective(env)
    if effective is None:
        if args.json:
            out.emit({"env": env, "effective": None})
        else:
            out.line(f"env {env}: no release recorded as effective")
        return 0
    artifact = ledger.get_artifact(effective["artifact"])
    payload = {"env": env, "effective": effective, "config": artifact.config, "sha256": artifact.sha}
    if args.json:
        out.emit(payload)
    elif args.quiet:
        print(canonical_text(artifact.config).rstrip())
    else:
        out.line(f"env {env}: release {effective['release']}  artifact {effective['artifact']}  sha256 {effective['sha256']}")
        out.line(canonical_text(artifact.config).rstrip())
    return 0


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


def build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="deployc",
        description="Deployment configuration compiler: split-aware merges, "
        "content-addressed artifacts, deterministic rollback, readback proofs.",
    )
    parser.add_argument("--version", action="version", version=f"deployc {__version__}")
    parser.add_argument(
        "--ledger", default=None, help="ledger directory (default: $DEPLOYC_LEDGER or .deployc)"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--quiet", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_inputs(sp: Any) -> None:
        sp.add_argument("--template", required=True, help="base template (may contain splits:)")
        sp.add_argument("--base", default=None, help="previous template the env was rendered against")
        sp.add_argument("--env-file", action="append", default=[], metavar="OVERLAY",
                        help="environment overlay; repeatable, applied in order")
        sp.add_argument("--env", default=None, help="environment name (default: overlay name)")
        sp.add_argument("--strategy", choices=("merge", "direct"), default="merge")
        sp.add_argument("--policy", choices=POLICIES, default="strict")

    render_p = sub.add_parser("render", help="merge and print the effective config")
    add_inputs(render_p)
    render_p.add_argument("-o", "--output", default=None)
    render_p.set_defaults(func=cmd_render)

    explain_p = sub.add_parser("explain", help="merge and explain conflicts with their sources")
    add_inputs(explain_p)
    explain_p.set_defaults(func=cmd_explain)

    compare_p = sub.add_parser("compare", help="run direct and three-way strategies on one input set")
    add_inputs(compare_p)
    compare_p.add_argument("--policies", nargs="+", default=None)
    compare_p.set_defaults(func=cmd_compare)

    publish_p = sub.add_parser("publish", help="render and store an immutable artifact")
    add_inputs(publish_p)
    publish_p.set_defaults(func=cmd_publish)

    artifacts_p = sub.add_parser("artifacts", help="list artifacts")
    artifacts_p.set_defaults(func=cmd_artifacts)

    show_p = sub.add_parser("show", help="show an artifact and its embedded inputs")
    show_p.add_argument("artifact")
    show_p.set_defaults(func=cmd_show)

    re_p = sub.add_parser("re-render", help="rebuild an artifact's config from its embedded inputs")
    re_p.add_argument("artifact")
    re_p.add_argument("-o", "--output", default=None)
    re_p.set_defaults(func=cmd_re_render)

    def add_target(sp: Any) -> None:
        sp.add_argument("--target", required=True, help="target base URL, e.g. http://127.0.0.1:8420")
        sp.add_argument("--token", default=None)

    deploy_p = sub.add_parser("deploy", help="deploy an artifact as a new release")
    deploy_p.add_argument("artifact")
    deploy_p.add_argument("--env", default=None)
    deploy_p.add_argument("--dry-run", action="store_true")
    deploy_p.add_argument("--rollback-of", dest="rollback_of", default=None)
    add_target(deploy_p)
    deploy_p.set_defaults(func=cmd_deploy)

    rollback_p = sub.add_parser("rollback", help="roll an env back to a prior release/artifact")
    rollback_p.add_argument("--env", required=True)
    group = rollback_p.add_mutually_exclusive_group()
    group.add_argument("--release", default=None)
    group.add_argument("--artifact", default=None)
    rollback_p.add_argument("--dry-run", action="store_true")
    add_target(rollback_p)
    rollback_p.set_defaults(func=cmd_rollback)

    verify_p = sub.add_parser("verify", help="prove the target's effective config equals the preview")
    verify_p.add_argument("--env", required=True)
    verify_p.add_argument("--release", default=None)
    add_target(verify_p)
    verify_p.set_defaults(func=cmd_verify)

    releases_p = sub.add_parser("releases", help="list releases")
    releases_p.add_argument("--env", default=None)
    releases_p.set_defaults(func=cmd_releases)

    effective_p = sub.add_parser("effective", help="show the release recorded as live for an env")
    effective_p.add_argument("--env", required=True)
    effective_p.set_defaults(func=cmd_effective)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out = _Out(json_mode=args.json, quiet=args.quiet)
    ledger = Ledger(args.ledger) if args.ledger else default_ledger()
    try:
        return args.func(args, out, ledger)
    except (ConflictError,) as exc:
        if args.json:
            out.emit({"conflicts": exc.conflicts, "error": exc.message, "exit_code": exc.exit_code})
        else:
            print(exc.render(), file=sys.stderr)
            print(_conflicts_human(exc.conflicts), file=sys.stderr)
        return exc.exit_code
    except VerificationError as exc:
        if args.json:
            out.emit({"error": exc.message, "report": exc.report, "exit_code": exc.exit_code})
        else:
            print(exc.render(), file=sys.stderr)
            report = exc.report
            if report:
                for change in report.get("diff", []):
                    print(f"  {change}", file=sys.stderr)
        return exc.exit_code
    except DeploycError as exc:
        if args.json:
            out.emit({"error": exc.message, "details": exc.details, "exit_code": exc.exit_code})
        else:
            print(exc.render(), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
