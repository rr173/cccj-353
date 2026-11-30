"""Substitute-teacher batch solver (pure functions, unit-testable).

The problem
-----------
A batch lists enabled, not-yet-started sessions in priority order.  Each
session needs one teacher who is qualified for every required community,
is teachable over the whole session, is not on leave, and is not already
responsible for an overlapping session.  Published schedules *outside* the
batch (and frozen opening confirmations) keep occupying their teachers and
cannot be moved; schedules inside the batch may be reassigned together.

Objective (strictly ordered)
----------------------------
1. Open as many sessions as possible.
2. With the same count, prefer keeping earlier sessions in input order
   (lexicographically: cover session 1 before session 2, ...).
3. With the same covered set, keep as many *original* teachers as possible.
4. Still tied: compare the teacher codes of the covered sessions in input
   order and take the lexicographically smallest list (缺员 positions are
   identical at this stage and are simply skipped).

Intervals are half-open ``[start, end)`` compared as fixed-width UTC strings,
so a session ending exactly when the next starts does not conflict.

The search is an exact branch-and-bound: sessions are chosen most-constrained
first; the bound combines a per-teacher interval-scheduling capacity ceiling
for coverage with a per-original interval-scheduling ceiling for retention,
so it prunes only states that provably cannot beat the best solution found so
far.  A defensive node budget returns the best valid assignment found (the
greedy seed) instead of running unbounded on pathological batches; ordinary
batches stay far below it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class StaffSession:
    """One session to schedule, in batch input order."""

    session_id: int
    position: int
    starts_at: str
    ends_at: str
    required_communities: frozenset[str]
    original_teacher: str | None


@dataclass(frozen=True)
class TeacherResource:
    """One candidate teacher.

    ``eligible_positions`` is the static eligibility (qualification,
    teachable window and leave already checked).  ``blocked`` holds intervals
    already occupied by published schedules outside the batch and by frozen
    opening confirmations; the label is only used for explanations.
    """

    teacher_id: int
    code: str
    eligible_positions: frozenset[int]
    blocked: tuple[tuple[str, str, str], ...]  # (label, start, end)


@dataclass(frozen=True)
class StaffAssignment:
    position: int
    session_id: int
    teacher_code: str | None
    original_teacher: str | None
    retained_original: bool


@dataclass(frozen=True)
class BlockedCandidate:
    teacher: str
    conflicts: tuple[dict, ...]


@dataclass(frozen=True)
class SolveResult:
    assignments: tuple[StaffAssignment, ...]
    covered: int
    retained_original: int
    blocked: dict[int, tuple[BlockedCandidate, ...]]

    def teacher_by_position(self) -> dict[int, str | None]:
        return {a.position: a.teacher_code for a in self.assignments}

    def payload(self) -> list[dict]:
        return [
            {
                "position": a.position,
                "session_id": a.session_id,
                "teacher": a.teacher_code,
                "original_teacher": a.original_teacher,
                "retained_original": a.retained_original,
            }
            for a in self.assignments
        ]


def _overlaps(start: str, end: str, other_start: str, other_end: str) -> bool:
    return other_start < end and start < other_end


def _score(
    sessions: Sequence[StaffSession],
    assigned: Sequence[str | None],
) -> tuple[int, int, int, tuple[str, ...]]:
    n = len(sessions)
    covered = 0
    mask = 0
    retained = 0
    codes: list[str] = []
    for session in sessions:
        code = assigned[session.position]
        if code is None:
            continue
        covered += 1
        mask |= 1 << (n - 1 - session.position)
        if session.original_teacher is not None and code == session.original_teacher:
            retained += 1
        codes.append(code)
    return covered, mask, retained, tuple(codes)


def _is_better(
    candidate: tuple[int, int, int, tuple[str, ...]],
    best: tuple[int, int, int, tuple[str, ...]] | None,
) -> bool:
    if best is None:
        return True
    covered, mask, retained, codes = candidate
    best_covered, best_mask, best_retained, best_codes = best
    if covered != best_covered:
        return covered > best_covered
    if mask != best_mask:
        return mask > best_mask
    if retained != best_retained:
        return retained > best_retained
    return codes < best_codes


def solve_staffing(
    sessions: Sequence[StaffSession],
    teachers: Sequence[TeacherResource],
    *,
    node_budget: int | None = None,
) -> SolveResult:
    """Return the optimal assignment for the whole batch.  Deterministic.

    The search is exact.  ``node_budget`` is a defensive cap for pathological
    batches: when it is reached the best assignment found so far (the greedy
    seed is itself a valid assignment) is returned.  Normal batches finish
    far below the cap.
    """
    n = len(sessions)
    if node_budget is None:
        node_budget = max(20_000, 2_500 * n)
    ordered_teachers = sorted(teachers, key=lambda t: (t.code, t.teacher_id))
    session_by_position = {s.position: s for s in sessions}
    eligible_by_position: dict[int, list[str]] = {
        s.position: [
            t.code for t in ordered_teachers if s.position in t.eligible_positions
        ]
        for s in sessions
    }

    # Intervals chosen during the search; fixed occupancy starts the map.
    chosen: dict[str, list[tuple[str, str]]] = {
        t.code: [] for t in ordered_teachers
    }
    fixed: dict[str, tuple[tuple[str, str, str], ...]] = {
        t.code: t.blocked for t in ordered_teachers
    }
    assigned: list[str | None] = [None] * n

    def feasible(session: StaffSession, code: str) -> list[dict]:
        conflicts: list[dict] = []
        for label, start, end in fixed[code]:
            if _overlaps(session.starts_at, session.ends_at, start, end):
                conflicts.append(
                    {
                        "reason": "outside_batch_schedule",
                        "session_or_opening": label,
                        "starts_at": start,
                        "ends_at": end,
                    }
                )
        for start, end in chosen[code]:
            if _overlaps(session.starts_at, session.ends_at, start, end):
                conflicts.append(
                    {
                        "reason": "batch_schedule",
                        "starts_at": start,
                        "ends_at": end,
                    }
                )
        return conflicts

    # Greedy seed
    seed_assigned: list[str | None] = [None] * n
    seed_chosen: dict[str, list[tuple[str, str]]] = {t.code: [] for t in ordered_teachers}

    def seed_feasible(session: StaffSession, code: str) -> bool:
        for _, start, end in fixed[code]:
            if _overlaps(session.starts_at, session.ends_at, start, end):
                return False
        for start, end in seed_chosen[code]:
            if _overlaps(session.starts_at, session.ends_at, start, end):
                return False
        return True

    seed_processed: set[int] = set()
    while len(seed_processed) < n:
        remaining = [s for s in sessions if s.position not in seed_processed]
        pick = min(
            remaining,
            key=lambda s: (
                sum(
                    1
                    for c in eligible_by_position[s.position]
                    if seed_feasible(s, c)
                ),
                s.starts_at,
                s.position,
            ),
        )
        options = [
            c for c in eligible_by_position[pick.position]
            if seed_feasible(pick, c)
        ]
        original = pick.original_teacher
        if original in options:
            choice = original
        elif options:
            choice = options[0]
        else:
            choice = None
        seed_assigned[pick.position] = choice
        if choice is not None:
            seed_chosen[choice].append((pick.starts_at, pick.ends_at))
        seed_processed.add(pick.position)
    best_score: tuple[int, int, int, tuple[str, ...]] = _score(sessions, seed_assigned)
    best_assign = list(seed_assigned)

    # Optimistic per-position values: cover every statically eligible session
    # with its smallest eligible teacher, and retain every original teacher
    # that is statically eligible (conflicts ignored).
    optimistic_code = {
        s.position: (eligible_by_position[s.position][0]
                     if eligible_by_position[s.position] else None)
        for s in sessions
    }
    # Static coverage ceiling: each teacher can physically attend only its
    # maximum set of pairwise non-overlapping eligible sessions, so the batch
    # can never cover more than the sum of those capacities.  Computing it once
    # gives a sound ceiling for branch-and-bound.
    def scheduling_capacity(positions: list[int], teacher_code: str) -> int:
        candidates = [
            session_by_position[p]
            for p in positions
            if p in eligible_by_position and teacher_code in eligible_by_position[p]
        ]
        last_end = ""
        capacity = 0
        for session in sorted(candidates, key=lambda s: (s.ends_at, s.starts_at)):
            if session.starts_at >= last_end:
                capacity += 1
                last_end = session.ends_at
        return capacity

    def coverage_ceiling(processed: set[int]) -> tuple[int, int]:
        """Upper bound on (covered count, lexicographic mask) for a completion.

        The lexicographically greatest mask with at most ``k`` covered
        positions is the one covering the first ``k`` positions, so it bounds
        every reachable mask numerically.
        """
        fixed = 0
        remaining: list[int] = []
        for session in sessions:
            pos = session.position
            if pos in processed:
                if assigned[pos] is not None:
                    fixed += 1
            elif eligible_by_position[pos]:
                remaining.append(pos)
        capacity = sum(
            scheduling_capacity(remaining, t.code) for t in ordered_teachers
        )
        ceiling = fixed + min(len(remaining), capacity)
        mask = ((1 << ceiling) - 1) << (n - ceiling) if ceiling else 0
        return ceiling, mask

    def retained_upper_bound(processed: set[int], covered_mask: int) -> int:
        """Upper bound on how many originals any completion can keep.

        A teacher can only retain sessions it can physically attend, so for
        each original teacher at most the maximum number of pairwise
        non-overlapping candidate sessions can be kept.  Conflicts already
        fixed by processed positions are *not* subtracted here, which only
        makes the bound looser (never unsound).
        """
        retained = 0
        candidates_by_original: dict[str, list[StaffSession]] = {}
        for session in sessions:
            pos = session.position
            if pos in processed:
                if assigned[pos] is not None and assigned[pos] == session.original_teacher:
                    retained += 1
                continue
            if not covered_mask & (1 << (n - 1 - pos)):
                continue
            original = session.original_teacher
            if original is None or original not in eligible_by_position[pos]:
                continue
            candidates_by_original.setdefault(original, []).append(session)
        for candidates in candidates_by_original.values():
            # Greedy interval scheduling by end instant: the exact maximum
            # number of pairwise non-overlapping sessions for one teacher.
            last_end = ""
            for session in sorted(candidates, key=lambda s: (s.ends_at, s.starts_at)):
                if session.starts_at >= last_end:
                    retained += 1
                    last_end = session.ends_at
        return retained

    def optimistic_bound(processed: set[int]) -> tuple[int, int, int, tuple[str, ...]]:
        ceiling, ceiling_mask = coverage_ceiling(processed)
        mask = 0
        covered = 0
        codes: list[str] = []
        for session in sessions:
            pos = session.position
            if pos in processed:
                code = assigned[pos]
            else:
                code = optimistic_code[pos]
            if code is None:
                continue
            covered += 1
            mask |= 1 << (n - 1 - pos)
            codes.append(code)
        covered = min(covered, ceiling)
        mask = max(mask, ceiling_mask)
        return covered, mask, retained_upper_bound(processed, mask), tuple(codes)

    def bound_cannot_beat(
        bound: tuple[int, int, int, tuple[str, ...] ],
        best: tuple[int, int, int, tuple[str, ...]],
    ) -> bool:
        """Prune only when every completion is provably not better.

        ``bound`` covers a superset of any completion (so more covered, a
        numerically larger mask, and, at the same covering set, teacher codes
        no larger than any completion's), while its retention is an
        over-count.  Anything the bound cannot beat is unreachable.
        """
        bc, bm, br, bcodes = bound
        best_c, best_m, best_r, best_codes = best
        if bc < best_c:
            return True
        if bc == best_c and bm < best_m:
            return True
        if bc == best_c and bm == best_m:
            if br < best_r:
                return True
            if br == best_r and bcodes >= best_codes:
                return True
        return False

    nodes = 0

    def dfs(processed: set[int]) -> None:
        nonlocal best_score, best_assign, nodes
        nodes += 1
        if nodes > node_budget:
            return
        if len(processed) == n:
            score = _score(sessions, assigned)
            if _is_better(score, best_score):
                best_score = score
                best_assign = list(assigned)
            return
        if bound_cannot_beat(optimistic_bound(processed), best_score):
            return
        # Most-constrained remaining session.
        remaining = [s for s in sessions if s.position not in processed]
        feasible_now = {
            s.position: [
                code for code in eligible_by_position[s.position]
                if not feasible(s, code)
            ]
            for s in remaining
        }
        pick = min(
            remaining,
            key=lambda s: (len(feasible_now[s.position]), s.starts_at, s.position),
        )
        options = sorted(feasible_now[pick.position])
        original = pick.original_teacher
        original_option = [original] if original in options else []
        others = [c for c in options if c != original]
        # Prefer the original teacher, then smallest codes, then short-staffed.
        for code in original_option + others:
            assigned[pick.position] = code
            chosen[code].append((pick.starts_at, pick.ends_at))
            processed.add(pick.position)
            dfs(processed)
            processed.remove(pick.position)
            chosen[code].pop()
            assigned[pick.position] = None
        # Short-staffed branch last.
        assigned[pick.position] = None
        processed.add(pick.position)
        dfs(processed)
        processed.remove(pick.position)

    dfs(set())

    # Materialise the optimum and explain every short-staffed session.
    result_assignments = []
    for session in sessions:
        code = best_assign[session.position]
        retained = (
            code is not None
            and session.original_teacher is not None
            and code == session.original_teacher
        )
        result_assignments.append(
            StaffAssignment(
                position=session.position,
                session_id=session.session_id,
                teacher_code=code,
                original_teacher=session.original_teacher,
                retained_original=retained,
            )
        )

    def explain(session: "StaffSession", teacher_code: str) -> tuple[dict, ...]:
        """Why a *statically* eligible teacher still cannot take this session."""
        conflicts: list[dict] = []
        for label, start, end in fixed[teacher_code]:
            if _overlaps(session.starts_at, session.ends_at, start, end):
                conflicts.append(
                    {
                        "reason": "outside_batch_schedule",
                        "session_or_opening": label,
                        "starts_at": start,
                        "ends_at": end,
                    }
                )
        for start, end in final_chosen[teacher_code]:
            if _overlaps(session.starts_at, session.ends_at, start, end):
                conflicts.append(
                    {
                        "reason": "batch_schedule",
                        "starts_at": start,
                        "ends_at": end,
                    }
                )
        return tuple(conflicts)

    # Chosen intervals of the optimum, for explanations.
    final_chosen: dict[str, list[tuple[str, str]]] = {t.code: [] for t in ordered_teachers}
    for session in sessions:
        code = best_assign[session.position]
        if code is not None:
            final_chosen[code].append((session.starts_at, session.ends_at))

    blocked: dict[int, tuple[BlockedCandidate, ...]] = {}
    for session in sessions:
        code = best_assign[session.position]
        if code is not None:
            continue
        blocked[session.position] = tuple(
            BlockedCandidate(
                teacher=teacher_code,
                conflicts=explain(session, teacher_code),
            )
            for teacher_code in eligible_by_position[session.position]
        )

    covered = sum(1 for a in result_assignments if a.teacher_code is not None)
    retained = sum(1 for a in result_assignments if a.retained_original)
    return SolveResult(
        assignments=tuple(result_assignments),
        covered=covered,
        retained_original=retained,
        blocked=blocked,
    )
