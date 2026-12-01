"""Three-way merge and direct overlay re-application.

Both strategies consume the *same* input triple:

    template   -- the new template (may contain ``splits``)
    base       -- the template snapshot the environment was last rendered
                  against (absent for a first render; a v1 template otherwise)
    overlays   -- the environment's overlays, in application order

and share one conflict classifier and one resolution policy, so for the same
inputs they produce identical effective configs and identical conflict sets:

``direct``
    Render the new template (splits already applied), then re-apply every
    overlay entry on top in document order.  Stale entries are detected by
    checking whether each op still lands on a path the new template has.

``merge``
    Build three snapshots -- base render, new-template render, and the
    environment's own view (base + overlay ops) -- and choose per path from
    the template or the environment side, with the same decision table.
    Structural collisions are detected from the three snapshots instead of
    from the ops' landing site.

The two builders are independent; :func:`compare` runs both and diffs them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .errors import ConflictError, InputError
from .model import Entry, Prov
from .overlay import Overlay, OverlayOp
from .paths import MISSING, unflatten
from .template import Split, Template, compute_split_value, expand_splits

POLICIES = ("strict", "env-wins", "template-wins")

KIND_DESCRIPTIONS = {
    "delete_vs_split": "overlay deletes a field the new template splits",
    "split_target_vs_set": "overlay sets a path the split also produces",
    "lock_vs_split": "overlay locks a field the new template splits away",
    "set_vs_split": "overlay sets a field the new template splits away",
    "delete_vs_lock": "one layer deletes what another layer locks",
    "lock_vs_change": "a locked value would be changed or rewritten",
    "stale_overlay": "overlay touches a path the new template no longer has",
}

_SEVERITY = {
    "delete_vs_split": "notice",
    "split_target_vs_set": "notice",
    "lock_vs_split": "error",
    "set_vs_split": "error",
    "delete_vs_lock": "error",
    "lock_vs_change": "error",
    "stale_overlay": "error",
}


@dataclass
class Conflict:
    path: str
    kind: str
    message: str
    sides: list[dict[str, Any]] = field(default_factory=list)
    resolution: dict[str, Any] | None = None

    @property
    def severity(self) -> str:
        return _SEVERITY.get(self.kind, "error")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "path": self.path,
            "kind": self.kind,
            "severity": self.severity,
            "message": self.message,
            "sides": self.sides,
        }
        if self.resolution is not None:
            out["resolution"] = self.resolution
        return out

    def short(self) -> str:
        return f"{self.path}: {self.kind} ({self.severity}) -- {self.message}"

    def to_human(self, indent: str = "  ") -> list[str]:
        lines = [f"{indent}{self.short()}"]
        for side in self.sides:
            loc = side.get("file", "?")
            if side.get("line") is not None:
                loc += f":{side['line']}"
                if side.get("col") is not None:
                    loc += f":{side['col']}"
            value = "" if "value" not in side else f" = {side['value']!r}"
            note = f"  ({side['note']})" if side.get("note") else ""
            lines.append(
                f"{indent}  - {side.get('role', '?')} {side.get('op', '?')} at "
                f"{loc}{value}{note}"
            )
        if self.resolution is not None:
            lines.append(f"{indent}  => {self.resolution.get('note', self.resolution)}")
        return lines


def _side(prov: Prov, value: Any = MISSING, note: str | None = None) -> dict[str, Any]:
    data = prov.to_dict()
    if note is not None:
        data["note"] = note
    if value is not MISSING:
        data["value"] = value
    return data


def _template_side(split: Split) -> Prov:
    return Prov(
        role="template",
        file=split.file,
        line=split.line,
        col=split.col,
        op="split",
        note="replaced by " + ", ".join(t.path for t in split.targets),
    )


def _migration_preview(split: Split, value: Any) -> str:
    """Human-readable mapping of a pinned pre-split value onto the new fields."""
    parts: list[str] = []
    for target in split.targets:
        try:
            computed = compute_split_value(value, target.spec)
        except InputError:
            return ""
        parts.append(f"{target.path}={computed!r}")
    return ", ".join(parts)


@dataclass
class MergeInput:
    template: Template
    base: Template | None
    overlays: list[Overlay]

    def describe(self) -> dict[str, Any]:
        return {
            "template": self.template.file,
            "base": self.base.file if self.base else None,
            "overlays": [overlay.file for overlay in self.overlays],
        }


@dataclass
class MergeResult:
    strategy: str
    policy: str
    leaves: dict[str, Any]
    provenance: dict[str, Prov]
    conflicts: list[Conflict]
    notes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def tree(self) -> dict[str, Any]:
        return unflatten(self.leaves)

    def conflict_dicts(self) -> list[dict[str, Any]]:
        return [conflict.to_dict() for conflict in self.conflicts]

    def has_errors(self) -> bool:
        return any(conflict.severity == "error" for conflict in self.conflicts)

    def provenance_dict(self) -> dict[str, Any]:
        return {path: prov.to_dict() for path, prov in self.provenance.items()}

    @property
    def sha(self) -> str:
        from .model import tree_sha

        return tree_sha(self.tree)


@dataclass
class _View:
    leaves: dict[str, Any] = field(default_factory=dict)
    provs: dict[str, Prov] = field(default_factory=dict)
    removed: dict[str, Entry] = field(default_factory=dict)
    added: dict[str, Entry] = field(default_factory=dict)


def _template_view(template: Template | None) -> _View:
    if template is None:
        return _View()
    outcome = template.expanded()
    return _View(
        leaves=outcome.leaves,
        provs=outcome.provenance,
        removed=outcome.removed,
        added=outcome.added,
    )


# --------------------------------------------------------------------------
# overlay bookkeeping
# --------------------------------------------------------------------------


def _ordered_ops(overlays: Iterable[Overlay]) -> list[OverlayOp]:
    ops: list[OverlayOp] = []
    for overlay in overlays:
        ops.extend(overlay.ops)
    return ops


def _overlay_entries(
    overlays: Iterable[Overlay],
) -> tuple[dict[str, Entry], dict[str, list[OverlayOp]]]:
    entries: dict[str, Entry] = {}
    history: dict[str, list[OverlayOp]] = {}
    for overlay in overlays:
        for op in overlay.ops:
            history.setdefault(op.path, []).append(op)
            if op.op == "delete":
                entries.pop(op.path, None)
            else:
                entries[op.path] = Entry(value=op.value, prov=op.prov)
    return entries, history


def _latest_ops(ops: list[OverlayOp]) -> dict[str, OverlayOp]:
    out: dict[str, OverlayOp] = {}
    for op in ops:
        out[op.op] = op
    return out


def _locks_by_path(overlays: Iterable[Overlay]) -> dict[str, list[OverlayOp]]:
    locks: dict[str, list[OverlayOp]] = {}
    for op in _ordered_ops(overlays):
        if op.op == "lock":
            locks.setdefault(op.path, []).append(op)
    return locks


def _has_differing_lock(locks: Mapping[str, list[OverlayOp]], path: str, value: Any) -> bool:
    return any(lock.value != value for lock in locks.get(path, ()))


# --------------------------------------------------------------------------
# conflict classification (shared by both strategies)
# --------------------------------------------------------------------------


def _classify(
    inputs: MergeInput,
    tview: _View,
    bview: _View,
    env_history: dict[str, list[OverlayOp]],
) -> list[Conflict]:
    template = inputs.template
    split_sources = {split.old_path: split for split in template.splits}
    split_targets = {
        target.path: split
        for split in template.splits
        for target in split.targets
    }
    conflicts: list[Conflict] = []

    for path, ops in env_history.items():
        latest = _latest_ops(ops)
        split = split_sources.get(path)

        if split is not None:
            targets_desc = ", ".join(target.path for target in split.targets)
            if "delete" in latest:
                delete_op = latest["delete"]
                conflicts.append(
                    Conflict(
                        path=path,
                        kind="delete_vs_split",
                        message=(
                            f"{delete_op.prov.role} deletes {path!r} and the new template "
                            f"splits it away into {targets_desc}; both sides remove it"
                        ),
                        sides=[
                            _side(delete_op.prov, note=delete_op.prov.note),
                            _side(_template_side(split), note=f"splits into {targets_desc}"),
                        ],
                    )
                )
            if "set" in latest:
                set_op = latest["set"]
                conflicts.append(
                    Conflict(
                        path=path,
                        kind="set_vs_split",
                        message=(
                            f"{set_op.prov.role} sets {path!r} = {set_op.value!r}, but the "
                            f"new template no longer defines it (split into {targets_desc})"
                            + _preview_suffix(split, set_op.value)
                        ),
                        sides=[
                            _side(set_op.prov, set_op.value),
                            _side(_template_side(split), note=f"splits into {targets_desc}"),
                        ],
                    )
                )
            if "lock" in latest:
                lock_op = latest["lock"]
                conflicts.append(
                    Conflict(
                        path=path,
                        kind="lock_vs_split",
                        message=(
                            f"{lock_op.prov.role} pins {path!r} = {lock_op.value!r}, but the "
                            f"new template removes that field (split into {targets_desc})"
                            + _preview_suffix(split, lock_op.value)
                        ),
                        sides=[
                            _side(lock_op.prov, lock_op.value),
                            _side(_template_side(split), note=f"splits into {targets_desc}"),
                        ],
                    )
                )
            if "delete" in latest and "lock" in latest:
                conflicts.append(
                    _delete_vs_lock(path, latest["delete"], latest["lock"])
                )
            continue

        if path in tview.leaves:
            if "delete" in latest and "lock" in latest:
                conflicts.append(
                    _delete_vs_lock(path, latest["delete"], latest["lock"])
                )
            lock_conflict = _lock_vs_change(
                path, ops, latest, tview, bview
            )
            if lock_conflict is not None:
                conflicts.append(lock_conflict)
            continue

        # The new template does not have this path.
        if path in bview.leaves:
            if "delete" in latest:
                # Both sides remove it: consistent, nothing to report.
                continue
            actor = latest.get("lock") or latest.get("set")
            if actor is not None:
                conflicts.append(
                    Conflict(
                        path=path,
                        kind="stale_overlay",
                        message=(
                            f"{actor.prov.role} {actor.op}s {path!r}, but the new template "
                            f"removed this path since the environment's base template"
                        ),
                        sides=[
                            _side(actor.prov, actor.value),
                            _side(
                                Prov(
                                    role="template",
                                    op="removed",
                                    file=template.file,
                                    note=f"absent in {template.file}",
                                )
                            ),
                            _side(
                                Prov(
                                    role="base-template",
                                    op="set",
                                    file=inputs.base.file if inputs.base else None,
                                ),
                                bview.leaves[path],
                            ),
                        ],
                    )
                )
            continue

        # Absent from both the new template and the base: an environment-only
        # extension.  Overlays may introduce new keys; not a conflict.

    for target_path, split in split_targets.items():
        if target_path not in env_history:
            continue
        set_op = _latest_ops(env_history[target_path]).get("set")
        if set_op is None:
            continue
        conflicts.append(
            Conflict(
                path=target_path,
                kind="split_target_vs_set",
                message=(
                    f"{set_op.prov.role} sets {target_path!r} = {set_op.value!r}, which the "
                    f"split of {split.old_path!r} also produces; the overlay value wins"
                ),
                sides=[
                    _side(set_op.prov, set_op.value),
                    _side(_template_side(split), note="derived from " + split.old_path),
                ],
            )
        )

    return _dedupe(conflicts)


def _preview_suffix(split: Split, value: Any) -> str:
    preview = _migration_preview(split, value)
    return f"; that value maps to {preview}" if preview else ""


def _delete_vs_lock(path: str, delete_op: OverlayOp, lock_op: OverlayOp) -> Conflict:
    return Conflict(
        path=path,
        kind="delete_vs_lock",
        message=(
            f"{delete_op.prov.role} deletes {path!r} while {lock_op.prov.role} locks it "
            f"= {lock_op.value!r}"
        ),
        sides=[
            _side(delete_op.prov, note=delete_op.prov.note),
            _side(lock_op.prov, lock_op.value),
        ],
    )


def _lock_vs_change(
    path: str,
    ops: list[OverlayOp],
    latest: dict[str, OverlayOp],
    tview: _View,
    bview: _View,
) -> Conflict | None:
    lock_op = latest.get("lock")
    if lock_op is None:
        return None
    lock_index = ops.index(lock_op)
    later_sets = [op for op in ops[lock_index + 1 :] if op.op == "set"]
    differing_sets = [op for op in later_sets if op.value != lock_op.value]
    if differing_sets:
        set_op = differing_sets[-1]
        return Conflict(
            path=path,
            kind="lock_vs_change",
            message=(
                f"{lock_op.prov.role} locks {path!r} = {lock_op.value!r}, but a later "
                f"set from {set_op.prov.role} would change it to {set_op.value!r}"
            ),
            sides=[
                _side(lock_op.prov, lock_op.value),
                _side(set_op.prov, set_op.value),
            ],
        )
    if path in bview.leaves and path in tview.leaves:
        base_value = bview.leaves[path]
        new_value = tview.leaves[path]
        if base_value != new_value and lock_op.value != new_value:
            return Conflict(
                path=path,
                kind="lock_vs_change",
                message=(
                    f"{lock_op.prov.role} pins {path!r} = {lock_op.value!r}, but the new "
                    f"template changes it from {base_value!r} to {new_value!r}"
                ),
                sides=[
                    _side(lock_op.prov, lock_op.value),
                    _side(tview.provs[path], new_value),
                    _side(
                        Prov(
                            role="base-template",
                            op="set",
                            file=bview.provs[path].file if path in bview.provs else None,
                        ),
                        base_value,
                    ),
                ],
            )
    return None


def _dedupe(conflicts: list[Conflict]) -> list[Conflict]:
    seen: dict[tuple[str, str], Conflict] = {}
    for conflict in conflicts:
        seen.setdefault((conflict.path, conflict.kind), conflict)
    return [seen[key] for key in sorted(seen, key=lambda key: (key[0], key[1]))]


# --------------------------------------------------------------------------
# policy resolution
# --------------------------------------------------------------------------


def _notice_resolution(conflict: Conflict) -> dict[str, Any]:
    if conflict.kind == "delete_vs_split":
        return {
            "winner": "template",
            "by": "default",
            "note": "both sides remove the old field; split targets are kept",
        }
    if conflict.kind == "split_target_vs_set":
        return {
            "winner": "env",
            "by": "default",
            "note": "overlay value overrides the split-derived value",
        }
    return {"winner": "template", "by": "default", "note": "default resolution"}


def _policy_resolution(
    conflict: Conflict,
    policy: str,
    tview: _View,
) -> dict[str, Any]:
    kind = conflict.kind
    if policy == "env-wins":
        if kind in ("lock_vs_split", "set_vs_split", "stale_overlay"):
            return {
                "winner": "env",
                "by": "policy:env-wins",
                "note": "overlay entry kept; the template change is dropped for this path",
            }
        if kind == "delete_vs_lock":
            return {
                "winner": "order",
                "by": "policy:env-wins",
                "note": "two overlay entries collide; document order decides",
            }
        if kind == "lock_vs_change":
            return {
                "winner": "lock",
                "by": "policy:env-wins",
                "note": "a lock is a pin; the later change is dropped",
            }
    if policy == "template-wins":
        if kind in ("lock_vs_split", "set_vs_split", "stale_overlay"):
            return {
                "winner": "template",
                "by": "policy:template-wins",
                "note": "template shape kept; the stale overlay entry is dropped",
            }
        if kind == "delete_vs_lock":
            return {
                "winner": "order",
                "by": "policy:template-wins",
                "note": "two overlay entries collide; document order decides",
            }
        if kind == "lock_vs_change":
            if conflict.path in tview.leaves:
                return {
                    "winner": "template",
                    "by": "policy:template-wins",
                    "note": "template value kept; the lock is overridden",
                }
            return {
                "winner": "lock",
                "by": "policy:template-wins",
                "note": "template has no value here; the lock stands",
            }
    return {"winner": "template", "by": "policy:" + policy}


def _resolve_conflicts(
    conflicts: list[Conflict], policy: str, tview: _View
) -> list[Conflict]:
    if policy not in POLICIES:
        raise InputError(f"unknown merge policy {policy!r}; expected one of {POLICIES}")
    resolved: list[Conflict] = []
    for conflict in conflicts:
        if conflict.severity == "notice":
            conflict.resolution = _notice_resolution(conflict)
        elif policy != "strict":
            conflict.resolution = _policy_resolution(conflict, policy, tview)
        resolved.append(conflict)
    return resolved


# --------------------------------------------------------------------------
# builders
# --------------------------------------------------------------------------


def _build_direct(
    tview: _View,
    overlays: list[Overlay],
    decisions: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Prov], list[dict[str, Any]]]:
    """Template render, then every overlay entry re-applied in document order."""
    leaves = dict(tview.leaves)
    provs = dict(tview.provs)
    notes: list[dict[str, Any]] = []
    locks = _locks_by_path(overlays)

    for op in _ordered_ops(overlays):
        decision = decisions.get(op.path)
        winner = decision.get("winner") if decision else None
        if winner == "template":
            notes.append(
                {"path": op.path, "did": f"dropped {op.op} (template wins)", "by": op.prov.role}
            )
            continue
        if op.op == "delete":
            if op.path in leaves:
                leaves.pop(op.path, None)
                provs.pop(op.path, None)
                notes.append({"path": op.path, "did": "applied delete", "by": op.prov.role})
            else:
                notes.append(
                    {"path": op.path, "did": "delete had nothing to remove", "by": op.prov.role}
                )
            continue
        if op.op == "set" and _has_differing_lock(locks, op.path, op.value):
            notes.append(
                {"path": op.path, "did": "dropped set (path is locked)", "by": op.prov.role}
            )
            continue
        leaves[op.path] = op.value
        provs[op.path] = op.prov
        notes.append({"path": op.path, "did": f"applied {op.op}", "by": op.prov.role})
    return leaves, provs, notes


def _apply_env_to_base(
    bview: _View,
    overlays: list[Overlay],
) -> tuple[dict[str, Any], dict[str, Prov], list[dict[str, Any]]]:
    """The environment's own view: base render plus its overlay entries."""
    leaves = dict(bview.leaves)
    provs = dict(bview.provs)
    notes: list[dict[str, Any]] = []
    locks = _locks_by_path(overlays)

    for op in _ordered_ops(overlays):
        if op.op == "delete":
            if op.path in leaves:
                leaves.pop(op.path, None)
                provs.pop(op.path, None)
                notes.append({"path": op.path, "did": "applied delete", "by": op.prov.role})
            else:
                notes.append(
                    {"path": op.path, "did": "delete had nothing to remove", "by": op.prov.role}
                )
            continue
        if op.op == "set" and _has_differing_lock(locks, op.path, op.value):
            notes.append(
                {"path": op.path, "did": "dropped set (path is locked)", "by": op.prov.role}
            )
            continue
        leaves[op.path] = op.value
        provs[op.path] = op.prov
        notes.append({"path": op.path, "did": f"applied {op.op}", "by": op.prov.role})
    return leaves, provs, notes


