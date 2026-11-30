"""教师排班、替班预览/发布与开班确认 (teacher staffing, substitution & opening).

Rules implemented here
----------------------
* 教务可为尚未开课的场次启用教师排班，登记结束时刻和所需任教资质。启用后，
  该场从预定开始到结束前由已发布排班上的教师确认开班。
* 每位教师可登记三类按时段生效的安排：适用社区资质窗口、可授课窗口、请假窗口；
  教务可整体替换这些安排（替换为新版本，旧版本仅标记 superseded，不被改写）。
* 教师须在整场都可授课、持有所需的每个社区资质且没有请假；同一时段只能负责
  一场，前一场结束时可以接下一场。全部按 UTC 比较，区间为半开 ``[start, end)``。
* 替班批次：教务提交一批已启用、尚未开课的场次（按输入顺序即优先顺序）。预览
  只计算、不占用教师。批次以外已发布的排班与已冻结的开班确认继续占用教师；
  批次内部可以一起换人。确认一次发布整批，缺员场次的旧排班一并解除。
* 确认时若目标场次已开课、原排班已变、或按当前资格/请假/排班重算的结果与预览
  不同，整批拒绝并提示重新预览；不影响本批结果的无关变更不使预览作废。
* 开班确认成功即冻结教师、当时排班与覆盖本场的资质/可授课时段；同一教师重试
  取回原记录；后来的请假或资质变更不改写该记录，也不释放该教师本场余下时段。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Iterable, Sequence

from .database import dumps, rows_to_dicts
from .errors import (
    Conflict,
    NotFound,
    PreviewStale,
    SessionCannotOpen,
    ServiceError,
    SessionNotOpened,
    StaffingNotEnabled,
)
from .staffing_solver import StaffSession, TeacherResource, solve_staffing
from .timeutil import now_utc, to_db

# --------------------------------------------------------------------------
# Small shared lookups (kept local to avoid an import cycle with service.py)
# --------------------------------------------------------------------------


def _one(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise NotFound("资源不存在")
    return row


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


def get_teacher(conn, code: str) -> sqlite3.Row:
    return _one(conn, "SELECT * FROM teachers WHERE code = ?", (code,))


def _event(conn, event: str, actor: str, at: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO staffing_events (at, event, actor, detail_json) VALUES (?, ?, ?, ?)",
        (at, event, actor, dumps(detail)),
    )


def _codes(conn, codes: Iterable[str]) -> list[str]:
    out = []
    for code in codes:
        _one(conn, "SELECT id FROM communities WHERE code = ?", (code,))
        if code in out:
            raise ServiceError("社区代码不允许重复")
        out.append(code)
    return sorted(out)


def _overlaps(start: str, end: str, other_start: str, other_end: str) -> bool:
    return other_start < end and start < other_end


# --------------------------------------------------------------------------
# Session staffing configuration
# --------------------------------------------------------------------------


def staffing_config(conn, session_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM session_staffing WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise StaffingNotEnabled("该场次未启用教师排班")
    return row


def staffing_config_or_none(conn, session_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM session_staffing WHERE session_id = ?", (session_id,)
    ).fetchone()


def enable_session_staffing(
    conn,
    session_id: int,
    *,
    ends_at: str,
    required_communities: Sequence[str],
    enabled_by: str = "",
    at: str | None = None,
) -> dict:
    session = get_session(conn, session_id)
    at_db = to_db(at) if at else to_db(now_utc())
    ends_db = to_db(ends_at)
    if at_db >= session["starts_at"]:
        raise Conflict("场次已开课，不能启用教师排班")
    if ends_db <= session["starts_at"]:
        raise ServiceError("结束时刻必须晚于预定开始时刻")
    if staffing_config_or_none(conn, session["id"]) is not None:
        raise Conflict("该场次已启用教师排班")
    communities = _codes(conn, required_communities or [])
    conn.execute(
        """
        INSERT INTO session_staffing
            (session_id, ends_at, required_communities_json, enabled_by, enabled_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (session["id"], ends_db, dumps(communities), enabled_by, at_db),
    )
    _event(
        conn,
        "staffing_enabled",
        enabled_by,
        at_db,
        {"session_id": session["id"], "ends_at": ends_db, "required_communities": communities},
    )
    return get_session_staffing(conn, session_id, at=at_db)


def active_assignment(conn, session_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT a.*, t.code AS teacher_code, t.name AS teacher_name
        FROM session_staffing_assignments a
        JOIN teachers t ON t.id = a.teacher_id
        WHERE a.session_id = ? AND a.released_at IS NULL
        ORDER BY a.id DESC LIMIT 1
        """,
        (session_id,),
    ).fetchone()


def confirmation(conn, session_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT c.*, t.code AS teacher_code, t.name AS teacher_name
        FROM session_staffing_confirmations c
        JOIN teachers t ON t.id = c.teacher_id
        WHERE c.session_id = ?
        """,
        (session_id,),
    ).fetchone()


def is_enabled(conn, session_id: int) -> bool:
    return staffing_config_or_none(conn, session_id) is not None


# --------------------------------------------------------------------------
# Teacher schedule records
# --------------------------------------------------------------------------


def _teacher_schedule_payload(conn, teacher_id: int, code: str) -> dict:
    def active(table: str) -> list[dict]:
        return rows_to_dicts(
            conn.execute(
                f"SELECT * FROM {table} WHERE teacher_id = ? AND superseded_at IS NULL "
                "ORDER BY id",
                (teacher_id,),
            )
        )

    qualifications = active("teacher_qualification_windows")
    for row in qualifications:
        row["communities"] = json.loads(row.pop("communities_json"))
    availability = active("teacher_availability_windows")
    leave = active("teacher_leave_windows")
    return {
        "teacher": code,
        "qualification_windows": qualifications,
        "availability_windows": availability,
        "leave_windows": leave,
    }


