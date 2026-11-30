"""替班批次求解器：覆盖数、输入顺序、保留原教师、字典序，纯函数单测。"""
from __future__ import annotations

from app.staffing_solver import (
    StaffSession,
    TeacherResource,
    solve_staffing,
)


def session(position, sid, start, end, original=None, communities=("C",)):
    return StaffSession(
        session_id=sid,
        position=position,
        starts_at=start,
        ends_at=end,
        required_communities=frozenset(communities),
        original_teacher=original,
    )


def teacher(code, eligible, blocked=()):
    return TeacherResource(
        teacher_id=int(code[1:]),
        code=code,
        eligible_positions=frozenset(eligible),
        blocked=tuple(blocked),
    )


def codes(result):
    return {a.session_id: a.teacher_code for a in result.assignments}


# ----------------------------------------------------------- 覆盖优先


def test_covers_maximum_number_of_sessions():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(2, 3, "2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
    ]
    # T1 can only cover one of the two overlapping sessions; T2 covers the third.
    t1 = teacher("T1", {0, 1})
    t2 = teacher("T2", {2})
    result = solve_staffing(sessions, [t1, t2])
    assert result.covered == 2
    assert codes(result) == {1: "T1", 2: None, 3: "T2"}


def test_overlap_allows_back_to_back():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z"),
    ]
    t1 = teacher("T1", {0, 1})
    result = solve_staffing(sessions, [t1])
    assert result.covered == 2
    assert codes(result) == {1: "T1", 2: "T1"}


def test_overlap_blocks_crossing():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T09:59:59Z", "2026-01-01T11:00:00Z"),
    ]
    t1 = teacher("T1", {0, 1})
    result = solve_staffing(sessions, [t1])
    assert result.covered == 1
    # Same count: earlier input session wins.
    assert codes(result)[1] == "T1"
    assert codes(result)[2] is None


# ----------------------------------------------------------- 输入顺序


def test_same_count_prefers_earlier_sessions():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
    ]
    t1 = teacher("T1", {0, 1})
    result = solve_staffing(sessions, [t1])
    assert codes(result) == {1: "T1", 2: None}


def test_earlier_session_priority_is_lexicographic_mask():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
    ]
    # One teacher, two overlapping sessions -> exactly one can open; the
    # earlier input session wins.
    result = solve_staffing(sessions, [teacher("T1", {0, 1})])
    assert result.covered == 1
    assert codes(result) == {1: "T1", 2: None}


# ----------------------------------------------------------- 保留原教师


def test_retains_as_many_original_teachers_as_possible():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", original="T2"),
        session(1, 2, "2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z", original="T1"),
    ]
    t1 = teacher("T1", {0, 1})
    t2 = teacher("T2", {0, 1})
    result = solve_staffing(sessions, [t1, t2])
    assert codes(result) == {1: "T2", 2: "T1"}
    assert result.retained_original == 2


def test_retention_outranks_lexicographic_codes():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", original="T2"),
        session(1, 2, "2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
    ]
    # T1 (code sorts first) could take session 1, but that loses T2 as the
    # original on session 2... here session 1's original is T2, so keeping it
    # retains one original while assigning T1 retains none.
    t1 = teacher("T1", {0, 1})
    t2 = teacher("T2", {0, 1})
    result = solve_staffing(sessions, [t1, t2])
    assert codes(result)[1] == "T2"
    assert codes(result)[2] == "T1"


def test_original_teacher_wins_tie_on_first_session():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", original="T2"),
        session(1, 2, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", original="T2"),
    ]
    # Only T2 may cover session 1 (T1 is statically ineligible), and only one
    # overlapping session can be covered: same count keeps session 1, whose
    # original T2 is retained.
    result = solve_staffing(sessions, [teacher("T1", set()), teacher("T2", {0, 1})])
    assert result.covered == 1
    assert result.retained_original == 1
    assert codes(result) == {1: "T2", 2: None}


def test_tie_prefers_retaining_original_over_smaller_code():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", original="T2"),
        session(1, 2, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
    ]
    # One overlapping slot.  Both teachers could take it; T1 is the smaller
    # code, but T2 is the original, so retaining the original wins.
    result = solve_staffing(sessions, [teacher("T1", {0}), teacher("T2", {0})])
    assert result.covered == 1
    assert result.retained_original == 1
    assert codes(result) == {1: "T2", 2: None}


# ----------------------------------------------------------- 字典序


def test_lexicographically_smallest_codes_on_full_tie():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(2, 3, "2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
    ]
    # One teacher, sessions 1 and 2 overlap and 3 is separate: at most two can
    # be covered.  Same count, so the earlier session in input order wins the
    # contested slot.
    result = solve_staffing(sessions, [teacher("T1", {0, 1, 2})])
    assert result.covered == 2
    assert codes(result) == {1: "T1", 2: None, 3: "T1"}


def test_code_order_is_per_session_in_input_order():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        session(1, 2, "2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
    ]
    # T1 fits only the first session; T2 and T3 fit both.  All sessions can be
    # covered, retention is 0, so the smaller code wins second place.
    result = solve_staffing(
        sessions,
        [teacher("T1", {0}), teacher("T2", {0, 1}), teacher("T3", {0, 1})],
    )
    assert codes(result) == {1: "T1", 2: "T2"}


# ----------------------------------------------------------- 固定占用


def test_outside_batch_schedule_blocks_crossing_session():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:30:00Z"),
    ]
    # T1 is already committed elsewhere 10:00-11:00 and cannot be moved.
    t1 = teacher("T1", {0}, blocked=[("session:9:assignment",
                                      "2026-01-01T10:00:00Z",
                                      "2026-01-01T11:00:00Z")])
    result = solve_staffing(sessions, [t1])
    assert result.covered == 0
    conflicts = result.blocked[0][0].conflicts
    assert conflicts and conflicts[0]["reason"] == "outside_batch_schedule"


def test_outside_batch_schedule_that_ends_in_time_is_fine():
    sessions = [
        session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
    ]
    t1 = teacher("T1", {0}, blocked=[("session:9:assignment",
                                      "2026-01-01T11:00:00Z",
                                      "2026-01-01T12:00:00Z")])
    result = solve_staffing(sessions, [t1])
    assert codes(result) == {1: "T1"}


def test_short_staffed_reports_every_candidate():
    sessions = [session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z")]
    t1 = teacher("T1", {0}, blocked=[("session:9:assignment",
                                      "2026-01-01T09:30:00Z",
                                      "2026-01-01T10:00:00Z")])
    t2 = teacher("T2", {0}, blocked=[("session:9:assignment",
                                      "2026-01-01T08:00:00Z",
                                      "2026-01-01T10:00:00Z")])
    result = solve_staffing(sessions, [t1, t2])
    assert result.covered == 0
    assert [b.teacher for b in result.blocked[0]] == ["T1", "T2"]


def test_ineligible_teachers_are_not_candidates():
    sessions = [session(0, 1, "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z")]
    result = solve_staffing(sessions, [teacher("T1", set())])
    assert codes(result) == {1: None}
    assert result.blocked[0] == ()
