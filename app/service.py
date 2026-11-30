from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from typing import Any, Iterable, Sequence

from .database import dumps, rows_to_dicts
from .errors import (
    Conflict,
    GateFailed,
    HoursInsufficient,
    NotFound,
    SeatsInsufficient,
    ServiceError,
)
from .hours import HourDemand, VoucherPool
from .hours import feasible as hours_feasible
from .hours import plan_deduction
from . import staffing as staffing_service
from .solver import (
    CandidateEvidence,
    GroupRequirement,
    SolveResult,
    solve_gates,
)
from .timeutil import now_utc, to_db


# --------------------------------------------------------------------------
# Lookup helpers
# --------------------------------------------------------------------------


def _one(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise NotFound("资源不存在")
    return row


def get_community(conn, code: str) -> sqlite3.Row:
    return _one(conn, "SELECT * FROM communities WHERE code = ?", (code,))


def get_sense(conn, code: str) -> sqlite3.Row:
    return _one(conn, "SELECT * FROM senses WHERE code = ?", (code,))


def get_teacher(conn, code: str) -> sqlite3.Row:
    return _one(conn, "SELECT * FROM teachers WHERE code = ?", (code,))


def get_session(conn, session_id: int) -> sqlite3.Row:
    return _one(
        conn,
        """
        SELECT s.*, w.code AS workshop_code, w.title, w.community_id,
               c.code AS community_code, c.name AS community_name
        FROM sessions s
        JOIN workshops w ON w.id = s.workshop_id
        JOIN communities c ON c.id = w.community_id
        WHERE s.id = ?
        """,
        (session_id,),
    )


def session_summary(session: sqlite3.Row) -> dict:
    return {
        "session_id": session["id"],
        "workshop": session["workshop_code"],
        "title": session["title"],
        "community": session["community_code"],
        "starts_at": session["starts_at"],
    }


# --------------------------------------------------------------------------
# Setup
# --------------------------------------------------------------------------


def create_community(conn, code: str, name: str) -> dict:
    try:
        cur = conn.execute(
            "INSERT INTO communities (code, name) VALUES (?, ?)", (code, name)
        )
    except sqlite3.IntegrityError:
        raise Conflict(f"社区 {code} 已存在")
    return dict(_one(conn, "SELECT * FROM communities WHERE id = ?", (cur.lastrowid,)))


def create_sense(conn, code: str, gloss: str) -> dict:
    try:
        cur = conn.execute(
            "INSERT INTO senses (code, gloss) VALUES (?, ?)", (code, gloss)
        )
    except sqlite3.IntegrityError:
        raise Conflict(f"词义 {code} 已存在")
    return dict(_one(conn, "SELECT * FROM senses WHERE id = ?", (cur.lastrowid,)))


def create_teacher(conn, code: str, name: str) -> dict:
    try:
        cur = conn.execute(
            "INSERT INTO teachers (code, name) VALUES (?, ?)", (code, name)
        )
    except sqlite3.IntegrityError:
        raise Conflict(f"老师 {code} 已存在")
    return dict(_one(conn, "SELECT * FROM teachers WHERE id = ?", (cur.lastrowid,)))


def publish_norm(
    conn,
    *,
    community_code: str,
    sense_code: str,
    accepted_forms: Sequence[str],
    effective_from: str,
    published_at: str | None,
    created_by: str,
) -> dict:
    community = get_community(conn, community_code)
    sense = get_sense(conn, sense_code)
    forms = [f.strip() for f in accepted_forms if f and f.strip()]
    if not forms:
        raise ServiceError("accepted_forms 不能为空")
    if len(set(forms)) != len(forms):
        raise ServiceError("accepted_forms 不允许重复")
    eff = to_db(effective_from)
    pub = to_db(published_at) if published_at else to_db(now_utc())
    created = to_db(now_utc())
    try:
        cur = conn.execute(
            """
            INSERT INTO community_sense_norms
                (community_id, sense_id, effective_from, published_at,
                 accepted_forms, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                community["id"],
                sense["id"],
                eff,
                pub,
                dumps(forms),
                created_by,
                created,
            ),
        )
    except sqlite3.IntegrityError:
        raise Conflict(
            f"{community_code}/{sense_code} 在 {eff} 已有规范版本，请换一个生效时刻"
        )
    row = _one(conn, "SELECT * FROM community_sense_norms WHERE id = ?", (cur.lastrowid,))
    out = dict(row)
    out["accepted_forms"] = json.loads(out["accepted_forms"])
    return out


def create_workshop(conn, code: str, title: str, community_code: str) -> dict:
    community = get_community(conn, community_code)
    try:
        cur = conn.execute(
            "INSERT INTO workshops (code, title, community_id) VALUES (?, ?, ?)",
            (code, title, community["id"]),
        )
    except sqlite3.IntegrityError:
        raise Conflict(f"工作坊 {code} 已存在")
    return dict(_one(conn, "SELECT * FROM workshops WHERE id = ?", (cur.lastrowid,)))


def create_session(conn, workshop_code: str, starts_at: str) -> dict:
    workshop = _one(
        conn, "SELECT * FROM workshops WHERE code = ?", (workshop_code,)
    )
    try:
        cur = conn.execute(
            "INSERT INTO sessions (workshop_id, starts_at) VALUES (?, ?)",
            (workshop["id"], to_db(starts_at)),
        )
    except sqlite3.IntegrityError:
        raise Conflict("同一工作坊在该时刻已有场次")
    return dict(get_session(conn, cur.lastrowid))


def _sense_ids(conn, codes: Iterable[str]) -> list[int]:
    out = []
    for code in codes:
        out.append(get_sense(conn, code)["id"])
    return out


def add_gate(
    conn,
    session_id: int,
    label: str,
    groups: Sequence[Sequence[str]],
) -> dict:
    session = get_session(conn, session_id)
    if not groups:
        raise ServiceError("门槛至少需要一个候选组")
    prepared: list[list[int]] = []
    for group in groups:
        if not group:
            raise ServiceError("每个候选组至少需要一个词义")
        ids = _sense_ids(conn, group)
        if len(set(ids)) != len(ids):
            raise ServiceError("同一候选组内的词义必须互不相同")
        prepared.append(ids)
    pos = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM session_gates WHERE session_id = ?",
        (session["id"],),
    ).fetchone()[0]
    gate_id = conn.execute(
        "INSERT INTO session_gates (session_id, position, label) VALUES (?, ?, ?)",
        (session["id"], pos, label),
    ).lastrowid
    for gpos, ids in enumerate(prepared):
        group_id = conn.execute(
            "INSERT INTO gate_groups (gate_id, position) VALUES (?, ?)",
            (gate_id, gpos),
        ).lastrowid
        for sid in ids:
            conn.execute(
                "INSERT INTO gate_group_senses (group_id, sense_id) VALUES (?, ?)",
                (group_id, sid),
            )
    return get_gate(conn, gate_id)


def get_gate(conn, gate_id: int) -> dict:
    gate = dict(_one(conn, "SELECT * FROM session_gates WHERE id = ?", (gate_id,)))
    groups = rows_to_dicts(
        conn.execute(
            "SELECT * FROM gate_groups WHERE gate_id = ? ORDER BY position, id",
            (gate_id,),
        )
    )
    for group in groups:
        group["senses"] = [
            r["code"]
            for r in conn.execute(
                """
                SELECT s.code FROM gate_group_senses ggs
                JOIN senses s ON s.id = ggs.sense_id
                WHERE ggs.group_id = ? ORDER BY ggs.id
                """,
                (group["id"],),
            )
        ]
    gate["groups"] = groups
    return gate


def list_gates(conn, session_id: int) -> list[dict]:
    ids = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM session_gates WHERE session_id = ? ORDER BY position, id",
            (session_id,),
        )
    ]
    return [get_gate(conn, gid) for gid in ids]


def get_session_plan(conn, session_id: int) -> dict:
    session = get_session(conn, session_id)
    plan = {**session_summary(session), "gates": list_gates(conn, session_id)}
    # 教师排班状态（未启用排班时为 null，旧场次照旧走原流程）。
    plan["staffing"] = staffing_service.get_session_plan_staffing(conn, session_id)
    return plan


# --------------------------------------------------------------------------
# Observations
# --------------------------------------------------------------------------


def create_observation(conn, payload: dict) -> dict:
    student_id = (payload.get("student_id") or "").strip()
    if not student_id:
        raise ServiceError("student_id 不能为空")
    teacher = get_teacher(conn, payload["teacher"])
    kind = payload.get("kind")
    if kind not in ("recording", "live"):
        raise ServiceError("kind 必须是 recording 或 live")
    completed_at = to_db(payload["completed_at"])
    expires_at = to_db(payload["expires_at"])
    if expires_at < completed_at:
        raise ServiceError("expires_at 不能早于 completed_at")
    occurred_at = to_db(payload["occurred_at"]) if payload.get("occurred_at") else None
    community_id = None
    if payload.get("community"):
        community_id = get_community(conn, payload["community"])["id"]
    candidates = payload.get("candidates") or []
    if not candidates:
        raise ServiceError("观察登记至少需要一个候选词义")

    now = to_db(now_utc())
    obs_id = conn.execute(
        """
        INSERT INTO observations
            (student_id, teacher_id, community_id, occurred_at, completed_at,
             expires_at, kind, reference, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            student_id,
            teacher["id"],
            community_id,
            occurred_at,
            completed_at,
            expires_at,
            kind,
            payload.get("reference", ""),
            payload.get("note", ""),
            now,
        ),
    ).lastrowid

    seen: set[tuple[int, str]] = set()
    for cand in candidates:
        sense = get_sense(conn, cand["sense"])
        form = (cand.get("form") or "").strip()
        if not form:
            raise ServiceError("候选词义必须给出动作版本")
        key = (sense["id"], form)
        if key in seen:
            raise ServiceError("同一观察回合重复登记了相同的词义/版本")
        seen.add(key)
        conn.execute(
            """
            INSERT INTO observation_candidates
                (observation_id, sense_id, form_code, added_by_teacher_id, added_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (obs_id, sense["id"], form, teacher["id"], now),
        )
    _event(
        conn,
        obs_id,
        "created",
        teacher["id"],
        now,
        detail={"candidates": candidates},
    )
    return get_observation(conn, obs_id)


def add_candidate(conn, observation_id: int, payload: dict) -> dict:
    obs = _one(conn, "SELECT * FROM observations WHERE id = ?", (observation_id,))
    if obs["invalidated_at"]:
        raise Conflict("该观察已被勘误作废，不能补登候选词义")
    teacher = get_teacher(conn, payload["teacher"])
    sense = get_sense(conn, payload["sense"])
    form = (payload["form"] or "").strip()
    if not form:
        raise ServiceError("必须给出动作版本")
    now = to_db(now_utc())
    try:
        conn.execute(
            """
            INSERT INTO observation_candidates
                (observation_id, sense_id, form_code, added_by_teacher_id, added_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (observation_id, sense["id"], form, teacher["id"], now),
        )
    except sqlite3.IntegrityError:
        raise Conflict("该观察回合已登记过相同的词义/版本")
    _event(
        conn,
        observation_id,
        "candidate_added",
        teacher["id"],
        now,
        detail={"sense": sense["code"], "form": form},
    )
    return get_observation(conn, observation_id)


def _event(
    conn,
    observation_id: int,
    event: str,
    teacher_id: int,
    at: str,
    *,
    reason: str = "",
    replacement_id: int | None = None,
    detail: dict | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO observation_events
            (observation_id, event, teacher_id, at, reason,
             replacement_observation_id, detail_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            observation_id,
            event,
            teacher_id,
            at,
            reason,
            replacement_id,
            dumps(detail or {}),
        ),
    )


def void_observation(conn, observation_id: int, payload: dict) -> dict:
    obs = _one(conn, "SELECT * FROM observations WHERE id = ?", (observation_id,))
    teacher = get_teacher(conn, payload["teacher"])
    replacement_id = payload.get("replacement_observation_id")
    if replacement_id is not None:
        _one(conn, "SELECT * FROM observations WHERE id = ?", (replacement_id,))
    if obs["invalidated_at"]:
        raise Conflict("该观察已经作废")
    at = to_db(payload["at"]) if payload.get("at") else to_db(now_utc())
    conn.execute(
        """
        UPDATE observations
        SET invalidated_at = ?, invalidated_by_teacher_id = ?,
            invalidation_reason = ?, superseded_by = ?
        WHERE id = ?
        """,
        (
            at,
            teacher["id"],
            payload.get("reason", ""),
            replacement_id,
            observation_id,
        ),
    )
    _event(
        conn,
        observation_id,
        "voided",
        teacher["id"],
        at,
        reason=payload.get("reason", ""),
        replacement_id=replacement_id,
    )
    return get_observation(conn, observation_id)


def void_candidate(conn, observation_id: int, candidate_id: int, payload: dict) -> dict:
    _one(conn, "SELECT * FROM observations WHERE id = ?", (observation_id,))
    cand = _one(
        conn,
        "SELECT * FROM observation_candidates WHERE id = ? AND observation_id = ?",
        (candidate_id, observation_id),
    )
    teacher = get_teacher(conn, payload["teacher"])
    if cand["voided_at"]:
        raise Conflict("该候选词义已作废")
    at = to_db(payload["at"]) if payload.get("at") else to_db(now_utc())
    conn.execute(
        """
        UPDATE observation_candidates
        SET voided_at = ?, voided_by_teacher_id = ?, void_reason = ?
        WHERE id = ?
        """,
        (at, teacher["id"], payload.get("reason", ""), candidate_id),
    )
    _event(
        conn,
        observation_id,
        "candidate_voided",
        teacher["id"],
        at,
        reason=payload.get("reason", ""),
        detail={"candidate_id": candidate_id},
    )
    return get_observation(conn, observation_id)


def get_observation(conn, observation_id: int) -> dict:
    obs = _one(
        conn,
        """
        SELECT o.*, t.code AS teacher_code, t.name AS teacher_name,
               c.code AS community_code
        FROM observations o
        JOIN teachers t ON t.id = o.teacher_id
        LEFT JOIN communities c ON c.id = o.community_id
        WHERE o.id = ?
        """,
        (observation_id,),
    )
    out = dict(obs)
    out["candidates"] = rows_to_dicts(
        conn.execute(
            """
            SELECT oc.id, s.code AS sense, oc.form_code, oc.added_at,
                   oc.voided_at, oc.void_reason, t.code AS added_by
            FROM observation_candidates oc
            JOIN senses s ON s.id = oc.sense_id
            JOIN teachers t ON t.id = oc.added_by_teacher_id
            WHERE oc.observation_id = ?
            ORDER BY oc.id
            """,
            (observation_id,),
        )
    )
    out["events"] = rows_to_dicts(
        conn.execute(
            """
            SELECT e.event, e.at, e.reason, e.replacement_observation_id,
                   e.detail_json, t.code AS teacher
            FROM observation_events e
            JOIN teachers t ON t.id = e.teacher_id
            WHERE e.observation_id = ?
            ORDER BY e.id
            """,
            (observation_id,),
        )
    )
    for event in out["events"]:
        event["detail"] = json.loads(event.pop("detail_json"))
    return out


def list_student_observations(conn, student_id: str) -> list[dict]:
    ids = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM observations WHERE student_id = ? ORDER BY completed_at, id",
            (student_id,),
        )
    ]
    return [get_observation(conn, i) for i in ids]