def get_teacher_schedule(conn, teacher_code: str) -> dict:
    teacher = get_teacher(conn, teacher_code)
    return _teacher_schedule_payload(conn, teacher["id"], teacher["code"])


def set_teacher_schedule(
    conn,
    teacher_code: str,
    *,
    qualification_windows: Sequence[dict],
    availability_windows: Sequence[dict],
    leave_windows: Sequence[dict],
    updated_by: str = "",
    at: str | None = None,
) -> dict:
    """整体替换某位教师的安排；旧版本标记 superseded，历史与冻结快照不动。"""
    teacher = get_teacher(conn, teacher_code)
    at_db = to_db(at) if at else to_db(now_utc())

    prepared_qual: list[tuple[str, str, str]] = []
    for window in qualification_windows:
        communities = _codes(conn, window.get("communities") or [])
        start = to_db(window["effective_from"])
        end = to_db(window["effective_to"])
        if start >= end:
            raise ServiceError("资质窗口的起始时刻必须早于结束时刻")
        prepared_qual.append((dumps(communities), start, end))

    prepared_avail: list[tuple[str, str]] = []
    for window in availability_windows:
        start = to_db(window["starts_at"])
        end = to_db(window["ends_at"])
        if start >= end:
            raise ServiceError("可授课窗口的起始时刻必须早于结束时刻")
        prepared_avail.append((start, end))

    prepared_leave: list[tuple[str, str, str]] = []
    for window in leave_windows:
        start = to_db(window["starts_at"])
        end = to_db(window["ends_at"])
        if start >= end:
            raise ServiceError("请假窗口的起始时刻必须早于结束时刻")
        prepared_leave.append((start, end, window.get("reason", "")))

    for table in (
        "teacher_qualification_windows",
        "teacher_availability_windows",
        "teacher_leave_windows",
    ):
        conn.execute(
            f"UPDATE {table} SET superseded_at = ? "
            "WHERE teacher_id = ? AND superseded_at IS NULL",
            (at_db, teacher["id"]),
        )
    for communities_json, start, end in prepared_qual:
        conn.execute(
            """
            INSERT INTO teacher_qualification_windows
                (teacher_id, communities_json, effective_from, effective_to, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (teacher["id"], communities_json, start, end, at_db),
        )
    for start, end in prepared_avail:
        conn.execute(
            """
            INSERT INTO teacher_availability_windows
                (teacher_id, starts_at, ends_at, recorded_at)
            VALUES (?, ?, ?, ?)
            """,
            (teacher["id"], start, end, at_db),
        )
    for start, end, reason in prepared_leave:
        conn.execute(
            """
            INSERT INTO teacher_leave_windows
                (teacher_id, starts_at, ends_at, reason, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (teacher["id"], start, end, reason, at_db),
        )
    _event(
        conn,
        "teacher_schedule_replaced",
        updated_by,
        at_db,
        {
            "teacher": teacher["code"],
            "qualification_windows": len(prepared_qual),
            "availability_windows": len(prepared_avail),
            "leave_windows": len(prepared_leave),
        },
    )
    return get_teacher_schedule(conn, teacher["code"])


def _add_window(
    conn,
    teacher_code: str,
    table: str,
    values: dict,
    *,
    actor: str,
    at: str,
) -> dict:
    """Append one new schedule record (registered by a teacher or staff)."""
    teacher = get_teacher(conn, teacher_code)
    at_db = to_db(at) if at else to_db(now_utc())
    if table == "teacher_qualification_windows":
        communities = _codes(conn, values.get("communities") or [])
        start = to_db(values["effective_from"])
        end = to_db(values["effective_to"])
        if start >= end:
            raise ServiceError("资质窗口的起始时刻必须早于结束时刻")
        conn.execute(
            """
            INSERT INTO teacher_qualification_windows
                (teacher_id, communities_json, effective_from, effective_to, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (teacher["id"], dumps(communities), start, end, at_db),
        )
    elif table == "teacher_availability_windows":
        start = to_db(values["starts_at"])
        end = to_db(values["ends_at"])
        if start >= end:
            raise ServiceError("可授课窗口的起始时刻必须早于结束时刻")
        conn.execute(
            """
            INSERT INTO teacher_availability_windows
                (teacher_id, starts_at, ends_at, recorded_at)
            VALUES (?, ?, ?, ?)
            """,
            (teacher["id"], start, end, at_db),
        )
    elif table == "teacher_leave_windows":
        start = to_db(values["starts_at"])
        end = to_db(values["ends_at"])
        if start >= end:
            raise ServiceError("请假窗口的起始时刻必须早于结束时刻")
        conn.execute(
            """
            INSERT INTO teacher_leave_windows
                (teacher_id, starts_at, ends_at, reason, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (teacher["id"], start, end, values.get("reason", ""), at_db),
        )
    else:  # pragma: no cover - internal guard
        raise ServiceError("未知的教师安排类型")
    _event(conn, "teacher_window_added", actor, at_db, {"teacher": teacher["code"], "kind": table})
    return get_teacher_schedule(conn, teacher["code"])


def add_qualification_window(conn, teacher_code: str, payload: dict, *, actor: str, at: str | None = None) -> dict:
    return _add_window(
        conn, teacher_code, "teacher_qualification_windows", payload, actor=actor, at=at
    )


def add_availability_window(conn, teacher_code: str, payload: dict, *, actor: str, at: str | None = None) -> dict:
    return _add_window(
        conn, teacher_code, "teacher_availability_windows", payload, actor=actor, at=at
    )


def add_leave_window(conn, teacher_code: str, payload: dict, *, actor: str, at: str | None = None) -> dict:
    return _add_window(
        conn, teacher_code, "teacher_leave_windows", payload, actor=actor, at=at
    )


# --------------------------------------------------------------------------
# Eligibility & coverage
# --------------------------------------------------------------------------


def _active_windows(conn, table: str, teacher_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT * FROM {table} WHERE teacher_id = ? AND superseded_at IS NULL "
        "ORDER BY id",
        (teacher_id,),
    ).fetchall()


def _cover(
    intervals: Sequence[tuple[str, str, int]],
    start: str,
    end: str,
) -> tuple[bool, list[tuple[str, str, int]]]:
    """Whether the union of half-open intervals covers ``[start, end)``.

    Returns the deterministically chosen intervals (greedy, farthest reach).
    """
    chosen: list[tuple[str, str, int]] = []
    cursor = start
    remaining = list(intervals)
    while cursor < end:
        candidates = [i for i in remaining if i[0] <= cursor and i[1] > cursor]
        if not candidates:
            return False, chosen
        # Farthest reach; tie-break on earliest start then smallest id.
        pick = max(candidates, key=lambda i: (i[1], -int(i[2])))
        chosen.append(pick)
        cursor = pick[1]
        remaining = [i for i in remaining if i != pick]
    return True, chosen


def _qualification_evidence(
    conn, teacher_id: int, required: Sequence[str], start: str, end: str
) -> tuple[bool, list[dict], list[str]]:
    windows = _active_windows(conn, "teacher_qualification_windows", teacher_id)
    missing: list[str] = []
    evidence: list[dict] = []
    seen_ids: set[int] = set()
    for community in required:
        rows = [
            row
            for row in windows
            if community in json.loads(row["communities_json"])
        ]
        if not rows:
            missing.append(community)
            continue
        ok, chosen = _cover(
            [(r["effective_from"], r["effective_to"], r["id"]) for r in rows],
            start,
            end,
        )
        if not ok:
            missing.append(community)
            continue
        for interval_start, interval_end, window_id in chosen:
            if window_id in seen_ids:
                continue
            seen_ids.add(window_id)
            row = next(r for r in rows if r["id"] == window_id)
            evidence.append(
                {
                    "window_id": window_id,
                    "communities": json.loads(row["communities_json"]),
                    "effective_from": interval_start,
                    "effective_to": interval_end,
                    "covers_community": community,
                }
            )
    return not missing, evidence, missing


def _availability_evidence(
    conn, teacher_id: int, start: str, end: str
) -> tuple[bool, list[dict]]:
    windows = _active_windows(conn, "teacher_availability_windows", teacher_id)
    ok, chosen = _cover(
        [(row["starts_at"], row["ends_at"], row["id"]) for row in windows],
        start,
        end,
    )
    evidence = [
        {
            "window_id": window_id,
            "starts_at": window_start,
            "ends_at": window_end,
        }
        for window_start, window_end, window_id in chosen
    ]
    return ok, evidence


def _on_leave(conn, teacher_id: int, start: str, end: str) -> list[dict]:
    leaves = _active_windows(conn, "teacher_leave_windows", teacher_id)
    return [
        {
            "window_id": row["id"],
            "starts_at": row["starts_at"],
            "ends_at": row["ends_at"],
            "reason": row["reason"],
        }
        for row in leaves
        if _overlaps(start, end, row["starts_at"], row["ends_at"])
    ]


def teacher_eligibility(
    conn,
    teacher_id: int,
    *,
    required_communities: Sequence[str],
    starts_at: str,
    ends_at: str,
) -> dict:
    """Static eligibility: qualification, teachable and not on leave."""
    qualified, qualification_evidence, missing = _qualification_evidence(
        conn, teacher_id, required_communities, starts_at, ends_at
    )
    teachable, availability_evidence = _availability_evidence(
        conn, teacher_id, starts_at, ends_at
    )
    leave = _on_leave(conn, teacher_id, starts_at, ends_at)
    reasons: list[dict] = []
    if not qualified:
        reasons.append({"reason": "missing_qualification", "communities": missing})
    if not teachable:
        reasons.append({"reason": "not_teachable"})
    if leave:
        reasons.append({"reason": "on_leave", "leave_windows": leave})
    return {
        "eligible": not reasons,
        "reasons": reasons,
        "coverage": {
            "starts_at": starts_at,
            "ends_at": ends_at,
            "required_communities": list(required_communities),
            "qualification_windows": qualification_evidence,
            "availability_windows": availability_evidence,
            "missing_communities": missing,
            "leave_windows": leave,
        },
    }


def _fixed_occupancy(
    conn, *, exclude_session_ids: Iterable[int] = ()
) -> list[dict]:
    """Published assignments and frozen openings outside the given sessions.

    Each entry is ``{teacher, start, end, label}``.  A published schedule or a
    frozen opening occupies its teacher for the whole session; it cannot be
    moved by a substitute batch.
    """
    excluded = set(exclude_session_ids)
    confirmed_ids = {
        row["session_id"]
        for row in conn.execute(
            "SELECT session_id FROM session_staffing_confirmations"
        )
    }
    rows = conn.execute(
        """
        SELECT a.session_id, t.code AS teacher_code, s.starts_at,
               st.ends_at
        FROM session_staffing_assignments a
        JOIN session_staffing st ON st.session_id = a.session_id
        JOIN sessions s ON s.id = a.session_id
        JOIN teachers t ON t.id = a.teacher_id
        WHERE a.released_at IS NULL
        """
    ).fetchall()
    out: list[dict] = []
    for row in rows:
        if row["session_id"] in excluded or row["session_id"] in confirmed_ids:
            continue
        out.append(
            {
                "teacher": row["teacher_code"],
                "start": row["starts_at"],
                "end": row["ends_at"],
                "label": f"session:{row['session_id']}:assignment",
            }
        )
    for row in conn.execute(
        """
        SELECT c.session_id, t.code AS teacher_code, s.starts_at, st.ends_at
        FROM session_staffing_confirmations c
        JOIN session_staffing st ON st.session_id = c.session_id
        JOIN sessions s ON s.id = c.session_id
        JOIN teachers t ON t.id = c.teacher_id
        """
    ).fetchall():
        if row["session_id"] in excluded:
            continue
        out.append(
            {
                "teacher": row["teacher_code"],
                "start": row["starts_at"],
                "end": row["ends_at"],
                "label": f"session:{row['session_id']}:opened",
            }
        )
    return out


def _build_candidate_resources(
    conn,
    sessions: Sequence[StaffSession],
    *,
    exclude_session_ids: Sequence[int],
) -> tuple[list[TeacherResource], dict[str, dict]]:
    """Static eligibility per teacher plus fixed occupancy for the solver."""
    fixed = _fixed_occupancy(conn, exclude_session_ids=exclude_session_ids)
    blocked: dict[str, list[tuple[str, str, str]]] = {}
    for entry in fixed:
        blocked.setdefault(entry["teacher"], []).append(
            (entry["label"], entry["start"], entry["end"])
        )

    teachers = conn.execute(
        "SELECT id, code FROM teachers ORDER BY code, id"
    ).fetchall()
    resources: list[TeacherResource] = []
    eligibility: dict[str, dict] = {}
    for teacher in teachers:
        eligible_positions: set[int] = set()
        coverage_by_position: dict[int, dict] = {}
        reasons_by_position: dict[int, list[dict]] = {}
        for session in sessions:
            check = teacher_eligibility(
                conn,
                teacher["id"],
                required_communities=session.required_communities,
                starts_at=session.starts_at,
                ends_at=session.ends_at,
            )
            coverage_by_position[session.position] = check["coverage"]
            reasons_by_position[session.position] = check["reasons"]
            if check["eligible"]:
                eligible_positions.add(session.position)
        eligibility[teacher["code"]] = {
            "teacher_id": teacher["id"],
            "positions": coverage_by_position,
            "reasons": reasons_by_position,
        }
        resources.append(
            TeacherResource(
                teacher_id=teacher["id"],
                code=teacher["code"],
                eligible_positions=frozenset(eligible_positions),
                blocked=tuple(blocked.get(teacher["code"], ())),
            )
        )
    return resources, eligibility


def _staff_sessions(conn, session_ids: Sequence[int], at_db: str) -> tuple[list[StaffSession], dict[int, dict]]:
    sessions: list[StaffSession] = []
    context: dict[int, dict] = {}
    for position, session_id in enumerate(session_ids):
        session = get_session(conn, session_id)
        config = staffing_config_or_none(conn, session["id"])
        if config is None:
            raise StaffingNotEnabled(
                f"场次 {session_id} 未启用教师排班",
                details={"session_id": session_id},
            )
        if at_db >= session["starts_at"]:
            raise Conflict(
                f"场次 {session_id} 已开课，不能纳入替班批次",
                details={
                    "session_id": session_id,
                    "starts_at": session["starts_at"],
                },
            )
        assignment = active_assignment(conn, session["id"])
        original = assignment["teacher_code"] if assignment is not None else None
        sessions.append(
            StaffSession(
                session_id=session["id"],
                position=position,
                starts_at=session["starts_at"],
                ends_at=config["ends_at"],
                required_communities=frozenset(
                    json.loads(config["required_communities_json"])
                ),
                original_teacher=original,
            )
        )
        context[position] = {
            "session": session,
            "config": config,
            "assignment": assignment,
        }
    return sessions, context


def _solve_batch(
    conn,
    staff_sessions: Sequence[StaffSession],
    *,
    at_db: str,
) -> dict:
    resources, eligibility = _build_candidate_resources(
        conn,
        staff_sessions,
        exclude_session_ids=[s.session_id for s in staff_sessions],
    )
    result = solve_staffing(staff_sessions, resources)
    return {"result": result, "eligibility": eligibility, "resources": resources}


def _short_staffed_reasons(
    staff_session: StaffSession,
    solve_result,
    eligibility: dict[str, dict],
    resources: Sequence[TeacherResource],
) -> list[dict]:
    """Per-teacher explanation of why a session has no teacher.

    ``reason`` is one of ``not_qualified`` (with ``missing_communities``),
    ``not_teachable``, ``on_leave`` (with the overlapping leave windows),
    ``schedule_conflict`` (with the occupying intervals), or
    ``displaced_by_batch`` (statically eligible but the batch as a whole
    assigns them elsewhere).
    """
    reasons: list[dict] = []
    teacher_by_code = {r.code: r for r in resources}
    for code, info in sorted(eligibility.items()):
        if staff_session.position not in info["positions"]:
            continue
        teacher = teacher_by_code.get(code)
        if teacher is not None and staff_session.position in teacher.eligible_positions:
            blocked = solve_result.blocked.get(staff_session.position, ())
            conflicts = next(
                (b.conflicts for b in blocked if b.teacher == code), ()
            )
            reasons.append(
                {
                    "teacher": code,
                    "reason": "schedule_conflict" if conflicts else "displaced_by_batch",
                    "conflicts": [dict(c) for c in conflicts],
                }
            )
            continue
        reasons.append(
            {
                "teacher": code,
                "reasons": list(info["reasons"].get(staff_session.position, [])),
            }
        )
    if not reasons:
        reasons.append({"reason": "no_eligible_teacher"})
    return reasons


# --------------------------------------------------------------------------
# Staffing status for one session
# --------------------------------------------------------------------------


def _session_status_payload(conn, session: sqlite3.Row, config: sqlite3.Row) -> dict:
    assignment = active_assignment(conn, session["id"])
    opened = confirmation(conn, session["id"])
    required = json.loads(config["required_communities_json"])
    base = {
        "session_id": session["id"],
        "workshop": session["workshop_code"],
        "community": session["community_code"],
        "starts_at": session["starts_at"],
        "ends_at": config["ends_at"],
        "required_communities": required,
        "staffing_enabled": True,
        "staffing_enabled_by": config["enabled_by"],
        "staffing_enabled_at": config["enabled_at"],
    }
    if opened is not None:
        coverage = json.loads(opened["coverage_json"])
        return {
            **base,
            "status": "opened",
            "teacher": opened["teacher_code"],
            "opened_at": opened["confirmed_at"],
            "assignment": (
                {
                    "teacher": assignment["teacher_code"],
                    "assignment_id": assignment["id"],
                }
                if assignment is not None
                else None
            ),
            "coverage": coverage,
            "reasons": [],
        }
    if assignment is None:
        probe = StaffSession(
            session_id=session["id"],
            position=0,
            starts_at=session["starts_at"],
            ends_at=config["ends_at"],
            required_communities=frozenset(required),
            original_teacher=None,
        )
        resources, eligibility = _build_candidate_resources(
            conn, [probe], exclude_session_ids=[session["id"]]
        )
        probe_result = solve_staffing([probe], resources)
        reasons: list[dict] = []
        candidate = probe_result.assignments[0].teacher_code
        if candidate is not None:
            # 有人可接，但没有发布排班：缺员，且给出可接任的教师。
            return {
                **base,
                "status": "short_staffed",
                "teacher": None,
                "assignment": None,
                "coverage": None,
                "reasons": [
                    {
                        "reason": "no_assignment",
                        "candidates": [candidate],
                    }
                ],
            }
        reasons = _short_staffed_reasons(probe, probe_result, eligibility, resources)
        return {
            **base,
            "status": "short_staffed",
            "teacher": None,
            "assignment": None,
            "coverage": None,
            "reasons": reasons,
        }

    teacher_id = assignment["teacher_id"]
    check = teacher_eligibility(
        conn,
        teacher_id,
        required_communities=required,
        starts_at=session["starts_at"],
        ends_at=config["ends_at"],
    )
    conflicts = [
        entry
        for entry in _fixed_occupancy(conn, exclude_session_ids=[session["id"]])
        if entry["teacher"] == assignment["teacher_code"]
        and _overlaps(
            session["starts_at"], config["ends_at"], entry["start"], entry["end"]
        )
    ]
    reasons = list(check["reasons"])
    for entry in conflicts:
        reasons.append(
            {
                "reason": "schedule_conflict",
                "conflicts": [
                    {
                        "session_or_opening": entry["label"],
                        "starts_at": entry["start"],
                        "ends_at": entry["end"],
                    }
                ],
            }
        )
    openable = not reasons
    return {
        **base,
        "status": "openable" if openable else "assigned_not_openable",
        "teacher": assignment["teacher_code"],
        "assignment": {
            "teacher": assignment["teacher_code"],
            "assignment_id": assignment["id"],
            "created_at": assignment["created_at"],
        },
        "coverage": check["coverage"] if openable else None,
        "reasons": reasons,
    }


def get_session_staffing(conn, session_id: int, *, at: str | None = None) -> dict:
    session = get_session(conn, session_id)
    config = staffing_config(conn, session["id"])
    return _session_status_payload(conn, session, config)


def get_session_plan_staffing(conn, session_id: int) -> dict | None:
    """Staffing summary embedded in the read-only plan; None when disabled."""
    config = staffing_config_or_none(conn, session_id)
    if config is None:
        return None
    session = get_session(conn, session_id)
    return _session_status_payload(conn, session, config)


# --------------------------------------------------------------------------
# Batch preview
# --------------------------------------------------------------------------


def _assignment_snapshot(conn, session_ids: Sequence[int]) -> list[dict]:
    out = []
    for session_id in session_ids:
        assignment = active_assignment(conn, session_id)
        out.append(
            {
                "session_id": session_id,
                "assignment_id": assignment["id"] if assignment else None,
                "teacher": assignment["teacher_code"] if assignment else None,
            }
        )
    return out


def _preview_session_payload(
    staff_session: StaffSession,
    solve_result,
    eligibility: dict[str, dict],
    resources: Sequence[TeacherResource],
) -> dict:
    assignment = next(
        a for a in solve_result.assignments if a.position == staff_session.position
    )
    teacher_info = eligibility.get(assignment.teacher_code or "")
    coverage = (
        teacher_info["positions"].get(staff_session.position)
        if teacher_info is not None
        else None
    )
    payload = {
        "position": staff_session.position,
        "session_id": staff_session.session_id,
        "starts_at": staff_session.starts_at,
        "ends_at": staff_session.ends_at,
        "required_communities": sorted(staff_session.required_communities),
        "original_teacher": staff_session.original_teacher,
        "teacher": assignment.teacher_code,
        "retained_original": assignment.retained_original,
        "status": "assignable" if assignment.teacher_code else "short_staffed",
        "coverage": coverage if assignment.teacher_code else None,
        "reasons": [],
    }
    if assignment.teacher_code is None:
        payload["reasons"] = _short_staffed_reasons(
            staff_session, solve_result, eligibility, resources
        )
    return payload


def _preview_result(conn, session_ids: Sequence[int], at_db: str) -> dict:
    staff_sessions, _ = _staff_sessions(conn, session_ids, at_db)
    solved = _solve_batch(conn, staff_sessions, at_db=at_db)
    result = solved["result"]
    sessions_payload = [
        _preview_session_payload(s, result, solved["eligibility"], solved["resources"])
        for s in staff_sessions
    ]
    covered = sum(1 for s in sessions_payload if s["teacher"] is not None)
    return {
        "session_ids": list(session_ids),
        "sessions": sessions_payload,
        "summary": {
            "requested": len(sessions_payload),
            "covered": covered,
            "short_staffed": len(sessions_payload) - covered,
            "retained_original": result.retained_original,
        },
    }


def preview_staffing_batch(
    conn,
    *,
    session_ids: Sequence[int],
    requested_by: str = "",
    at: str | None = None,
) -> dict:
    at_db = to_db(at) if at else to_db(now_utc())
    if len(set(session_ids)) != len(session_ids):
        raise ServiceError("场次清单不允许重复")
    if not session_ids:
        raise ServiceError("替班批次至少需要一个场次")
    # Validate every id up front so a bad batch never leaves a preview row.
    for session_id in session_ids:
        get_session(conn, session_id)
    snapshot = _assignment_snapshot(conn, session_ids)
    result = _preview_result(conn, session_ids, at_db)
    key = "PV-" + hashlib.sha256(
        dumps(
            {
                "session_ids": list(session_ids),
                "snapshot": snapshot,
                "result": result,
            }
        ).encode("utf-8")
    ).hexdigest()[:20]
    existing = conn.execute(
        "SELECT * FROM staffing_previews WHERE preview_key = ?", (key,)
    ).fetchone()
    if existing is not None:
        # 同一批场次、同一原排班、同一结果：复用原预览（不影响本结果的无关
        # 变更不会因复用而产生新预览，确认时也只比较结果）。
        return _preview_payload(existing)
    preview_id = conn.execute(
        """
        INSERT INTO staffing_previews
            (preview_key, created_at, session_ids_json,
             original_assignments_json, result_json, result_hash)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            at_db,
            dumps(list(session_ids)),
            dumps(snapshot),
            dumps(result),
            hashlib.sha256(dumps(result).encode("utf-8")).hexdigest(),
        ),
    ).lastrowid
    _event(
        conn,
        "staffing_previewed",
        requested_by,
        at_db,
        {"preview_id": preview_id, "session_ids": list(session_ids)},
    )
    row = conn.execute(
        "SELECT * FROM staffing_previews WHERE id = ?", (preview_id,)
    ).fetchone()
    return _preview_payload(row)


def _preview_payload(row: sqlite3.Row) -> dict:
    result = json.loads(row["result_json"])
    return {
        "preview_id": row["id"],
        "previewed_at": row["created_at"],
        "batch": {
            "session_ids": result["session_ids"],
            "priority_order": result["session_ids"],
        },
        "sessions": result["sessions"],
        "summary": result["summary"],
        "note": "预览只计算，不占用教师时间；如需发布请确认本预览。",
    }


def get_preview(conn, preview_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM staffing_previews WHERE id = ?", (preview_id,)
    ).fetchone()
    if row is None:
        raise NotFound("替班预览不存在")
    return _preview_payload(row)


def list_previews(conn) -> dict:
    return {
        "previews": [
            _preview_payload(row)
            for row in conn.execute(
                "SELECT * FROM staffing_previews ORDER BY id DESC"
            ).fetchall()
        ]
    }


# --------------------------------------------------------------------------
# Batch confirm / publish
# --------------------------------------------------------------------------


def _pre_publish_confirm(
    conn, preview: sqlite3.Row, at_db: str
) -> tuple[list[int], dict]:
    """Re-validate the previewed batch; refuse the whole batch if it is stale."""
    session_ids = json.loads(preview["session_ids_json"])
    snapshot = json.loads(preview["original_assignments_json"])
    stored = json.loads(preview["result_json"])

    # 1) 目标场次都还不能开课。
    started = []
    for session_id in session_ids:
        session = get_session(conn, session_id)
        if at_db >= session["starts_at"]:
            started.append(
                {"session_id": session_id, "starts_at": session["starts_at"]}
            )
    if started:
        raise PreviewStale(
            "目标场次已经开课，整批不发布，请重新预览",
            details={"reason": "session_started", "sessions": started},
        )

    # 2) 目标场次的原排班未变。
    changed = []
    for before, now_entry in zip(snapshot, _assignment_snapshot(conn, session_ids)):
        if (
            before["assignment_id"] != now_entry["assignment_id"]
            or before["teacher"] != now_entry["teacher"]
        ):
            changed.append(
                {
                    "session_id": now_entry["session_id"],
                    "before": before,
                    "current": now_entry,
                }
            )
    if changed:
        raise PreviewStale(
            "目标场次的原排班已变，整批不发布，请重新预览",
            details={"reason": "assignment_changed", "sessions": changed},
        )

    # 3) 按当前资格、请假与排班重算；只比较每场拟任教师，无关变更不使预览作废。
    fresh = _preview_result(conn, session_ids, at_db)
    stored_teachers = [(s["session_id"], s["teacher"]) for s in stored["sessions"]]
    fresh_teachers = [(s["session_id"], s["teacher"]) for s in fresh["sessions"]]
    if stored_teachers != fresh_teachers:
        differences = [
            {"session_id": sid, "previewed": before, "current": now}
            for (sid, before), (_, now) in zip(stored_teachers, fresh_teachers)
            if before != now
        ]
        raise PreviewStale(
            "按当前资格、请假与排班重算的替班结果与预览不同，整批不发布，请重新预览",
            details={
                "reason": "result_changed",
                "differences": differences,
                "previewed": stored_teachers,
                "current": fresh_teachers,
            },
        )
    return session_ids, stored


def _release(conn, assignment: sqlite3.Row, at_db: str, reason: str) -> None:
    conn.execute(
        """
        UPDATE session_staffing_assignments
        SET released_at = ?, release_reason = ?
        WHERE id = ? AND released_at IS NULL
        """,
        (at_db, reason, assignment["id"]),
    )


def _teacher_id(conn, code: str) -> int:
    return get_teacher(conn, code)["id"]


def _publish_assignments(
    conn,
    stored: dict,
    batch_id: int,
    at_db: str,
) -> None:
    """Publish exactly the previewed result: release old plans, write new versions."""
    for session_payload in stored["sessions"]:
        session_id = session_payload["session_id"]
        target = session_payload["teacher"]
        assignment = active_assignment(conn, session_id)
        if target is None:
            # 缺员场次的旧排班一并解除。
            if assignment is not None:
                _release(conn, assignment, at_db, "short_staffed_released")
            continue
        if assignment is not None and assignment["teacher_code"] == target:
            continue  # 保留原教师：无需新版本。
        if assignment is not None:
            _release(conn, assignment, at_db, "substituted")
        conn.execute(
            """
            INSERT INTO session_staffing_assignments
                (session_id, teacher_id, batch_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (session_id, _teacher_id(conn, target), batch_id, at_db),
        )


def confirm_staffing_batch(
    conn,
    preview_id: int,
    *,
    confirmed_by: str = "",
    at: str | None = None,
) -> dict:
    preview = conn.execute(
        "SELECT * FROM staffing_previews WHERE id = ?", (preview_id,)
    ).fetchone()
    if preview is None:
        raise NotFound("替班预览不存在")
    at_db = to_db(at) if at else to_db(now_utc())

    existing = conn.execute(
        "SELECT * FROM staffing_batches WHERE preview_id = ?", (preview_id,)
    ).fetchone()
    if existing is not None:
        # 同一预览重发：返回原发布结果，不重复写排班。
        return _batch_payload(conn, existing)

    session_ids, stored = _pre_publish_confirm(conn, preview, at_db)

    batch_id = conn.execute(
        """
        INSERT INTO staffing_batches
            (batch_key, preview_id, created_at, created_by, session_ids_json,
             confirmed_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "SB-" + hashlib.sha256(
                dumps({"preview": preview_id, "at": at_db}).encode("utf-8")
            ).hexdigest()[:20],
            preview_id,
            at_db,
            confirmed_by,
            dumps(session_ids),
            dumps(stored),
        ),
    ).lastrowid
    _publish_assignments(conn, stored, batch_id, at_db)
    _event(
        conn,
        "staffing_batch_confirmed",
        confirmed_by,
        at_db,
        {"batch_id": batch_id, "preview_id": preview_id, "session_ids": session_ids},
    )
    row = conn.execute(
        "SELECT * FROM staffing_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    return _batch_payload(conn, row)


def _batch_payload(conn, batch: sqlite3.Row) -> dict:
    stored = json.loads(batch["confirmed_json"])
    sessions = []
    for item in stored["sessions"]:
        # The publish result is frozen in the batch record: a later batch or a
        # later opening never rewrites what this batch published, so replays
        # and lookups stay stable.
        sessions.append(
            {
                "position": item["position"],
                "session_id": item["session_id"],
                "teacher": item["teacher"],
                "retained_original": item.get("retained_original", False),
                "status": "assigned" if item["teacher"] is not None else "short_staffed",
            }
        )
    return {
        "batch_id": batch["id"],
        "preview_id": batch["preview_id"],
        "confirmed_at": batch["created_at"],
        "confirmed_by": batch["created_by"],
        "session_ids": json.loads(batch["session_ids_json"]),
        "sessions": sessions,
        "summary": {
            "requested": len(sessions),
            "assigned": sum(1 for s in sessions if s["teacher"] is not None),
            "short_staffed": sum(1 for s in sessions if s["teacher"] is None),
        },
        "opening_status_note": (
            "sessions[].status 只反映本批次发布结果（assigned / short_staffed）；"
            "开班确认状态请查 /sessions/{id}/staffing 或 /sessions/{id}/opening。"
        ),
        "note": (
            "批次已发布。启用教师排班的场次仍须由已发布排班上的教师在预定开始后、"
            "结束前确认开班，学员才能签到。"
        ),
    }


def get_batch(conn, batch_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM staffing_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise NotFound("替班批次不存在")
    return _batch_payload(conn, row)


def list_batches(conn) -> dict:
    return {
        "batches": [
            _batch_payload(conn, row)
            for row in conn.execute(
                "SELECT * FROM staffing_batches ORDER BY id DESC"
            ).fetchall()
        ]
    }


# --------------------------------------------------------------------------
# Opening confirmation
# --------------------------------------------------------------------------


def _opening_payload(conn, session: sqlite3.Row, config: sqlite3.Row, row: sqlite3.Row) -> dict:
    return {
        "session_id": session["id"],
        "workshop": session["workshop_code"],
        "community": session["community_code"],
        "starts_at": session["starts_at"],
        "ends_at": config["ends_at"],
        "status": "opened",
        "teacher": row["teacher_code"],
        "confirmed_at": row["confirmed_at"],
        "recorded_at": row["recorded_at"],
        "confirmed_by": row["confirmed_by"],
        "coverage": json.loads(row["coverage_json"]),
        "frozen": True,
        "note": (
            "开班已确认：教师、当时排班与覆盖本场的资质/可授课时段已固定，"
            "后来的请假或资质变更不改写本记录。"
        ),
    }


def confirm_opening(
    conn,
    session_id: int,
    *,
    teacher_code: str,
    at: str | None = None,
    confirmed_by: str = "",
) -> dict:
    session = get_session(conn, session_id)
    config = staffing_config(conn, session["id"])
    teacher = get_teacher(conn, teacher_code)
    at_db = to_db(at) if at else to_db(now_utc())
    existing = confirmation(conn, session["id"])
    if existing is not None:
        if existing["teacher_code"] == teacher["code"]:
            # 同一教师重试：取回原冻结记录，绝不重新校验。
            return _opening_payload(conn, session, config, existing)
        raise Conflict(
            "本场已由其他教师确认开班，原记录不可更改",
            details={
                "session_id": session["id"],
                "confirmed_teacher": existing["teacher_code"],
            },
        )
    if at_db < session["starts_at"]:
        raise Conflict(
            "尚未到预定开始时刻，不能确认开班",
            details={
                "session_id": session["id"],
                "starts_at": session["starts_at"],
            },
        )
    if at_db >= config["ends_at"]:
        raise Conflict(
            "已过预定结束时刻，不能确认开班",
            details={
                "session_id": session["id"],
                "ends_at": config["ends_at"],
            },
        )
    assignment = active_assignment(conn, session["id"])
    if assignment is None:
        raise SessionCannotOpen(
            "本场缺员，没有已发布排班的教师，无法确认开班",
            details={"session_id": session["id"], "reasons": [{"reason": "no_assignment"}]},
        )
    if assignment["teacher_code"] != teacher["code"]:
        raise Conflict(
            "只能由本场已发布排班上的教师确认开班",
            details={
                "session_id": session["id"],
                "assigned_teacher": assignment["teacher_code"],
                "requested_teacher": teacher["code"],
            },
        )
    required = json.loads(config["required_communities_json"])
    check = teacher_eligibility(
        conn,
        assignment["teacher_id"],
        required_communities=required,
        starts_at=session["starts_at"],
        ends_at=config["ends_at"],
    )
    conflicts = [
        entry
        for entry in _fixed_occupancy(conn, exclude_session_ids=[session["id"]])
        if entry["teacher"] == teacher["code"]
        and _overlaps(
            session["starts_at"], config["ends_at"], entry["start"], entry["end"]
        )
    ]
    reasons = list(check["reasons"])
    for entry in conflicts:
        reasons.append(
            {
                "reason": "schedule_conflict",
                "conflicts": [
                    {
                        "session_or_opening": entry["label"],
                        "starts_at": entry["start"],
                        "ends_at": entry["end"],
                    }
                ],
            }
        )
    if reasons:
        raise SessionCannotOpen(
            "教师当前资质、可授课状态或排班不再符合，不能确认开班",
            details={
                "session_id": session["id"],
                "teacher": teacher["code"],
                "reasons": reasons,
            },
        )
    coverage = dict(check["coverage"])
    coverage["teacher"] = teacher["code"]
    coverage["assignment_id"] = assignment["id"]
    coverage["confirmed_at"] = at_db
    now = to_db(now_utc())
    conn.execute(
        """
        INSERT INTO session_staffing_confirmations
            (session_id, teacher_id, assignment_id, confirmed_at, recorded_at,
             coverage_json, confirmed_by)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session["id"],
            teacher["id"],
            assignment["id"],
            at_db,
            now,
            dumps(coverage),
            confirmed_by,
        ),
    )
    _event(
        conn,
        "session_opened",
        confirmed_by or teacher["code"],
        at_db,
        {"session_id": session["id"], "teacher": teacher["code"]},
    )
    row = confirmation(conn, session["id"])
    return _opening_payload(conn, session, config, row)


def get_opening(conn, session_id: int) -> dict:
    session = get_session(conn, session_id)
    config = staffing_config(conn, session["id"])
    row = confirmation(conn, session["id"])
    if row is None:
        return {
            **get_session_staffing(conn, session_id),
            "opened": False,
        }
    payload = _opening_payload(conn, session, config, row)
    payload["opened"] = True
    return payload


# --------------------------------------------------------------------------
# Check-in gate
# --------------------------------------------------------------------------


def assert_open_for_checkin(conn, session: sqlite3.Row) -> None:
    """Staffed sessions only accept new check-ins after the opening is confirmed.

    Called before any evaluation or deduction so a refusal here never consumes
    an admission code or a voucher hour.
    """
    config = staffing_config_or_none(conn, session["id"])
    if config is None:
        return
    if confirmation(conn, session["id"]) is not None:
        return
    assignment = active_assignment(conn, session["id"])
    raise SessionNotOpened(
        "本场已启用教师排班，但尚未确认开班，暂不接受新的签到",
        details={
            "session_id": session["id"],
            "starts_at": session["starts_at"],
            "ends_at": config["ends_at"],
            "assigned_teacher": assignment["teacher_code"] if assignment else None,
            "staffing_status": "short_staffed" if assignment is None else "assigned_not_opened",
        },
    )
