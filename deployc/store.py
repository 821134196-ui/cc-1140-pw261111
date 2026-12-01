"""Artifact and release ledger.

Layout under ``<ledger>/`` (default ``.deployc``)::

    counter.json            # {"artifacts": N} -- monotonic, never reused
    artifacts/A0001.json    # immutable render artifact
    artifacts/A0001.txt     # human-readable canonical config
    releases/R0001.json     # release record referencing an artifact
    effective/<env>.json    # last release this compiler believes is live
    target-state.json       # cached target metadata (server url, last deploy)
    lock                    # flock-protected ledger mutations

Artifact contents are immutable once written (``O_EXCL``).  An artifact embeds
the complete input snapshot and the rendered config, so
``re-render A0001`` reproduces the *same* SHA even after template and overlay
files have changed or been deleted.  ``verify`` re-renders a release's
artifact and checks it against the target's readback.

Artifact IDs keep the familiar ``A0001`` shape; the CLI accepts ``A0001``,
``1``, or ``0001`` interchangeably.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .errors import DeploycError, StoreError
from .model import tree_sha
from .render import (
    InputSet,
    MergeInput,
    RenderOutcome,
    inputs_from_snapshot,
    render,
    snapshot,
    snapshot_hashes,
)

ARTIFACT_PREFIX = "A"
RELEASE_PREFIX = "R"
KNOWN_RELEASE_STATES = ("pending", "deploying", "deployed", "failed", "rolled_back")


def _artifact_id(number: int) -> str:
    return f"{ARTIFACT_PREFIX}{number:04d}"


def _release_id(number: int) -> str:
    return f"{RELEASE_PREFIX}{number:04d}"


def parse_artifact_id(value: str | int) -> int:
    """Accept ``A0001``, ``1``, ``0001``, or an int."""
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if text[:1] in (ARTIFACT_PREFIX, "a"):
            text = text[1:]
        if not text.isdigit():
            raise StoreError(f"invalid artifact number {value!r}; expected A0001 or 1")
        number = int(text)
    else:
        raise StoreError(f"invalid artifact number {value!r}")
    if number <= 0:
        raise StoreError(f"invalid artifact number {value!r}; must be positive")
    return number


def parse_release_id(value: str | int) -> int:
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if text[:1] in (RELEASE_PREFIX, "r"):
            text = text[1:]
        if not text.isdigit():
            raise StoreError(f"invalid release number {value!r}; expected R0001 or 1")
        number = int(text)
    else:
        raise StoreError(f"invalid release number {value!r}")
    if number <= 0:
        raise StoreError(f"invalid release number {value!r}; must be positive")
    return number


def _write_json_exclusive(path: Path, data: Any) -> None:
    payload = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise StoreError(f"refusing to overwrite immutable record {path.name}") from None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        raise


def _write_text_exclusive(path: Path, text: str) -> None:
    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise StoreError(f"refusing to overwrite immutable record {path.name}") from None
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(text)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        raise StoreError(f"record not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise StoreError(f"corrupt JSON in {path}: {exc}") from None
    if not isinstance(data, dict):
        raise StoreError(f"record {path} is not a JSON object")
    return data


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Artifact:
    id: str
    number: int
    data: dict[str, Any]

    @property
    def sha(self) -> str:
        return self.data["config_sha256"]

    @property
    def config(self) -> dict[str, Any]:
        return self.data["config"]

    @property
    def env(self) -> str:
        return self.data["env"]

    @property
    def inputs(self) -> dict[str, Any]:
        return self.data["inputs"]

    @property
    def created_at(self) -> str:
        return self.data["created_at"]

    def re_render(self) -> RenderOutcome:
        """Rebuild the configuration from embedded inputs only."""
        inputs = inputs_from_snapshot(self.inputs)
        outcome = render(
            inputs,
            env=self.env,
            strategy=self.data["strategy"],
            policy=self.data["policy"],
        )
        if tree_sha(outcome.tree) != self.sha:
            raise StoreError(
                f"artifact {self.id} re-rendered to {outcome.sha[:16]} but records "
                f"{self.sha[:16]}; embedded inputs cannot reproduce the config"
            )
        return outcome

    def verify_integrity(self) -> None:
        recomputed = snapshot_hashes(self.inputs)
        recorded = self.inputs.get("hashes", {})
        if recorded and recomputed.get("template") != recorded.get("template"):
            raise StoreError(f"artifact {self.id} template snapshot was tampered with")
        if recorded and recomputed.get("overlays") != recorded.get("overlays"):
            raise StoreError(f"artifact {self.id} overlay snapshot was tampered with")
        if tree_sha(self.config) != self.sha:
            raise StoreError(
                f"artifact {self.id} config does not hash to its recorded SHA"
            )


@dataclass
class Release:
    id: str
    number: int
    data: dict[str, Any]
    @property
    def artifact_id(self) -> str:
        return self.data["artifact"]

    @property
    def env(self) -> str:
        return self.data["env"]

    @property
    def status(self) -> str:
        return self.data["status"]

    @property
    def preview_sha(self) -> str:
        return self.data["preview_sha256"]

    @property
    def deployed_sha(self) -> str | None:
        return self.data.get("deployed_sha256")

    @property
    def readback_sha(self) -> str | None:
        return self.data.get("readback_sha256")

    def to_public(self) -> dict[str, Any]:
        return dict(self.data)


class Ledger:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.artifacts_dir = self.root / "artifacts"
        self.releases_dir = self.root / "releases"
        self.effective_dir = self.root / "effective"
        self.counter_path = self.root / "counter.json"
        self.lock_path = self.root / "lock"

    # -- infrastructure ----------------------------------------------------

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        self.effective_dir.mkdir(parents=True, exist_ok=True)
        if not self.lock_path.exists():
            self.lock_path.touch()

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        self.ensure()
        with self.lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _next_number(self, kind: str) -> int:
        counter = {"artifacts": 0, "releases": 0}
        if self.counter_path.exists():
            counter.update(_read_json(self.counter_path))
        number = int(counter.get(kind, 0)) + 1
        counter[kind] = number
        _write_json_atomic(self.counter_path, counter)
        return number

    def exists(self) -> bool:
        return self.root.exists()

    # -- artifacts ---------------------------------------------------------

    def artifact_path(self, number: int) -> Path:
        return self.artifacts_dir / f"{_artifact_id(number)}.json"

    def artifact_text_path(self, number: int) -> Path:
        return self.artifacts_dir / f"{_artifact_id(number)}.txt"

    def get_artifact(self, ref: str | int) -> Artifact:
        number = parse_artifact_id(ref)
        path = self.artifact_path(number)
        data = _read_json(path)
        artifact = Artifact(id=_artifact_id(number), number=number, data=data)
        artifact.verify_integrity()
        return artifact

    def publish(
        self,
        inputs: MergeInput,
        *,
        env: str,
        strategy: str = "merge",
        policy: str = "strict",
        created_at: str | None = None,
    ) -> Artifact:
        """Render, persist, and return the artifact.  Fully deterministic."""
        from .model import canonical_text

        outcome = render(inputs, env=env, strategy=strategy, policy=policy)
        data = snapshot(inputs, env)
        data["hashes"] = snapshot_hashes(data)
        record = {
            "id": None,
            "env": env,
            "strategy": strategy,
            "policy": policy,
            "config": outcome.tree,
            "config_sha256": outcome.sha,
            "inputs": data,
            "conflicts": outcome.conflicts(),
            "provenance": outcome.result.provenance_dict(),
            "notes": outcome.result.notes,
            "created_at": created_at or _now(),
        }
        with self.locked():
            number = self._next_number("artifacts")
            record["id"] = _artifact_id(number)
            _write_json_exclusive(self.artifact_path(number), record)
            _write_text_exclusive(self.artifact_text_path(number), canonical_text(outcome.tree))
        return Artifact(id=_artifact_id(number), number=number, data=record)

    def render_from_file(
        self,
        input_set: InputSet,
        *,
        strategy: str = "merge",
        policy: str = "strict",
    ) -> RenderOutcome:
        inputs = input_set.load()
        return render(inputs, env=input_set.env, strategy=strategy, policy=policy)

    def publish_from_file(
        self,
        input_set: InputSet,
        *,
        strategy: str = "merge",
        policy: str = "strict",
    ) -> Artifact:
        return self.publish(
            input_set.load(),
            env=input_set.env,
            strategy=strategy,
            policy=policy,
        )

    def list_artifacts(self) -> list[Artifact]:
        if not self.artifacts_dir.exists():
            return []
        out: list[Artifact] = []
        for path in sorted(self.artifacts_dir.glob(f"{ARTIFACT_PREFIX}*.json")):
            number = parse_artifact_id(path.stem)
            out.append(Artifact(id=path.stem, number=number, data=_read_json(path)))
        return out

    # -- releases ----------------------------------------------------------

    def release_path(self, number: int) -> Path:
        return self.releases_dir / f"{_release_id(number)}.json"

    def get_release(self, ref: str | int) -> Release:
        number = parse_release_id(ref)
        data = _read_json(self.release_path(number))
        status = data.get("status")
        if status not in KNOWN_RELEASE_STATES:
            raise StoreError(f"release {_release_id(number)} has unknown status {status!r}")
        return Release(id=_release_id(number), number=number, data=data)

    def list_releases(self, env: str | None = None) -> list[Release]:
        if not self.releases_dir.exists():
            return []
        out: list[Release] = []
        for path in sorted(self.releases_dir.glob(f"{RELEASE_PREFIX}*.json")):
            data = _read_json(path)
            if env is not None and data.get("env") != env:
                continue
            out.append(Release(id=path.stem, number=parse_release_id(path.stem), data=data))
        return out

    def create_release(
        self,
        artifact: Artifact,
        *,
        target: str | None = None,
        supersedes: str | None = None,
        rollback_of: str | None = None,
    ) -> Release:
        """Create a pending release record.  Status transitions are separate."""
        data = {
            "id": None,
            "env": artifact.env,
            "artifact": artifact.id,
            "preview_sha256": artifact.sha,
            "status": "pending",
            "target": target,
            "supersedes": supersedes,
            "rollback_of": rollback_of,
            "deployed_sha256": None,
            "readback_sha256": None,
            "created_at": _now(),
            "history": [
                {"at": _now(), "status": "pending", "note": "release record created"},
            ],
        }
        with self.locked():
            number = self._next_number("releases")
            data["id"] = _release_id(number)
            _write_json_exclusive(self.release_path(number), data)
        return Release(id=_release_id(number), number=number, data=data)

    _allowed_transitions = {
        "pending": {"deploying", "failed"},
        "deploying": {"deployed", "failed", "pending"},
        "deployed": {"rolled_back", "failed"},
        "failed": {"pending"},
        "rolled_back": set(),
    }

    def transition(
        self,
        release: Release,
        status: str,
        *,
        note: str | None = None,
        **fields: Any,
    ) -> Release:
        if status not in KNOWN_RELEASE_STATES:
            raise StoreError(f"unknown release status {status!r}")
        allowed = self._allowed_transitions.get(release.status, set())
        if status not in allowed and status != release.status:
            raise StoreError(
                f"illegal release transition {release.id}: "
                f"{release.status} -> {status} (allowed: {sorted(allowed) or 'none'})"
            )
        data = dict(release.data)
        data.update(fields)
        data["status"] = status
        history = list(data.get("history", []))
        entry = {"at": _now(), "status": status}
        if note:
            entry["note"] = note
        history.append(entry)
        data["history"] = history
        with self.locked():
            _write_json_atomic(self.release_path(release.number), data)
            if status == "deployed":
                _write_json_atomic(self.effective_path(release.env), {
                    "env": release.env,
                    "release": release.id,
                    "artifact": data["artifact"],
                    "sha256": data.get("readback_sha256") or data.get("deployed_sha256"),
                    "target": data.get("target"),
                    "at": _now(),
                })
        return Release(id=release.id, number=release.number, data=data)

    def effective_path(self, env: str) -> Path:
        return self.effective_dir / f"{env}.json"

    def effective(self, env: str) -> dict[str, Any] | None:
        path = self.effective_path(env)
        if not path.exists():
            return None
        return _read_json(path)

    def previous_deployed(self, env: str, before: Release | None = None) -> Release | None:
        """The latest release that was deployed before ``before`` (if any)."""
        releases = self.list_releases(env)
        for release in reversed(releases):
            if before is not None and release.number >= before.number:
                continue
            if release.status == "deployed":
                return release
        return None

    # -- misc --------------------------------------------------------------

    def target_state(self) -> dict[str, Any]:
        path = self.root / "target-state.json"
        if not path.exists():
            return {}
        return _read_json(path)

    def set_target_state(self, **fields: Any) -> dict[str, Any]:
        data = self.target_state()
        data.update(fields)
        data["updated_at"] = _now()
        with self.locked():
            _write_json_atomic(self.root / "target-state.json", data)
        return data


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_ledger() -> Ledger:
    return Ledger(os.environ.get("DEPLOYC_LEDGER", ".deployc"))


__all__ = [
    "Artifact",
    "Release",
    "Ledger",
    "InputSet",
    "default_ledger",
    "parse_artifact_id",
    "parse_release_id",
    "DeploycError",
]