# --------------------------------------------------------------------------
# Norm resolution and candidate materialisation
# --------------------------------------------------------------------------


def resolve_norms(
    conn,
    community_id: int,
    sense_ids: Iterable[int],
    *,
    effective_cutoff: str,
    norm_basis_at: str,
) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for sid in sense_ids:
        row = conn.execute(
            """
            SELECT n.*, s.code AS sense_code
            FROM community_sense_norms n
            JOIN senses s ON s.id = n.sense_id
            WHERE n.community_id = ? AND n.sense_id = ?
              AND n.effective_from <= ? AND n.published_at <= ?
            ORDER BY n.effective_from DESC, n.id DESC
            LIMIT 1
            """,
            (community_id, sid, effective_cutoff, norm_basis_at),
        ).fetchone()
        if row is not None:
            entry = dict(row)
            entry["accepted_forms"] = json.loads(entry["accepted_forms"])
            out[sid] = entry
    return out


def _candidate_rows(conn, student_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT oc.id AS candidate_id, oc.sense_id, oc.form_code,
               oc.voided_at AS candidate_voided_at,
               o.id AS observation_id, o.completed_at, o.expires_at,
               o.kind, o.reference, t.code AS teacher_code,
               s.code AS sense_code
        FROM observation_candidates oc
        JOIN observations o ON o.id = oc.observation_id
        JOIN senses s ON s.id = oc.sense_id
        JOIN teachers t ON t.id = o.teacher_id
        WHERE o.student_id = ? AND o.invalidated_at IS NULL
        ORDER BY o.completed_at, o.id, oc.id
        """,
        (student_id,),
    ).fetchall()


def _materialise(
    rows: Sequence[sqlite3.Row],
    norms: dict[int, dict],
    check_at: str,
) -> list[CandidateEvidence]:
    out = []
    for row in rows:
        norm = norms.get(row["sense_id"])
        accepted = frozenset(norm["accepted_forms"]) if norm else frozenset()
        form = row["form_code"]
        if row["completed_at"] > check_at:
            window_state = "not_yet_completed"
        elif row["expires_at"] < check_at:
            window_state = "expired"
        else:
            window_state = "valid"
        out.append(
            CandidateEvidence(
                observation_id=row["observation_id"],
                sense_id=row["sense_id"],
                sense_code=row["sense_code"],
                form_code=form,
                accepted_forms=accepted,
                has_norm=norm is not None,
                completed_at=row["completed_at"],
                expires_at=row["expires_at"],
                teacher_code=row["teacher_code"],
                kind=row["kind"],
                reference=row["reference"],
                within_window=row["completed_at"] <= check_at <= row["expires_at"],
                accepted_form=norm is not None and form in accepted,
                window_state=window_state,
                candidate_id=row["candidate_id"],
                norm_id=norm["id"] if norm else None,
                norm_effective_from=norm["effective_from"] if norm else None,
                candidate_voided=row["candidate_voided_at"] is not None,
            )
        )
    return out


def load_group_requirements(conn, session_id: int) -> dict[int, list[GroupRequirement]]:
    gates = conn.execute(
        "SELECT * FROM session_gates WHERE session_id = ? ORDER BY position, id",
        (session_id,),
    ).fetchall()
    out: dict[int, list[GroupRequirement]] = {}
    for gate in gates:
        groups = conn.execute(
            "SELECT * FROM gate_groups WHERE gate_id = ? ORDER BY position, id",
            (gate["id"],),
        ).fetchall()
        reqs = []
        for group in groups:
            senses = conn.execute(
                """
                SELECT s.id, s.code FROM gate_group_senses ggs
                JOIN senses s ON s.id = ggs.sense_id
                WHERE ggs.group_id = ? ORDER BY ggs.id
                """,
                (group["id"],),
            ).fetchall()
            reqs.append(
                GroupRequirement(
                    group_id=group["id"],
                    gate_id=gate["id"],
                    gate_label=gate["label"],
                    group_position=group["position"],
                    senses=tuple((s["id"], s["code"]) for s in senses),
                )
            )
        out[gate["id"]] = reqs
    return out


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


def _cutoffs(session: sqlite3.Row, at: str) -> tuple[str, str]:
    """Return ``(check_at, norm_basis_at)``.

    * evidence is judged at ``max(at, starts_at)``: early queries use the
      scheduled opening instant (提前查询按预定开班时刻判断证据是否过期);
    * the norm basis is always the opening instant: norms that are both
      effective and published by then (``effective_from <= starts_at`` and
      ``published_at <= starts_at``).  Norms becoming effective later never
      retroactively change this session.
    """
    starts_at = session["starts_at"]
    check_at = at if at >= starts_at else starts_at
    return check_at, starts_at


def _basis_payload(
    conn,
    session: sqlite3.Row,
    norms: dict[int, dict],
    sense_ids: Iterable[int],
    *,
    check_at: str,
    norm_basis_at: str,
    at: str,
) -> dict:
    senses = {}
    for sid in sorted(set(sense_ids)):
        sense = _one(conn, "SELECT * FROM senses WHERE id = ?", (sid,))
        norm = norms.get(sid)
        if norm is None:
            senses[sense["code"]] = {"status": "no_norm_published"}
        else:
            senses[sense["code"]] = {
                "status": "published",
                "norm_id": norm["id"],
                "effective_from": norm["effective_from"],
                "published_at": norm["published_at"],
                "accepted_forms": norm["accepted_forms"],
            }
    return {
        "session_starts_at": session["starts_at"],
        "evaluated_at": at,
        "check_at": check_at,
        "norm_basis_at": norm_basis_at,
        "rule": (
            "规范以开班时刻已生效且已公布者为准；证据在 "
            "max(评估时刻, 开班时刻) 未过期者可用。"
        ),
        "senses": senses,
    }


def _remediation_targets(
    conn,
    result: SolveResult,
    norms: dict[int, dict],
) -> list[dict]:
    targets: list[dict] = []
    seen: set[tuple[int, int]] = set()
    for gate_id, diags in sorted(result.failed_gate_diagnoses().items()):
        if not diags:
            continue
        best = min(diags, key=lambda d: (d.blocker_count, d.group.group_position))
        for sense_code in best.target_senses:
            sense_id = next(
                sid for sid, code in best.group.senses if code == sense_code
            )
            key = (gate_id, sense_id)
            if key in seen:
                continue
            seen.add(key)
            norm = norms.get(sense_id)
            entry = {
                "gate_id": gate_id,
                "gate_label": best.group.gate_label,
                "sense_id": sense_id,
                "sense_code": sense_code,
                "reason": best.status,
                "reason_note": best.note,
                "accepted_forms": norm["accepted_forms"] if norm else [],
            }
            if best.status == "form_not_accepted":
                entry["produced_forms"] = best.rejected_forms.get(sense_code, [])
            if best.status == "shared_evidence":
                entry["shared_observation_ids"] = best.shared_observation_ids
                entry["advice"] = "需为其中至少一个词义补测不同的观察回合"
            targets.append(entry)
    return targets


def evaluate(
    conn,
    session_id: int,
    student_id: str,
    at: str,
) -> tuple[SolveResult, dict, dict[int, dict]]:
    """Pure evaluation; writes nothing."""
    session = get_session(conn, session_id)
    check_at, norm_basis_at = _cutoffs(session, at)
    groups = load_group_requirements(conn, session_id)

    all_sense_ids: set[int] = set()
    for reqs in groups.values():
        for req in reqs:
            all_sense_ids.update(req.sense_ids)
    norms = resolve_norms(
        conn,
        session["community_id"],
        all_sense_ids,
        effective_cutoff=session["starts_at"],
        norm_basis_at=norm_basis_at,
    )
    missing_norm = all_sense_ids - set(norms)

    rows = _candidate_rows(conn, student_id)
    all_cands = _materialise(rows, norms, check_at)
    usable = [c for c in all_cands if c.usable]
    result = solve_gates(
        groups,
        usable,
        all_candidates=all_cands,
        senses_without_norm=missing_norm,
    )
    basis = _basis_payload(
        conn,
        session,
        norms,
        all_sense_ids,
        check_at=check_at,
        norm_basis_at=norm_basis_at,
        at=at,
    )
    payload = {
        "outcome": "passed" if result.passed else "failed",
        "session": session_summary(session),
        "student_id": student_id,
        "basis": basis,
        "evidence": result.evidence_payload(),
        "satisfied_gates": result.satisfied_gates_payload(),
        "failed_gates": result.failed_gates_payload(),
        "all_group_attempts": result.attempts_payload(),
        "remediation_targets": _remediation_targets(conn, result, norms),
    }
    return result, payload, norms


def _persist_evaluation(
    conn,
    *,
    subject_type: str,
    subject_id: int | None,
    session: sqlite3.Row,
    student_id: str,
    at: str,
    payload: dict,
    norms: dict[int, dict],
    result: SolveResult,
) -> int:
    norm_ids = {
        _one(conn, "SELECT * FROM senses WHERE id = ?", (sid,))["code"]: n["id"]
        for sid, n in norms.items()
    }
    evaluation_id = conn.execute(
        """
        INSERT INTO gate_evaluations
            (subject_type, subject_id, session_id, student_id, evaluated_at,
             recorded_at, norm_as_of, norm_ids_json, check_at, outcome,
             satisfied_groups_json, detail_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            subject_type,
            subject_id,
            session["id"],
            student_id,
            at,
            to_db(now_utc()),
            payload["basis"]["norm_basis_at"],
            dumps(norm_ids),
            payload["basis"]["check_at"],
            payload["outcome"],
            dumps(result.satisfied_group_ids),
            dumps(payload),
        ),
    ).lastrowid
    for row in payload["evidence"]:
        conn.execute(
            """
            INSERT INTO gate_evaluation_evidence
                (evaluation_id, gate_group_id, observation_id, sense_id, form_code)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                evaluation_id,
                row["gate_group_id"],
                row["observation_id"],
                row["sense_id"],
                row["form_code"],
            ),
        )
    return evaluation_id


def _resolve_goals(conn, student_id: str, session_id: int, at: str) -> None:
    conn.execute(
        """
        UPDATE remediation_goals SET resolved_at = ?
        WHERE student_id = ? AND session_id = ? AND resolved_at IS NULL
        """,
        (at, student_id, session_id),
    )


def _write_goals(
    conn,
    student_id: str,
    session_id: int,
    targets: list[dict],
    at: str,
    evaluation_id: int | None,
) -> None:
    for target in targets:
        existing = conn.execute(
            """
            SELECT id FROM remediation_goals
            WHERE student_id = ? AND session_id = ? AND sense_id = ?
            """,
            (student_id, session_id, target["sense_id"]),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE remediation_goals
                SET updated_at = ?, reason = ?, gate_label = ?, resolved_at = NULL,
                    source_evaluation_id = ?
                WHERE id = ?
                """,
                (
                    at,
                    target["reason"],
                    target.get("gate_label", ""),
                    evaluation_id,
                    existing["id"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO remediation_goals
                    (student_id, session_id, sense_id, created_at, updated_at,
                     reason, gate_label, source_evaluation_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    student_id,
                    session_id,
                    target["sense_id"],
                    at,
                    at,
                    target["reason"],
                    target.get("gate_label", ""),
                    evaluation_id,
                ),
            )


# --------------------------------------------------------------------------
# Admission codes
# --------------------------------------------------------------------------


def _new_code() -> str:
    return "ADM-" + secrets.token_hex(6).upper()


def issue_admission_code(
    conn,
    session_id: int,
    *,
    student_id: str,
    issued_by: str,
    at: str | None,
    replace: bool = False,
) -> dict:
    session = get_session(conn, session_id)
    teacher = get_teacher(conn, issued_by)
    at_db = to_db(at) if at else to_db(now_utc())
    if at_db > session["starts_at"]:
        raise Conflict("入课码只能在开班前签发")

    checkin = conn.execute(
        "SELECT id FROM checkins WHERE session_id = ? AND student_id = ?",
        (session["id"], student_id),
    ).fetchone()
    if checkin is not None:
        raise Conflict(
            "该学生已签到，证据已固定，不能再签发入课码",
            details={"checkin_id": checkin["id"]},
        )

    existing = conn.execute(
        """
        SELECT * FROM admission_codes
        WHERE student_id = ? AND session_id = ? AND status = 'issued'
        """,
        (student_id, session["id"]),
    ).fetchone()
    if existing is not None:
        if not replace:
            raise Conflict(
                "该学生已有未签到的入课码；如需换发请使用 replace=true",
                details={"admission_code": existing["code"]},
            )
        _revoke_code(
            conn,
            existing["id"],
            at_db,
            "换发新码",
            evaluation_id=None,
        )

    result, payload, norms = evaluate(conn, session["id"], student_id, at_db)
    evaluation_id = _persist_evaluation(
        conn,
        subject_type="admission_code",
        subject_id=None,
        session=session,
        student_id=student_id,
        at=at_db,
        payload=payload,
        norms=norms,
        result=result,
    )
    if not result.passed:
        _write_goals(
            conn,
            student_id,
            session["id"],
            payload["remediation_targets"],
            at_db,
            evaluation_id,
        )
        raise GateFailed(
            "证据组合未通过门槛，不能签发入课码",
            details={
                "evaluation_id": evaluation_id,
                "failed_gates": payload["failed_gates"],
                "remediation_targets": payload["remediation_targets"],
                "basis": payload["basis"],
            },
        )

    code = _new_code()
    norm_ids = {
        _one(conn, "SELECT * FROM senses WHERE id = ?", (sid,))["code"]: n["id"]
        for sid, n in norms.items()
    }
    code_id = conn.execute(
        """
        INSERT INTO admission_codes
            (code, student_id, session_id, issued_at, issued_by, norm_as_of,
             norm_ids_json, status, issue_evaluation_id, last_evaluation_id,
             last_checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?, ?)
        """,
        (
            code,
            student_id,
            session["id"],
            at_db,
            teacher["code"],
            payload["basis"]["norm_basis_at"],
            dumps(norm_ids),
            evaluation_id,
            evaluation_id,
            at_db,
        ),
    ).lastrowid
    conn.execute(
        "UPDATE gate_evaluations SET subject_id = ? WHERE id = ?",
        (code_id, evaluation_id),
    )
    _snapshot_code_evidence(conn, code_id, payload["evidence"])
    _resolve_goals(conn, student_id, session["id"], at_db)
    return get_admission_code(conn, code)


def _snapshot_code_evidence(conn, code_id: int, evidence: list[dict]) -> None:
    conn.execute(
        "DELETE FROM admission_code_evidence WHERE admission_code_id = ?", (code_id,)
    )
    for row in evidence:
        conn.execute(
            """
            INSERT INTO admission_code_evidence
                (admission_code_id, gate_group_id, observation_id, sense_id, form_code)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                code_id,
                row["gate_group_id"],
                row["observation_id"],
                row["sense_id"],
                row["form_code"],
            ),
        )


def _revoke_code(
    conn, code_id: int, at: str, reason: str, evaluation_id: int | None
) -> None:
    conn.execute(
        """
        UPDATE admission_codes
        SET status = 'revoked', revoked_at = ?, revoke_reason = ?,
            last_evaluation_id = COALESCE(?, last_evaluation_id),
            last_checked_at = ?
        WHERE id = ? AND status = 'issued'
        """,
        (at, reason, evaluation_id, at, code_id),
    )


def get_admission_code(conn, code: str) -> dict:
    row = conn.execute(
        """
        SELECT ac.*, s.starts_at, w.code AS workshop_code, w.title,
               c.code AS community_code
        FROM admission_codes ac
        JOIN sessions s ON s.id = ac.session_id
        JOIN workshops w ON w.id = s.workshop_id
        JOIN communities c ON c.id = w.community_id
        WHERE ac.code = ?
        """,
        (code,),
    ).fetchone()
    if row is None:
        raise NotFound("入课码不存在")
    out = dict(row)
    out["norm_ids"] = json.loads(out.pop("norm_ids_json"))
    out["evidence"] = _evidence_rows(
        conn,
        "admission_code_evidence",
        "admission_code_id",
        row["id"],
    )
    checkin = conn.execute(
        "SELECT id FROM checkins WHERE admission_code_id = ?", (row["id"],)
    ).fetchone()
    out["checkin_id"] = checkin["id"] if checkin else None
    return out


def _evidence_rows(conn, table: str, key: str, value: int) -> list[dict]:
    rows = conn.execute(
        f"""
        SELECT e.gate_group_id, e.observation_id, e.sense_id, e.form_code,
               s.code AS sense_code, gg.gate_id, sg.label AS gate_label,
               o.completed_at, o.expires_at, o.invalidated_at,
               t.code AS teacher_code
        FROM {table} e
        JOIN senses s ON s.id = e.sense_id
        JOIN gate_groups gg ON gg.id = e.gate_group_id
        JOIN session_gates sg ON sg.id = gg.gate_id
        JOIN observations o ON o.id = e.observation_id
        JOIN teachers t ON t.id = o.teacher_id
        WHERE e.{key} = ?
        ORDER BY e.id
        """,
        (value,),
    ).fetchall()
    return rows_to_dicts(rows)


# --------------------------------------------------------------------------
# Revalidation
# --------------------------------------------------------------------------


def revalidate_code(
    conn,
    code: str,
    *,
    at: str | None = None,
    cause: str = "manual",
) -> dict:
    row = get_admission_code(conn, code)
    at_db = to_db(at) if at else to_db(now_utc())
    if row["status"] == "redeemed":
        return {
            "admission_code": row,
            "outcome": "unchanged",
            "reason": "已签到的证据已固定，后续规范或勘误不影响该记录",
            "checkin_id": row["checkin_id"],
        }
    if at_db < row["issued_at"]:
        # A backdated correction still revalidates at the earliest instant the
        # code could have existed, so the audit trail stays monotonic.
        at_db = row["issued_at"]
    if row["status"] == "revoked":
        # A revoked code is frozen evidence of a decision.  It is never
        # silently re-enabled; a new code must be issued explicitly.
        return {
            "admission_code": row,
            "outcome": "revoked",
            "reason": row["revoke_reason"],
            "remediation_targets": _goals_payload(
                conn, row["student_id"], row["session_id"]
            ),
        }

    session = get_session(conn, row["session_id"])
    result, payload, norms = evaluate(conn, session["id"], row["student_id"], at_db)
    payload["cause"] = cause
    evaluation_id = _persist_evaluation(
        conn,
        subject_type="admission_code",
        subject_id=row["id"],
        session=session,
        student_id=row["student_id"],
        at=at_db,
        payload=payload,
        norms=norms,
        result=result,
    )

    if result.passed:
        _snapshot_code_evidence(conn, row["id"], payload["evidence"])
        conn.execute(
            """
            UPDATE admission_codes
            SET last_evaluation_id = ?, last_checked_at = ?
            WHERE id = ?
            """,
            (evaluation_id, at_db, row["id"]),
        )
        _resolve_goals(conn, row["student_id"], session["id"], at_db)
        return {
            "admission_code": get_admission_code(conn, code),
            "outcome": "kept",
            "reason": "仍有可独立满足全部门槛的证据组合，已按当前依据更新所用证据",
            "evaluation_id": evaluation_id,
            "basis": payload["basis"],
            "evidence": payload["evidence"],
        }

    _write_goals(
        conn,
        row["student_id"],
        session["id"],
        payload["remediation_targets"],
        at_db,
        evaluation_id,
    )
    _revoke_code(
        conn,
        row["id"],
        at_db,
        "重核后无任何可满足门槛的证据组合，停止发放",
        evaluation_id,
    )
    return {
        "admission_code": get_admission_code(conn, code),
        "outcome": "revoked",
        "reason": "重核后确无分配，已停止发放",
        "evaluation_id": evaluation_id,
        "basis": payload["basis"],
        "failed_gates": payload["failed_gates"],
        "remediation_targets": payload["remediation_targets"],
    }


def revalidate_session_codes(
    conn, session_id: int, *, at: str | None = None, cause: str = "manual"
) -> dict:
    session = get_session(conn, session_id)
    at_db = to_db(at) if at else to_db(now_utc())
    codes = [
        r["code"]
        for r in conn.execute(
            """
            SELECT code FROM admission_codes
            WHERE session_id = ? AND status = 'issued' ORDER BY id
            """,
            (session["id"],),
        )
    ]
    results = [revalidate_code(conn, c, at=at_db, cause=cause) for c in codes]
    return {
        "session": session_summary(session),
        "evaluated_at": at_db,
        "results": results,
    }


def _goals_payload(conn, student_id: str, session_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT rg.*, s.code AS sense_code
        FROM remediation_goals rg
        JOIN senses s ON s.id = rg.sense_id
        WHERE rg.student_id = ? AND rg.session_id = ? AND rg.resolved_at IS NULL
        ORDER BY rg.gate_label, s.code
        """,
        (student_id, session_id),
    ).fetchall()
    return rows_to_dicts(rows)


def get_remediation(conn, student_id: str, session_id: int | None) -> dict:
    params: list[Any] = [student_id]
    sql = """
        SELECT rg.*, s.code AS sense_code, w.code AS workshop_code,
               sess.starts_at
        FROM remediation_goals rg
        JOIN senses s ON s.id = rg.sense_id
        JOIN sessions sess ON sess.id = rg.session_id
        JOIN workshops w ON w.id = sess.workshop_id
        WHERE rg.student_id = ?
    """
    if session_id is not None:
        sql += " AND rg.session_id = ?"
        params.append(session_id)
    sql += " ORDER BY sess.starts_at, s.code"
    return {
        "student_id": student_id,
        "targets": rows_to_dicts(conn.execute(sql, params)),
    }


# --------------------------------------------------------------------------
# Check-in and correction impact
# --------------------------------------------------------------------------


def check_in(
    conn,
    session_id: int,
    *,
    student_id: str,
    code: str | None,
    at: str | None = None,
) -> dict:
    session = get_session(conn, session_id)
    at_db = to_db(at) if at else to_db(now_utc())
    if not code:
        raise Conflict("签到必须出示入课码；查询计划不会生成入课码")

    row = conn.execute(
        "SELECT * FROM admission_codes WHERE code = ?", (code,)
    ).fetchone()
    if row is None:
        raise NotFound("入课码不存在")
    if row["student_id"] != student_id:
        raise Conflict("入课码与签到学生不匹配")
    if row["session_id"] != session["id"]:
        raise Conflict("入课码不属于本场次")
    if at_db < row["issued_at"]:
        raise Conflict("签到时刻不能早于入课码签发时刻")

    existing = conn.execute(
        "SELECT * FROM checkins WHERE session_id = ? AND student_id = ?",
        (session["id"], student_id),
    ).fetchone()
    if existing is not None:
        # 签到重试：返回原记录，绝不重复扣课时。
        return get_checkin(conn, existing["id"])

    # 启用教师排班的场次只有在确认开班后才接受新的签到；此检查先于任何
    # 评估、扣券与停发，拒绝时不会消耗入课码或课时。
    if staffing_service.is_enabled(conn, session["id"]):
        staffing_service.assert_open_for_checkin(conn, session)

    config = _booking_config_row(conn, session["id"])
    booking = None
    if config is not None:
        # 启用预约的场次：只在开课到签到截止之间开放签到，且必须本人持有
        # 有效预约。未启用预约的场次继续走原流程。
        if at_db < session["starts_at"]:
            raise Conflict(
                "启用预约的场次从开课到签到截止前才可签到",
                details={
                    "starts_at": session["starts_at"],
                    "checkin_deadline": config["checkin_deadline"],
                },
            )
        if at_db > config["checkin_deadline"]:
            raise Conflict(
                "已过签到截止时刻，未签到的预约已结束并释放课时",
                details={"checkin_deadline": config["checkin_deadline"]},
            )
        _sweep_expired_bookings(conn, at_db)
        booking = conn.execute(
            """
            SELECT * FROM bookings
            WHERE student_id = ? AND session_id = ? AND status = 'booked'
            """,
            (student_id, session["id"]),
        ).fetchone()
        if booking is None:
            raise Conflict("本人没有本场的有效预约，不能签到")

    if row["status"] == "revoked":
        raise GateFailed(
            "入课码已被停发，不能签到",
            details={
                "revoke_reason": row["revoke_reason"],
                "remediation_targets": _goals_payload(
                    conn, student_id, session["id"]
                ),
            },
        )
    if row["status"] == "redeemed":
        raise Conflict("该入课码已被使用")

    result, payload, norms = evaluate(conn, session["id"], student_id, at_db)
    payload["cause"] = "check_in"
    payload["admission_code"] = code
    evaluation_id = _persist_evaluation(
        conn,
        subject_type="checkin",
        subject_id=None,
        session=session,
        student_id=student_id,
        at=at_db,
        payload=payload,
        norms=norms,
        result=result,
    )

    if not result.passed:
        _write_goals(
            conn,
            student_id,
            session["id"],
            payload["remediation_targets"],
            at_db,
            evaluation_id,
        )
        if config is None:
            # 原流程：签到重核未通过即停发该码。
            _revoke_code(
                conn,
                row["id"],
                at_db,
                "签到重核未通过，停止使用该码",
                evaluation_id,
            )
        # 启用预约的场次：按原流程记录拒绝（评估与补练目标照写），但预约
        # 保留、课时不扣、入课码不销，学生可在截止前凭合格入课码再试。
        raise GateFailed(
            "签到重核未通过，未固定证据且不能入场",
            details={
                "evaluation_id": evaluation_id,
                "basis": payload["basis"],
                "failed_gates": payload["failed_gates"],
                "remediation_targets": payload["remediation_targets"],
                "admission_code_status": "revoked" if config is None else "issued",
                "booking_kept": config is not None,
            },
        )

    digest_source = sorted(
        (
            r["gate_group_id"],
            r["observation_id"],
            r["sense_id"],
            r["form_code"],
        )
        for r in payload["evidence"]
    )
    digest = json.dumps([list(x) for x in digest_source], separators=(",", ":"))
    norm_ids = {
        _one(conn, "SELECT * FROM senses WHERE id = ?", (sid,))["code"]: n["id"]
        for sid, n in norms.items()
    }
    checkin_id = conn.execute(
        """
        INSERT INTO checkins
            (session_id, student_id, admission_code_id, evaluation_id,
             checked_in_at, recorded_at, norm_as_of, norm_ids_json, check_at,
             evidence_digest)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session["id"],
            student_id,
            row["id"],
            evaluation_id,
            at_db,
            to_db(now_utc()),
            payload["basis"]["norm_basis_at"],
            dumps(norm_ids),
            payload["basis"]["check_at"],
            digest,
        ),
    ).lastrowid
    conn.execute(
        "UPDATE gate_evaluations SET subject_id = ? WHERE id = ?",
        (checkin_id, evaluation_id),
    )
    for ev in payload["evidence"]:
        conn.execute(
            """
            INSERT INTO checkin_evidence
                (checkin_id, gate_group_id, observation_id, sense_id, form_code)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                checkin_id,
                ev["gate_group_id"],
                ev["observation_id"],
                ev["sense_id"],
                ev["form_code"],
            ),
        )
    conn.execute(
        """
        UPDATE admission_codes
        SET status = 'redeemed', redeemed_at = ?, last_evaluation_id = ?,
            last_checked_at = ?
        WHERE id = ?
        """,
        (at_db, evaluation_id, at_db, row["id"]),
    )
    if config is not None:
        # 实际签到才扣课时：与签到同一事务记下本场各批次的实扣量，
        # 并保证该学生其他尚有效的预约仍有足额覆盖。
        _deduct_for_booking(conn, session, config, booking, checkin_id, student_id)
    _resolve_goals(conn, student_id, session["id"], at_db)
    return get_checkin(conn, checkin_id)


def get_checkin(conn, checkin_id: int) -> dict:
    row = conn.execute(
        """
        SELECT ci.*, w.code AS workshop_code, w.title,
               c.code AS community_code, ac.code AS admission_code,
               s.starts_at
        FROM checkins ci
        JOIN sessions s ON s.id = ci.session_id
        JOIN workshops w ON w.id = s.workshop_id
        JOIN communities c ON c.id = w.community_id
        LEFT JOIN admission_codes ac ON ac.id = ci.admission_code_id
        WHERE ci.id = ?
        """,
        (checkin_id,),
    ).fetchone()
    if row is None:
        raise NotFound("签到记录不存在")
    out = dict(row)
    out["norm_ids"] = json.loads(out.pop("norm_ids_json"))
    out["evidence"] = _evidence_rows(conn, "checkin_evidence", "checkin_id", checkin_id)
    out["voucher_usage"] = rows_to_dicts(
        conn.execute(
            """
            SELECT u.batch_id, vb.batch_no, u.hours
            FROM checkin_voucher_usage u
            JOIN voucher_batches vb ON vb.id = u.batch_id
            WHERE u.checkin_id = ?
            ORDER BY u.id
            """,
            (checkin_id,),
        )
    )
    out["frozen"] = True
    return out


def get_evaluation(conn, evaluation_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM gate_evaluations WHERE id = ?", (evaluation_id,)
    ).fetchone()
    if row is None:
        raise NotFound("评估记录不存在")
    out = dict(row)
    out["detail"] = json.loads(out.pop("detail_json"))
    out["satisfied_group_ids"] = json.loads(out.pop("satisfied_groups_json"))
    out["norm_ids"] = json.loads(out.pop("norm_ids_json"))
    out["evidence"] = _evidence_rows(
        conn, "gate_evaluation_evidence", "evaluation_id", evaluation_id
    )
    return out


def recheck_after_correction(
    conn,
    observation_id: int,
    *,
    at: str,
    cause: str,
) -> dict:
    """Revalidate open codes for the student affected by a correction.

    Already-committed check-ins are frozen; they are reported, never edited.
    """
    obs = _one(conn, "SELECT * FROM observations WHERE id = ?", (observation_id,))
    student_id = obs["student_id"]
    impacts = []
    code_rows = conn.execute(
        """
        SELECT ac.* FROM admission_codes ac
        WHERE ac.student_id = ? AND ac.status IN ('issued', 'redeemed')
        ORDER BY ac.id
        """,
        (student_id,),
    ).fetchall()
    for row in code_rows:
        if row["status"] == "redeemed":
            used = conn.execute(
                """
                SELECT 1 FROM checkin_evidence ce
                JOIN checkins ci ON ci.id = ce.checkin_id
                WHERE ci.admission_code_id = ? AND ce.observation_id = ?
                """,
                (row["id"], observation_id),
            ).fetchone()
            if used:
                checkin = conn.execute(
                    "SELECT * FROM checkins WHERE admission_code_id = ?", (row["id"],)
                ).fetchone()
                impacts.append(
                    {
                        "kind": "checkin_frozen",
                        "admission_code": row["code"],
                        "checkin_id": checkin["id"],
                        "checked_in_at": checkin["checked_in_at"],
                        "evaluation_id": checkin["evaluation_id"],
                        "explanation": (
                            "签到先生效，所用证据与依据已固定；勘误不追溯改写该记录。"
                            "如需处理请人工复核。"
                        ),
                    }
                )
            continue
        recheck = revalidate_code(conn, row["code"], at=at, cause=cause)
        impacts.append(
            {
                "kind": "admission_code_revalidated",
                "admission_code": row["code"],
                "outcome": recheck["outcome"],
                "reason": recheck["reason"],
                "evaluation_id": recheck.get("evaluation_id"),
            }
        )
    return {"student_id": student_id, "observation_id": observation_id, "impacts": impacts}


def list_norms(conn, community_code: str, sense_code: str | None) -> list[dict]:
    community = get_community(conn, community_code)
    sql = """
        SELECT n.*, s.code AS sense_code
        FROM community_sense_norms n
        JOIN senses s ON s.id = n.sense_id
        WHERE n.community_id = ?
    """
    params: list[Any] = [community["id"]]
    if sense_code:
        sense = get_sense(conn, sense_code)
        sql += " AND n.sense_id = ?"
        params.append(sense["id"])
    sql += " ORDER BY s.code, n.effective_from"
    out = []
    for row in conn.execute(sql, params):
        entry = dict(row)
        entry["accepted_forms"] = json.loads(entry["accepted_forms"])
        out.append(entry)
    return out


def sessions_affected_by_norm(
    conn,
    *,
    community_id: int,
    sense_id: int,
    effective_from: str,
    published_at: str,
) -> dict:
    """Find not-yet-started sessions whose still-open codes this norm can touch.

    A norm matters to a session only if it applies to that session.  Since
    the basis is pinned to the session start, only sessions starting at or
    after ``effective_from`` (and after publication) can be affected.
    Already-checked-in students are never touched.
    """
    cutoff = max(effective_from, published_at)
    sessions = conn.execute(
        """
        SELECT s.id, s.starts_at, w.code AS workshop_code, w.title,
               c.code AS community_code
        FROM sessions s
        JOIN workshops w ON w.id = s.workshop_id
        JOIN communities c ON c.id = w.community_id
        WHERE w.community_id = ? AND s.starts_at >= ?
        ORDER BY s.starts_at, s.id
        """,
        (community_id, cutoff),
    ).fetchall()

    sense_gate_session_ids = {
        r["session_id"]
        for r in conn.execute(
            """
            SELECT DISTINCT sg.session_id
            FROM session_gates sg
            JOIN gate_groups gg ON gg.gate_id = sg.id
            JOIN gate_group_senses ggs ON ggs.group_id = gg.id
            WHERE ggs.sense_id = ?
            """,
            (sense_id,),
        )
    }
    affected = []
    open_codes: list[str] = []
    for session in sessions:
        if session["id"] not in sense_gate_session_ids:
            continue
        codes = [
            r["code"]
            for r in conn.execute(
                """
                SELECT code FROM admission_codes
                WHERE session_id = ? AND status = 'issued' ORDER BY id
                """,
                (session["id"],),
            )
        ]
        open_codes.extend(codes)
        affected.append(
            {
                "session_id": session["id"],
                "workshop": session["workshop_code"],
                "title": session["title"],
                "starts_at": session["starts_at"],
                "open_admission_codes": codes,
            }
        )
    return {"sessions": affected, "open_code_strings": open_codes}


def list_checkins(conn, session_id: int) -> dict:
    session = get_session(conn, session_id)
    ids = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM checkins WHERE session_id = ? ORDER BY checked_in_at, id",
            (session["id"],),
        )
    ]
    return {
        "session": session_summary(session),
        "checkins": [get_checkin(conn, i) for i in ids],
    }


