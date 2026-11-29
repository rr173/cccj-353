"""Class-hour guarantee solver (pure functions, unit-testable).

The problem
-----------
One student holds voucher batches (课时券批次), each with an integer number
of hours, a set of communities it may pay for (empty = cross-community) and
an expiry instant.  The student's active bookings each demand an integer
number of hours for one session.  A batch may cover a demand only if

* the batch is usable in the session's community, and
* the batch is still valid at the session's start
  (``batch.expires_at >= session.starts_at``; expiring exactly at the start
  is allowed).

Every not-yet-checked-in, not-yet-expired booking must be fully covered by
the batches' *remaining* hours (registered hours minus already deducted
hours).  One session may be paid jointly by several batches, and the system
may freely re-arrange which batches back which booking -- only actual
check-in deductions are pinned.

Feasibility is a transportation problem and is solved exactly with a small
Edmonds-Karp max-flow over integer capacities.

At check-in the deduction for the session being checked in is planned
greedily: batches are considered by ascending ``(expires_at, batch_no,
batch_id)`` and each is drained as much as possible *while keeping every
other still-active booking feasible*.  The result is the lexicographically
earliest-expiry-heavy deduction that preserves the guarantee.
"""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class VoucherPool:
    """One voucher batch with its remaining (not yet deducted) hours."""

    batch_id: int
    batch_no: str
    community_ids: frozenset[int]  # empty = cross-community
    expires_at: str
    remaining: int


@dataclass(frozen=True)
class HourDemand:
    """One active booking's hour requirement for one session."""

    booking_id: int
    community_id: int
    starts_at: str
    hours: int


def covers(pool: VoucherPool, demand: HourDemand) -> bool:
    """Whether the batch may pay for this booking's session."""
    if pool.community_ids and demand.community_id not in pool.community_ids:
        return False
    return pool.expires_at >= demand.starts_at


def _max_flow(capacity: list[list[int]], source: int, sink: int) -> int:
    """Edmonds-Karp on a dense integer capacity matrix."""
    n = len(capacity)
    residual = [row[:] for row in capacity]
    flow = 0
    while True:
        parent = [-1] * n
        parent[source] = source
        queue = [source]
        for node in queue:
            if node == sink:
                break
            row = residual[node]
            for nxt in range(n):
                if parent[nxt] == -1 and row[nxt] > 0:
                    parent[nxt] = node
                    queue.append(nxt)
        if parent[sink] == -1:
            return flow
        # Bottleneck on the augmenting path.
        add = None
        node = sink
        while node != source:
            prev = parent[node]
            cap = residual[prev][node]
            add = cap if add is None else min(add, cap)
            node = prev
        node = sink
        while node != source:
            prev = parent[node]
            residual[prev][node] -= add
            residual[node][prev] += add
            node = prev
        flow += add


def feasible(pools: list[VoucherPool], demands: list[HourDemand]) -> bool:
    """True iff every demand can be fully covered simultaneously."""
    total = sum(d.hours for d in demands)
    if total == 0:
        return True
    if sum(p.remaining for p in pools) < total:
        return False
    n_pool = len(pools)
    n_dem = len(demands)
    source = 0
    sink = 1 + n_pool + n_dem
    cap = [[0] * (sink + 1) for _ in range(sink + 1)]
    for i, pool in enumerate(pools):
        cap[source][1 + i] = pool.remaining
    for j, demand in enumerate(demands):
        node = 1 + n_pool + j
        cap[node][sink] = demand.hours
        for i, pool in enumerate(pools):
            if pool.remaining > 0 and covers(pool, demand):
                cap[1 + i][node] = demand.hours
    return _max_flow(cap, source, sink) == total


def plan_deduction(
    pools: list[VoucherPool],
    demands: list[HourDemand],
    target: HourDemand,
) -> dict[int, int]:
    """Plan the actual deduction for ``target``'s check-in.

    ``demands`` are the *other* still-active bookings that must remain
    covered after the deduction.  Returns ``{batch_id: hours}`` draining
    earliest-expiring batches first (ties by ascending batch number, then
    registration order), taking from each batch the largest amount that
    keeps ``demands`` feasible.  Raises ``ValueError`` if the target hours
    cannot be covered -- that means the guarantee invariant was broken
    upstream and the check-in must not proceed.
    """
    candidates = sorted(
        (p for p in pools if p.remaining > 0 and covers(p, target)),
        key=lambda p: (p.expires_at, p.batch_no, p.batch_id),
    )
    remaining = {p.batch_id: p.remaining for p in pools}
    plan: dict[int, int] = {}
    need = target.hours

    def others_feasible() -> bool:
        current = [
            replace(p, remaining=remaining[p.batch_id])
            for p in pools
            if remaining[p.batch_id] > 0
        ]
        return feasible(current, demands)

    for pool in candidates:
        if need == 0:
            break
        available = remaining[pool.batch_id]
        cap = min(available, need)
        if cap <= 0:
            continue
        # Feasibility is monotone in the amount taken: find the largest
        # take in [0, cap] that keeps the other bookings covered.
        lo, hi = 0, cap
        while lo < hi:
            mid = (lo + hi + 1) // 2
            remaining[pool.batch_id] = available - mid
            if others_feasible():
                lo = mid
            else:
                hi = mid - 1
        remaining[pool.batch_id] = available - lo
        if lo:
            plan[pool.batch_id] = lo
            need -= lo
    if need:
        raise ValueError("课时保证不足，无法完成签到扣量")
    return plan