def _build_three_way(
    bview: _View,
    tview: _View,
    overlays: list[Overlay],
    decisions: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Prov], list[dict[str, Any]]]:
    """Per-path choice between the template snapshot and the env snapshot."""
    eleaves, eprovs, notes = _apply_env_to_base(bview, overlays)
    touched = {op.path for op in _ordered_ops(overlays)}

    leaves: dict[str, Any] = {}
    provs: dict[str, Prov] = {}
    for path in sorted(set(tview.leaves) | set(eleaves) | touched):
        decision = decisions.get(path)
        winner = decision.get("winner") if decision else None
        if winner == "template":
            take_env = False
        elif winner is not None:
            take_env = True
        else:
            take_env = path in touched
        source = eleaves if take_env else tview.leaves
        prov_source = eprovs if take_env else tview.provs
        if path in source:
            leaves[path] = source[path]
            provs[path] = prov_source[path]
    return leaves, provs, notes


def _suppress_split_targets(
    leaves: dict[str, Any],
    provs: dict[str, Prov],
    inputs: MergeInput,
    decisions: Mapping[str, Mapping[str, Any]],
    conflicts: list[Conflict],
) -> None:
    """When an overlay keeps a pre-split field, drop the split's derived fields."""
    explicit = {
        op.path
        for op in _ordered_ops(inputs.overlays)
        if op.op in ("set", "lock")
    }
    for conflict in conflicts:
        if conflict.kind not in ("lock_vs_split", "set_vs_split"):
            continue
        decision = decisions.get(conflict.path)
        if not decision or decision.get("winner") != "env":
            continue
        split = inputs.template.split_for(conflict.path)
        if split is None:
            continue
        for target in split.targets:
            if target.path in explicit:
                continue
            leaves.pop(target.path, None)
            provs.pop(target.path, None)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------