def get_admission_code_audited(conn, code: str) -> dict:
    out = get_admission_code(conn, code)
    evaluations = []
    for row in conn.execute(
        """
        SELECT id, subject_type, evaluated_at, recorded_at, norm_as_of,
               check_at, outcome, satisfied_groups_json
        FROM gate_evaluations
        WHERE (subject_type = 'admission_code' AND subject_id = ?)
           OR (subject_type = 'checkin' AND subject_id IN
                 (SELECT id FROM checkins WHERE admission_code_id = ?))
        ORDER BY id
        """,
        (out["id"], out["id"]),
    ):
        entry = dict(row)
        entry["satisfied_group_ids"] = json.loads(
            entry.pop("satisfied_groups_json")
        )
        evaluations.append(entry)
    out["basis_history"] = evaluations
    return out


# --------------------------------------------------------------------------
# 整单预约与课时券 (booking orders & class-hour vouchers)
# --------------------------------------------------------------------------
#
# 规则汇总：
# * 教务在场次开课前、且没有任何签到记录时启用预约，设定席位数、所需整数
#   课时与签到截止时刻；未启用的场次继续走原流程。
# * 券批次登记整数课时、可用社区（空 = 跨社区通用）与到期时刻；券须在该
#   场开课时仍有效（恰在开课时到期也可用）。
# * 学生一张订单预约一个或多个已启用且尚未开课的场次；同一学生在一场
#   只能有一个有效预约；订单全部可安排才生效，失败整体回滚。
# * 改签提交该订单新的未开课场次清单；已开课场次照旧；空清单退掉全部
#   未开课席位；同样整单生效或整体保留。
# * 创建与改签的成功请求按请求号幂等：同号同内容返回原结果，同号不同
#   内容冲突。
# * 每笔未签到且未过签到截止的预约都须有足额课时保证；同一学生不同订
#   单的预约一起考虑，系统可重新安排各预约用哪批券；实扣课时不可换券
#   或返还。
# * 启用预约的场次从开课到截止前才可签到；签到成功与签到同一事务记下
#   各批次实扣量（尽量先扣最早到期，同时刻按批次编号升序，且不破坏其
#   他预约的保证）；逾期未签到的预约结束并释放课时。


