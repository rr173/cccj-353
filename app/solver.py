"""Gate satisfaction solver.

The problem
-----------
For one student, one session and one instant-of-truth we have:

* gates, each with groups; satisfying *any one* group of a gate satisfies
  that gate.  All gates must be satisfied.
* every group requires a set of distinct senses (不同词义).
* observation items (one recording / one live assessment round), each valid
  inside a completion/expiry window, each offering candidates
  ``(sense, form)``.  At most one sense per item may be used inside a single
  group, but the same item may serve different groups or different gates.
* a form is usable only if the session community's norm for that sense (as
  of the session's norm basis) accepts it.

The search is exhaustive and deterministic.  It is exponential only in the
number of senses inside one group, which is a hand-authored teaching
checklist and therefore small.  At each step the next sense is the one with
the fewest remaining usable items, which prunes aggressively.

When a group cannot be satisfied the diagnosis distinguishes:

* ``no_norm``          -- the community published no norm for a sense;
* ``no_candidate``     -- no observation ever offered that sense;
* ``form_not_accepted``-- offered only in forms the community rejects;
* ``expired``          -- offered in accepted forms but outside the window
  at the check instant;
* ``shared_evidence``  -- individually available, but every combination
  would need the same assessment round twice inside the group.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Iterable, Mapping, Sequence


@dataclass(frozen=True)
class CandidateEvidence:
    observation_id: int
    sense_id: int
    sense_code: str
    form_code: str
    accepted_forms: frozenset[str]
    has_norm: bool
    completed_at: str
    expires_at: str
    teacher_code: str
    kind: str
    reference: str
    within_window: bool
    accepted_form: bool
    window_state: str = "valid"  # valid | not_yet_completed | expired | zero_window
    candidate_id: int = 0
    norm_id: int | None = None
    norm_effective_from: str | None = None
    candidate_voided: bool = False

    @property
    def usable(self) -> bool:
        return (
            not self.candidate_voided
            and self.within_window
            and self.accepted_form
        )


@dataclass(frozen=True)
class GroupRequirement:
    group_id: int
    gate_id: int
    gate_label: str
    group_position: int
    senses: tuple[tuple[int, str], ...]  # (sense_id, sense_code), ordered

    @property
    def sense_ids(self) -> tuple[int, ...]:
        return tuple(sid for sid, _ in self.senses)

    @property
    def sense_codes(self) -> tuple[str, ...]:
        return tuple(code for _, code in self.senses)


@dataclass
class Allocation:
    group: GroupRequirement
    picks: tuple[CandidateEvidence, ...]  # one per sense, ordered as group.senses

    def to_payload(self) -> list[dict]:
        return [
            {
                "gate_id": self.group.gate_id,
                "gate_label": self.group.gate_label,
                "gate_group_id": self.group.group_id,
                "group_position": self.group.group_position,
                "sense_id": pick.sense_id,
                "sense_code": pick.sense_code,
                "observation_id": pick.observation_id,
                "candidate_id": pick.candidate_id,
                "form_code": pick.form_code,
                "completed_at": pick.completed_at,
                "expires_at": pick.expires_at,
                "teacher_code": pick.teacher_code,
                "kind": pick.kind,
                "reference": pick.reference,
            }
            for pick in self.picks
        ]


@dataclass
class GroupDiagnosis:
    group: GroupRequirement
    status: str
    missing_senses: list[str] = field(default_factory=list)
    missing_norm_senses: list[str] = field(default_factory=list)
    rejected_forms: dict[str, list[str]] = field(default_factory=dict)
    expired_evidence: dict[str, list[dict]] = field(default_factory=dict)
    shared_pairs: list[dict] = field(default_factory=list)
    conflicting_senses: list[str] = field(default_factory=list)
    shared_observation_ids: list[int] = field(default_factory=list)
    usable_evidence_by_sense: dict[str, list[dict]] = field(default_factory=dict)
    note: str = ""

    @property
    def target_senses(self) -> list[str]:
        if self.status == "no_candidate":
            return list(self.missing_senses)
        if self.status == "form_not_accepted":
            return list(self.rejected_forms)
        if self.status == "expired":
            return list(self.expired_evidence)
        if self.status == "shared_evidence":
            if self.conflicting_senses:
                return list(self.conflicting_senses)
            return list(self.usable_evidence_by_sense)
        return []

    @property
    def blocker_count(self) -> int:
        if self.status == "no_norm":
            return 10_000
        return max(1, len(self.target_senses))

    def to_payload(self) -> dict:
        out = {
            "gate_id": self.group.gate_id,
            "gate_label": self.group.gate_label,
            "gate_group_id": self.group.group_id,
            "group_position": self.group.group_position,
            "required_senses": list(self.group.sense_codes),
            "status": self.status,
            "note": self.note,
        }
        if self.missing_senses:
            out["missing_senses"] = self.missing_senses
        if self.missing_norm_senses:
            out["missing_norm_senses"] = self.missing_norm_senses
        if self.rejected_forms:
            out["produced_only_in_rejected_forms"] = self.rejected_forms
        if self.expired_evidence:
            out["unusable_evidence"] = self.expired_evidence
        if self.shared_pairs:
            out["shared_evidence_conflicts"] = self.shared_pairs
        if self.conflicting_senses:
            out["conflicting_senses"] = self.conflicting_senses
        if self.shared_observation_ids:
            out["shared_observation_ids"] = self.shared_observation_ids
        if self.usable_evidence_by_sense:
            out["usable_evidence_by_sense"] = self.usable_evidence_by_sense
        if self.target_senses:
            out["remediation_target_senses"] = self.target_senses
        return out


@dataclass
class SolveResult:
    groups_by_gate: Mapping[int, Sequence[GroupRequirement]]
    allocation: dict[int, Allocation]
    group_diagnoses: list[GroupDiagnosis]

    @property
    def passed(self) -> bool:
        return all(gid in self.allocation for gid in self.groups_by_gate)

    @property
    def satisfied_group_ids(self) -> list[int]:
        return sorted(a.group.group_id for a in self.allocation.values())

    def evidence_payload(self) -> list[dict]:
        out: list[dict] = []
        for gate_id in sorted(self.allocation):
            out.extend(self.allocation[gate_id].to_payload())
        return out

    def satisfied_gates_payload(self) -> list[dict]:
        out = []
        for gate_id in sorted(self.allocation):
            group = self.allocation[gate_id].group
            out.append(
                {
                    "gate_id": gate_id,
                    "gate_label": group.gate_label,
                    "gate_group_id": group.group_id,
                    "group_position": group.group_position,
                    "senses": list(group.sense_codes),
                }
            )
        return out

    def failed_gate_diagnoses(self) -> dict[int, list[GroupDiagnosis]]:
        failures: dict[int, list[GroupDiagnosis]] = {}
        for diag in self.group_diagnoses:
            if diag.group.gate_id not in self.allocation:
                failures.setdefault(diag.group.gate_id, []).append(diag)
        return failures

    def attempts_payload(self) -> list[dict]:
        return [d.to_payload() for d in self.group_diagnoses]

    def failed_gates_payload(self) -> list[dict]:
        out = []
        for gate_id in sorted(self.failed_gate_diagnoses()):
            diags = self.failed_gate_diagnoses()[gate_id]
            out.append(
                {
                    "gate_id": gate_id,
                    "gate_label": diags[0].group.gate_label,
                    "groups": [d.to_payload() for d in diags],
                }
            )
        return out


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------


def _per_sense(
    sense_ids: Sequence[int],
    candidates: Sequence[CandidateEvidence],
) -> dict[int, list[CandidateEvidence]]:
    wanted = set(sense_ids)
    per: dict[int, list[CandidateEvidence]] = {sid: [] for sid in sense_ids}
    for cand in candidates:
        if cand.usable and cand.sense_id in wanted:
            per[cand.sense_id].append(cand)
    for sid in sense_ids:
        per[sid].sort(
            key=lambda c: (c.completed_at, c.observation_id, c.candidate_id)
        )
    return per


def _find_assignment(
    sense_ids: Sequence[int],
    per: Mapping[int, Sequence[CandidateEvidence]],
) -> dict[int, CandidateEvidence] | None:
    """Backtracking over item availability.  Returns first solution or None."""
    if not sense_ids:
        return {}
    order = sorted(sense_ids, key=lambda s: (len(per[s]), s))
    used: set[int] = set()
    chosen: dict[int, CandidateEvidence] = {}

    def dfs(pos: int) -> bool:
        if pos == len(order):
            return True
        sid = order[pos]
        for cand in per[sid]:
            if cand.observation_id in used:
                continue
            used.add(cand.observation_id)
            chosen[sid] = cand
            if dfs(pos + 1):
                return True
            del chosen[sid]
            used.discard(cand.observation_id)
        return False

    return chosen if dfs(0) else None


def _group_satisfiable(
    group: GroupRequirement,
    candidates: Sequence[CandidateEvidence],
) -> tuple[CandidateEvidence, ...] | None:
    per = _per_sense(group.sense_ids, candidates)
    if any(not per[sid] for sid in group.sense_ids):
        return None
    picks = _find_assignment(group.sense_ids, per)
    if picks is None:
        return None
    return tuple(picks[sid] for sid in group.sense_ids)


def _minimal_conflict_senses(
    group: GroupRequirement,
    per: Mapping[int, Sequence[CandidateEvidence]],
) -> list[int]:
    """Smallest sense subset with no item-distinct assignment (deletion pass)."""
    current = list(group.sense_ids)
    if _find_assignment(current, per) is not None:
        return []
    i = 0
    while i < len(current):
        trial = current[:i] + current[i + 1 :]
        if not trial:
            i += 1
            continue
        if _find_assignment(trial, per) is None:
            current = trial
        else:
            i += 1
    return current


def _pairwise_sharing(
    group: GroupRequirement,
    per: Mapping[int, Sequence[CandidateEvidence]],
    subset: Sequence[int],
) -> list[dict]:
    code_of = dict(group.senses)
    out: list[dict] = []
    for a, b in combinations(sorted(subset), 2):
        distinct_pair_exists = any(
            ca.usable and cb.usable and ca.observation_id != cb.observation_id
            for ca in per[a]
            for cb in per[b]
        )
        if distinct_pair_exists:
            continue
        items_a = {c.observation_id for c in per[a] if c.usable}
        items_b = {c.observation_id for c in per[b] if c.usable}
        shared = items_a & items_b
        if shared:
            out.append(
                {
                    "sense_a": code_of[a],
                    "sense_b": code_of[b],
                    "observation_ids": sorted(shared),
                    "reason": "这两个词义的可接受证据只来自同一观察回合，组内不能重复使用",
                }
            )
    return out


def _pool_diagnosis(
    group: GroupRequirement,
    all_candidates: Sequence[CandidateEvidence],
    senses_without_norm: set[int],
) -> GroupDiagnosis:
    required = list(group.sense_ids)
    code_of = dict(group.senses)

    missing_norm = [code_of[sid] for sid in required if sid in senses_without_norm]
    if missing_norm:
        return GroupDiagnosis(
            group=group,
            status="no_norm",
            missing_norm_senses=missing_norm,
            note="社区尚未公布这些词义的动作规范；属配置问题，需先发布规范。",
        )

    by_sense: dict[int, list[CandidateEvidence]] = {sid: [] for sid in required}
    for cand in all_candidates:
        if cand.candidate_voided:
            continue
        if cand.sense_id in by_sense:
            by_sense[cand.sense_id].append(cand)

    missing: list[str] = []
    rejected: dict[str, list[str]] = {}
    expired: dict[str, list[dict]] = {}
    for sid in required:
        pool = by_sense[sid]
        if not pool:
            missing.append(code_of[sid])
            continue
        forms = sorted({c.form_code for c in pool})
        if not any(c.accepted_form for c in pool):
            rejected[code_of[sid]] = forms
            continue
        if not any(c.usable for c in pool):
            expired[code_of[sid]] = [
                {
                    "observation_id": c.observation_id,
                    "form_code": c.form_code,
                    "completed_at": c.completed_at,
                    "expires_at": c.expires_at,
                    "reason": c.window_state,
                }
                for c in pool
                if c.accepted_form
            ]

    if missing:
        return GroupDiagnosis(
            group=group,
            status="no_candidate",
            missing_senses=missing,
            rejected_forms=rejected,
            expired_evidence=expired,
            note="这些词义没有任何观察证据；需补测。",
        )
    if rejected:
        return GroupDiagnosis(
            group=group,
            status="form_not_accepted",
            rejected_forms=rejected,
            expired_evidence=expired,
            note="存在观察证据，但动作版本不被本场社区规范接受；需补测可接受版本。",
        )
    if expired:
        return GroupDiagnosis(
            group=group,
            status="expired",
            expired_evidence=expired,
            note="证据在判定时刻不在有效期内；需补测或改用未过期证据。",
        )

    # Individually usable, but no item-distinct combination: sharing conflict.
    usable_per = _per_sense(required, all_candidates)
    conflict_sids = _minimal_conflict_senses(group, usable_per)
    code_subset = [code_of[sid] for sid in conflict_sids]

    usable_map: dict[str, list[dict]] = {}
    item_senses: dict[int, set[int]] = {}
    for sid in conflict_sids or required:
        entries = []
        for c in usable_per[sid]:
            entries.append(
                {
                    "observation_id": c.observation_id,
                    "form_code": c.form_code,
                    "completed_at": c.completed_at,
                    "expires_at": c.expires_at,
                }
            )
            item_senses.setdefault(c.observation_id, set()).add(sid)
        entries.sort(key=lambda e: (e["completed_at"], e["observation_id"]))
        usable_map[code_of[sid]] = entries

    shared_items = sorted(
        obs_id for obs_id, sids in item_senses.items() if len(sids) > 1
    )
    return GroupDiagnosis(
        group=group,
        status="shared_evidence",
        shared_pairs=_pairwise_sharing(group, usable_per, conflict_sids or required),
        conflicting_senses=code_subset,
        shared_observation_ids=shared_items,
        usable_evidence_by_sense=usable_map,
        note=(
            "各词义单独都有可用证据，但同一观察回合在组内最多只能贡献一个词义，"
            "不存在互不共用的分配；需为其中之一补测不同回合。"
        ),
    )


def solve_gates(
    groups_by_gate: Mapping[int, Sequence[GroupRequirement]],
    candidates: Iterable[CandidateEvidence],
    all_candidates: Iterable[CandidateEvidence] | None = None,
    senses_without_norm: Iterable[int] = (),
) -> SolveResult:
    """Solve every gate.  Gates are independent of one another."""
    cand_list = list(candidates)
    diag_source = list(all_candidates if all_candidates is not None else cand_list)
    norm_missing = set(senses_without_norm)
    allocation: dict[int, Allocation] = {}
    diagnoses: list[GroupDiagnosis] = []

    for gate_id in sorted(groups_by_gate):
        groups = sorted(groups_by_gate[gate_id], key=lambda g: g.group_position)
        found: Allocation | None = None
        gate_diags: list[GroupDiagnosis] = []
        for group in groups:
            picks = _group_satisfiable(group, cand_list)
            if picks is not None:
                if found is None:
                    found = Allocation(group=group, picks=picks)
            else:
                gate_diags.append(_pool_diagnosis(group, diag_source, norm_missing))
        if found is not None:
            allocation[gate_id] = found
        diagnoses.extend(gate_diags)

    return SolveResult(
        groups_by_gate=groups_by_gate,
        allocation=allocation,
        group_diagnoses=sorted(
            diagnoses,
            key=lambda d: (d.group.gate_id, d.group.group_position),
        ),
    )