def merge(
    inputs: MergeInput,
    *,
    policy: str = "strict",
    strategy: str = "merge",
    strict_fail: bool = True,
) -> MergeResult:
    if policy not in POLICIES:
        raise InputError(f"unknown merge policy {policy!r}; expected one of {POLICIES}")
    if strategy not in ("merge", "direct"):
        raise InputError(f"unknown strategy {strategy!r}; expected 'merge' or 'direct'")

    tview = _template_view(inputs.template)
    bview = _template_view(inputs.base) if inputs.base is not None else _View()
    _, env_history = _overlay_entries(inputs.overlays)
    conflicts = _classify(inputs, tview, bview, env_history)
    resolved = _resolve_conflicts(conflicts, policy, tview)

    errors = [conflict for conflict in resolved if conflict.severity == "error"]
    if policy == "strict" and errors and strict_fail:
        raise ConflictError([conflict.to_dict() for conflict in resolved])

    decisions = {
        conflict.path: conflict.resolution
        for conflict in resolved
        if conflict.resolution is not None
    }
    if strategy == "direct":
        leaves, provs, notes = _build_direct(tview, inputs.overlays, decisions)
    else:
        leaves, provs, notes = _build_three_way(
            bview, tview, inputs.overlays, decisions
        )
    _suppress_split_targets(leaves, provs, inputs, decisions, resolved)
    return MergeResult(
        strategy=strategy,
        policy=policy,
        leaves=leaves,
        provenance=provs,
        conflicts=resolved,
        notes=notes,
    )