def _booking_config_row(conn, session_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM session_booking_configs WHERE session_id = ?",
        (session_id,),
    ).fetchone()


def enable_booking(
    conn,
    session_id: int,
    *,
    seats: int,
    hours_required: int,
    checkin_deadline: str,
    enabled_by: str = "",
    at: str | None = None,
) -> dict:
    session = get_session(conn, session_id)
    at_db = to_db(at) if at else to_db(now_utc())
    deadline_db = to_db(checkin_deadline)
    if seats < 1 or hours_required < 1:
        raise ServiceError("席位数与所需课时必须是正整数")
    if deadline_db < session["starts_at"]:
        raise ServiceError("签到截止时刻不能早于开课时刻")
    if _booking_config_row(conn, session["id"]) is not None:
        raise Conflict("该场次已启用预约")
    if at_db >= session["starts_at"]:
        raise Conflict("场次已开课，不能启用预约")
    checked = conn.execute(
        "SELECT 1 FROM checkins WHERE session_id = ? LIMIT 1", (session["id"],)
    ).fetchone()
    if checked is not None:
        raise Conflict("该场次已有签到记录，不能启用预约")
    conn.execute(
        """
        INSERT INTO session_booking_configs
            (session_id, seats, hours_required, checkin_deadline,
             enabled_by, enabled_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (session["id"], seats, hours_required, deadline_db, enabled_by, at_db),
    )
    return get_booking_config(conn, session_id, at=at_db)


def get_booking_config(conn, session_id: int, *, at: str | None = None) -> dict:
    session = get_session(conn, session_id)
    config = _booking_config_row(conn, session["id"])
    if config is None:
        raise NotFound("该场次未启用预约")
    at_db = to_db(at) if at else to_db(now_utc())
    counts = {
        r["status"]: r["n"]
        for r in conn.execute(
            """
            SELECT status, COUNT(*) AS n FROM bookings
            WHERE session_id = ? AND status IN ('booked', 'checked_in')
            GROUP BY status
            """,
            (session["id"],),
        )
    }
    # 过截止时刻后，未签到的预约视为已结束，不再占座。
    booked = counts.get("booked", 0) if at_db <= config["checkin_deadline"] else 0
    checked_in = counts.get("checked_in", 0)
    occupied = booked + checked_in
    return {
        **session_summary(session),
        "seats": config["seats"],
        "hours_required": config["hours_required"],
        "checkin_deadline": config["checkin_deadline"],
        "enabled_by": config["enabled_by"],
        "enabled_at": config["enabled_at"],
        "booked": booked,
        "checked_in": checked_in,
        "occupied_seats": occupied,
        "remaining_seats": config["seats"] - occupied,
    }


def create_voucher_batch(
    conn,
    *,
    batch_no: str,
    student_id: str,
    hours: int,
    communities: Sequence[str] | None,
    expires_at: str,
) -> dict:
    student_id = (student_id or "").strip()
    if not student_id:
        raise ServiceError("student_id 不能为空")
    if hours < 1:
        raise ServiceError("课时数必须是正整数")
    codes = list(communities or [])
    if len(set(codes)) != len(codes):
        raise ServiceError("可用社区不允许重复")
    for code in codes:
        get_community(conn, code)
    try:
        cur = conn.execute(
            """
            INSERT INTO voucher_batches
                (batch_no, student_id, hours, communities_json, expires_at,
                 created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                batch_no,
                student_id,
                hours,
                dumps(sorted(codes)),
                to_db(expires_at),
                to_db(now_utc()),
            ),
        )
    except sqlite3.IntegrityError:
        raise Conflict(f"券批次 {batch_no} 已存在")
    return _voucher_payload(conn, cur.lastrowid)


