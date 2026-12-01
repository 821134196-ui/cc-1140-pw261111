"""Loading inputs into a merge request, and snapshotting them for artifacts."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import InputError
from .merge import Comparison, MergeInput, MergeResult, compare, merge
from .model import tree_sha
from .overlay import Overlay, load_overlay, overlay_from_text
from .template import Template, load_template, template_from_text


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise InputError("file not found", file=path) from None
    except OSError as exc:
        raise InputError(str(exc), file=path) from None


@dataclass
class InputSet:
    """The file-backed inputs to a render, with their source texts."""

    template_path: str
    base_path: str | None
    overlay_paths: list[str]
    env: str

    def load(self) -> MergeInput:
        template = load_template(self.template_path)
        base = load_template(self.base_path) if self.base_path else None
        overlays = [load_overlay(path) for path in self.overlay_paths]
        return MergeInput(template=template, base=base, overlays=overlays)

    def describe(self) -> dict[str, Any]:
        return {
            "env": self.env,
            "template": self.template_path,
            "base": self.base_path,
            "overlays": list(self.overlay_paths),
        }


def snapshot(inputs: MergeInput, env: str | None = None) -> dict[str, Any]:
    """Embed everything needed to reproduce a render, by content hash."""
    data: dict[str, Any] = {
        "template": {
            "path": inputs.template.file,
            "sha256": _digest(inputs.template.text),
            "text": inputs.template.text,
        },
        "base": None,
        "overlays": [
            {
                "name": overlay.name,
                "path": overlay.file,
                "sha256": _digest(overlay.text),
                "text": overlay.text,
            }
            for overlay in inputs.overlays
        ],
    }
    if inputs.base is not None:
        data["base"] = {
            "path": inputs.base.file,
            "sha256": _digest(inputs.base.text),
            "text": inputs.base.text,
        }
    if env is not None:
        data["env"] = env
    return data


def inputs_from_snapshot(data: dict[str, Any]) -> MergeInput:
    """Rebuild a merge request from an artifact's embedded input snapshot."""
    try:
        template_entry = data["template"]
        template = template_from_text(template_entry["text"], template_entry["path"])
        base = None
        if data.get("base") is not None:
            base_entry = data["base"]
            base = template_from_text(base_entry["text"], base_entry["path"])
        overlays = [
            overlay_from_text(entry["text"], entry["path"], entry.get("name"))
            for entry in data.get("overlays", [])
        ]
    except (KeyError, TypeError) as exc:
        raise InputError(f"artifact input snapshot is malformed: {exc}") from None
    env = data.get("env")
    if env is not None and not isinstance(env, str):
        raise InputError("artifact input snapshot has a non-string env")
    return MergeInput(template=template, base=base, overlays=overlays)


def snapshot_hashes(data: dict[str, Any]) -> dict[str, Any]:
    """Re-hash the embedded texts, to detect a tampered artifact."""
    out: dict[str, Any] = {
        "template": _digest(data["template"]["text"]),
        "base": _digest(data["base"]["text"]) if data.get("base") else None,
        "overlays": [
            {"name": entry.get("name"), "sha256": _digest(entry["text"])}
            for entry in data.get("overlays", [])
        ],
    }
    return out


@dataclass
class RenderOutcome:
    inputs: MergeInput
    result: MergeResult
    env: str | None

    @property
    def tree(self) -> dict[str, Any]:
        return self.result.tree

    @property
    def sha(self) -> str:
        return self.result.sha

    def snapshot(self) -> dict[str, Any]:
        return snapshot(self.inputs, self.env)

    def conflicts(self) -> list[dict[str, Any]]:
        return self.result.conflict_dicts()

    def to_dict(self) -> dict[str, Any]:
        return {
            "env": self.env,
            "strategy": self.result.strategy,
            "policy": self.result.policy,
            "sha256": self.sha,
            "config": self.tree,
            "conflicts": self.conflicts(),
            "notes": self.result.notes,
            "provenance": self.result.provenance_dict(),
            "inputs": self.describe_inputs(),
        }

    def describe_inputs(self) -> dict[str, Any]:
        data = snapshot(self.inputs, self.env)
        public: dict[str, Any] = {
            "template": {"path": data["template"]["path"], "sha256": data["template"]["sha256"]},
            "base": None,
            "overlays": [],
        }
        if data["base"] is not None:
            public["base"] = {"path": data["base"]["path"], "sha256": data["base"]["sha256"]}
        public["overlays"] = [
            {"name": entry["name"], "path": entry["path"], "sha256": entry["sha256"]}
            for entry in data["overlays"]
        ]
        return public


def render(
    inputs: MergeInput,
    *,
    env: str | None = None,
    strategy: str = "merge",
    policy: str = "strict",
) -> RenderOutcome:
    result = merge(inputs, policy=policy, strategy=strategy)
    outcome = RenderOutcome(inputs=inputs, result=result, env=env)
    # Self-check: the reported SHA must be recomputable from the tree.
    assert tree_sha(outcome.tree) == outcome.sha
    return outcome


def render_comparison(inputs: MergeInput, *, policy: str = "strict") -> Comparison:
    return compare(inputs, policy=policy)