# --------------------------------------------------------------------------
# strategy comparison
# --------------------------------------------------------------------------


@dataclass
class Comparison:
    same_tree: bool
    same_conflicts: bool
    tree_diff: list[dict[str, Any]]
    conflict_diff: list[dict[str, Any]]
    direct: MergeResult
    merge: MergeResult

    @property
    def equivalent(self) -> bool:
        return self.same_tree and self.same_conflicts

    def to_dict(self) -> dict[str, Any]:
        return {
            "equivalent": self.equivalent,
            "same_tree": self.same_tree,
            "same_conflicts": self.same_conflicts,
            "tree_diff": self.tree_diff,
            "conflict_diff": self.conflict_diff,
            "direct": {
                "policy": self.direct.policy,
                "sha": self.direct.sha,
                "conflicts": self.direct.conflict_dicts(),
            },
            "merge": {
                "policy": self.merge.policy,
                "sha": self.merge.sha,
                "conflicts": self.merge.conflict_dicts(),
            },
        }


def _conflict_key(conflict: dict[str, Any]) -> tuple[Any, ...]:
    return (
        conflict["path"],
        conflict["kind"],
        tuple(
            sorted(
                json.dumps(side, sort_keys=True, ensure_ascii=False)
                for side in conflict["sides"]
            )
        ),
    )


def compare(inputs: MergeInput, *, policy: str = "strict") -> Comparison:
    """Run both strategies on one input set and diff their outcomes."""
    from .model import diff_trees

    direct = merge(inputs, policy=policy, strategy="direct", strict_fail=False)
    merged = merge(inputs, policy=policy, strategy="merge", strict_fail=False)
    tree_diff = diff_trees(direct.tree, merged.tree)
    direct_keys = {_conflict_key(conflict) for conflict in direct.conflict_dicts()}
    merge_keys = {_conflict_key(conflict) for conflict in merged.conflict_dicts()}
    conflict_diff: list[dict[str, Any]] = []
    for key in sorted(direct_keys - merge_keys):
        conflict_diff.append(
            {"present_in": "direct", "missing_from": "merge", "conflict": list(key)}
        )
    for key in sorted(merge_keys - direct_keys):
        conflict_diff.append(
            {"present_in": "merge", "missing_from": "direct", "conflict": list(key)}
        )
    return Comparison(
        same_tree=not tree_diff,
        same_conflicts=not conflict_diff,
        tree_diff=tree_diff,
        conflict_diff=conflict_diff,
        direct=direct,
        merge=merged,
    )