def _voucher_payload(conn, batch_id: int) -> dict:
    row = _one(conn, "SELECT * FROM voucher_batches WHERE id = ?", (batch_id,))
    used = conn.execute(
        "SELECT COALESCE(SUM(hours), 0) AS n FROM checkin_voucher_usage WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()["n"]
    return {
        "batch_id": row["id"],
        "batch_no": row["batch_no"],
        "student_id": row["student_id"],
        "hours": row["hours"],
        "deducted_hours": used,
        "remaining_hours": row["hours"] - used,
        "communities": json.loads(row["communities_json"]),
        "cross_community": json.loads(row["communities_json"]) == [],
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
    }


def list_student_vouchers(conn, student_id: str) -> dict:
    ids = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM voucher_batches WHERE student_id = ? ORDER BY id",
            (student_id,),
        )
    ]
    return {
        "student_id": student_id,
        "batches": [_voucher_payload(conn, i) for i in ids],
    }


# ---------------------------------------------------------- hour guarantee


def _sweep_expired_bookings(conn, at_db: str) -> None:
    """逾期未签到的预约结束并释放其课时（惰性落库；读取处也按生效状态展示）。"""
    conn.execute(
        """
        UPDATE bookings SET status = 'expired'
        WHERE status = 'booked' AND EXISTS (
            SELECT 1 FROM session_booking_configs cfg
            WHERE cfg.session_id = bookings.session_id
              AND cfg.checkin_deadline < ?
        )
        """,
        (at_db,),
    )


def _student_pools(conn, student_id: str) -> list[VoucherPool]:
    rows = conn.execute(
        "SELECT * FROM voucher_batches WHERE student_id = ? ORDER BY id",
        (student_id,),
    ).fetchall()
    if not rows:
        return []
    deducted = {
        r["batch_id"]: r["used"]
        for r in conn.execute(
            """
            SELECT u.batch_id, SUM(u.hours) AS used
            FROM checkin_voucher_usage u
            JOIN voucher_batches vb ON vb.id = u.batch_id
            WHERE vb.student_id = ?
            GROUP BY u.batch_id
            """,
            (student_id,),
        )
    }
    id_by_code = {
        r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM communities")
    }
    pools = []
    for row in rows:
        codes = json.loads(row["communities_json"])
        pools.append(
            VoucherPool(
                batch_id=row["id"],
                batch_no=row["batch_no"],
                community_ids=frozenset(id_by_code[c] for c in codes),
                expires_at=row["expires_at"],
                remaining=row["hours"] - (deducted.get(row["id"]) or 0),
            )
        )
    return pools


def _student_demands(
    conn, student_id: str, exclude_booking_id: int | None = None
) -> list[HourDemand]:
    rows = conn.execute(
        """
        SELECT b.id AS booking_id, cfg.hours_required, s.starts_at,
               w.community_id
        FROM bookings b
        JOIN session_booking_configs cfg ON cfg.session_id = b.session_id
        JOIN sessions s ON s.id = b.session_id
        JOIN workshops w ON w.id = s.workshop_id
        WHERE b.student_id = ? AND b.status = 'booked'
        ORDER BY b.id
        """,
        (student_id,),
    ).fetchall()
    demands = []
    for row in rows:
        if exclude_booking_id is not None and row["booking_id"] == exclude_booking_id:
            continue
        demands.append(
            HourDemand(
                booking_id=row["booking_id"],
                community_id=row["community_id"],
                starts_at=row["starts_at"],
                hours=row["hours_required"],
            )
        )
    return demands


def _assert_hours_feasible(conn, student_id: str) -> None:
    """同一学生的全部未签到预约（跨订单）必须同时有足额课时保证。"""
    pools = _student_pools(conn, student_id)
    demands = _student_demands(conn, student_id)
    if not hours_feasible(pools, demands):
        raise HoursInsufficient(
            "课时券余额不足以保证该学生全部未签到预约的课时",
            details={
                "student_id": student_id,
                "required_hours": sum(d.hours for d in demands),
                "remaining_hours": sum(p.remaining for p in pools),
            },
        )


def _occupied_seats(conn, session_id: int) -> int:
    return conn.execute(
        """
        SELECT COUNT(*) AS n FROM bookings
        WHERE session_id = ? AND status IN ('booked', 'checked_in')
        """,
        (session_id,),
    ).fetchone()["n"]


def _deduct_for_booking(
    conn,
    session: sqlite3.Row,
    config: sqlite3.Row,
    booking: sqlite3.Row,
    checkin_id: int,
    student_id: str,
) -> None:
    pools = _student_pools(conn, student_id)
    demands = _student_demands(conn, student_id, exclude_booking_id=booking["id"])
    target = HourDemand(
        booking_id=booking["id"],
        community_id=session["community_id"],
        starts_at=session["starts_at"],
        hours=config["hours_required"],
    )
    try:
        plan = plan_deduction(pools, demands, target)
    except ValueError:
        raise HoursInsufficient("课时券余额不足，无法完成本场签到扣量")
    for batch_id, hours in plan.items():
        conn.execute(
            """
            INSERT INTO checkin_voucher_usage (checkin_id, booking_id, batch_id, hours)
            VALUES (?, ?, ?, ?)
            """,
            (checkin_id, booking["id"], batch_id, hours),
        )
    conn.execute(
        "UPDATE bookings SET status = 'checked_in', checkin_id = ? WHERE id = ?",
        (checkin_id, booking["id"]),
    )


# ------------------------------------------------------------- idempotency


def _request_hash(action: str, payload: dict) -> str:
    canonical = dumps({"action": action, "payload": payload})
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _find_request(conn, request_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM booking_requests WHERE request_id = ?", (request_id,)
    ).fetchone()


def _replay_request(conn, request_id: str, payload_hash: str) -> dict | None:
    row = _find_request(conn, request_id)
    if row is None:
        return None
    if row["payload_hash"] == payload_hash:
        return json.loads(row["response_json"])
    raise Conflict(
        "同一请求号不能用于不同内容",
        details={"request_id": request_id},
    )


def _save_request(
    conn,
    *,
    request_id: str,
    action: str,
    student_id: str,
    payload_hash: str,
    order_id: int,
    response: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO booking_requests
            (request_id, action, student_id, payload_hash, order_id,
             response_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            request_id,
            action,
            student_id,
            payload_hash,
            order_id,
            dumps(response),
            to_db(now_utc()),
        ),
    )


# ------------------------------------------------------------------ orders


def _bookable_session(conn, session_id: int, at_db: str, verb: str):
    """Validate a session id from a booking list; return (session, config)."""
    session = get_session(conn, session_id)
    config = _booking_config_row(conn, session["id"])
    if config is None:
        raise ServiceError(f"场次 {session_id} 未启用预约，不能{verb}")
    if at_db >= session["starts_at"]:
        raise ServiceError(f"场次 {session_id} 已开课，不能{verb}")
    return session, config


def _assert_no_active_booking(conn, student_id: str, session_id: int) -> None:
    dup = conn.execute(
        """
        SELECT id FROM bookings
        WHERE student_id = ? AND session_id = ?
          AND status IN ('booked', 'checked_in')
        """,
        (student_id, session_id),
    ).fetchone()
    if dup is not None:
        raise Conflict(
            "同一学生在一场只能有一个有效预约",
            details={"session_id": session_id, "booking_id": dup["id"]},
        )


def _assert_seats(conn, prepared) -> None:
    for session, config in prepared:
        occupied = _occupied_seats(conn, session["id"])
        if occupied > config["seats"]:
            raise SeatsInsufficient(
                f"场次 {session['id']} 席位不足",
                details={
                    "session_id": session["id"],
                    "seats": config["seats"],
                    "occupied_seats": occupied,
                },
            )


def create_booking_order(
    conn,
    *,
    request_id: str,
    student_id: str,
    session_ids: Sequence[int],
    at: str | None = None,
) -> dict:
    student_id = (student_id or "").strip()
    if not student_id:
        raise ServiceError("student_id 不能为空")
    payload_hash = _request_hash(
        "create", {"student_id": student_id, "session_ids": sorted(session_ids)}
    )
    replay = _replay_request(conn, request_id, payload_hash)
    if replay is not None:
        return replay

    at_db = to_db(at) if at else to_db(now_utc())
    if not session_ids:
        raise ServiceError("一张订单至少预约一个场次")
    if len(set(session_ids)) != len(session_ids):
        raise ServiceError("场次清单不允许重复")
    _sweep_expired_bookings(conn, at_db)
    prepared = [
        _bookable_session(conn, sid, at_db, "预约") for sid in session_ids
    ]
    for session, _ in prepared:
        _assert_no_active_booking(conn, student_id, session["id"])

    order_id = conn.execute(
        "INSERT INTO booking_orders (student_id, created_at) VALUES (?, ?)",
        (student_id, at_db),
    ).lastrowid
    for session, _ in prepared:
        conn.execute(
            """
            INSERT INTO bookings (order_id, session_id, student_id, status, created_at)
            VALUES (?, ?, ?, 'booked', ?)
            """,
            (order_id, session["id"], student_id, at_db),
        )
    # 整单生效前校验：席位与课时任一不满足即整体回滚，原状态保留。
    _assert_seats(conn, prepared)
    _assert_hours_feasible(conn, student_id)

    payload = get_booking_order(conn, order_id, at=at_db)
    _save_request(
        conn,
        request_id=request_id,
        action="create",
        student_id=student_id,
        payload_hash=payload_hash,
        order_id=order_id,
        response=payload,
    )
    return payload


def reschedule_order(
    conn,
    order_id: int,
    *,
    request_id: str,
    session_ids: Sequence[int],
    at: str | None = None,
) -> dict:
    order = conn.execute(
        "SELECT * FROM booking_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise NotFound("订单不存在")
    student_id = order["student_id"]
    payload_hash = _request_hash(
        "reschedule", {"order_id": order_id, "session_ids": sorted(session_ids)}
    )
    replay = _replay_request(conn, request_id, payload_hash)
    if replay is not None:
        return replay

    at_db = to_db(at) if at else to_db(now_utc())
    if len(set(session_ids)) != len(session_ids):
        raise ServiceError("场次清单不允许重复")
    _sweep_expired_bookings(conn, at_db)
    # 清单内场次必须已启用且尚未开课；已开课的场次照旧，不在清单管辖内。
    prepared = [
        _bookable_session(conn, sid, at_db, "改签") for sid in session_ids
    ]
    current = conn.execute(
        """
        SELECT b.*, s.starts_at FROM bookings b
        JOIN sessions s ON s.id = b.session_id
        WHERE b.order_id = ? AND b.status IN ('booked', 'checked_in')
        """,
        (order_id,),
    ).fetchall()
    current_by_session = {row["session_id"]: row for row in current}
    wanted = set(session_ids)

    to_cancel = [
        row
        for row in current
        if row["starts_at"] > at_db and row["session_id"] not in wanted
    ]
    to_add = [
        (session, config)
        for session, config in prepared
        if session["id"] not in current_by_session
    ]
    for session, _ in to_add:
        _assert_no_active_booking(conn, student_id, session["id"])

    for row in to_cancel:
        conn.execute(
            "UPDATE bookings SET status = 'cancelled', cancelled_at = ? WHERE id = ?",
            (at_db, row["id"]),
        )
    for session, _ in to_add:
        conn.execute(
            """
            INSERT INTO bookings (order_id, session_id, student_id, status, created_at)
            VALUES (?, ?, ?, 'booked', ?)
            """,
            (order_id, session["id"], student_id, at_db),
        )
    # 整单生效前校验：失败则回滚，原订单、席位与课时承诺都保留。
    _assert_seats(conn, to_add)
    _assert_hours_feasible(conn, student_id)

    payload = get_booking_order(conn, order_id, at=at_db)
    _save_request(
        conn,
        request_id=request_id,
        action="reschedule",
        student_id=student_id,
        payload_hash=payload_hash,
        order_id=order_id,
        response=payload,
    )
    return payload


def get_booking_order(conn, order_id: int, *, at: str | None = None) -> dict:
    order = conn.execute(
        "SELECT * FROM booking_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise NotFound("订单不存在")
    at_db = to_db(at) if at else to_db(now_utc())
    rows = conn.execute(
        """
        SELECT b.*, cfg.hours_required, cfg.checkin_deadline,
               s.starts_at, w.code AS workshop_code, w.title,
               c.code AS community_code
        FROM bookings b
        JOIN sessions s ON s.id = b.session_id
        JOIN workshops w ON w.id = s.workshop_id
        JOIN communities c ON c.id = w.community_id
        LEFT JOIN session_booking_configs cfg ON cfg.session_id = b.session_id
        WHERE b.order_id = ?
        ORDER BY s.starts_at, b.id
        """,
        (order_id,),
    ).fetchall()
    items = []
    for row in rows:
        status = row["status"]
        if (
            status == "booked"
            and row["checkin_deadline"] is not None
            and row["checkin_deadline"] < at_db
        ):
            status = "expired"
        deductions = []
        if row["status"] == "checked_in" and row["checkin_id"] is not None:
            deductions = rows_to_dicts(
                conn.execute(
                    """
                    SELECT u.batch_id, vb.batch_no, u.hours
                    FROM checkin_voucher_usage u
                    JOIN voucher_batches vb ON vb.id = u.batch_id
                    WHERE u.checkin_id = ?
                    ORDER BY u.id
                    """,
                    (row["checkin_id"],),
                )
            )
        items.append(
            {
                "booking_id": row["id"],
                "session_id": row["session_id"],
                "workshop": row["workshop_code"],
                "title": row["title"],
                "community": row["community_code"],
                "starts_at": row["starts_at"],
                "checkin_deadline": row["checkin_deadline"],
                "hours_required": row["hours_required"],
                "status": status,
                "checkin_id": row["checkin_id"],
                "cancelled_at": row["cancelled_at"],
                "deductions": deductions,
            }
        )
    return {
        "order_id": order["id"],
        "student_id": order["student_id"],
        "created_at": order["created_at"],
        "items": items,
    }
