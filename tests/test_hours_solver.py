"""课时保证求解器（纯函数）：适用范围、可行性最大流、签到扣量规划。"""
from __future__ import annotations

import pytest

from app.hours import HourDemand, VoucherPool, covers, feasible, plan_deduction

C1, C2 = 1, 2


def pool(batch_id, *, no=None, communities=(), expires="2027-01-01T00:00:00Z", remaining):
    return VoucherPool(
        batch_id=batch_id,
        batch_no=no or f"B-{batch_id:03d}",
        community_ids=frozenset(communities),
        expires_at=expires,
        remaining=remaining,
    )


def demand(booking_id, *, community=C1, starts="2026-12-20T09:00:00Z", hours):
    return HourDemand(
        booking_id=booking_id, community_id=community, starts_at=starts, hours=hours
    )


def test_covers_rules():
    universal = pool(1, remaining=1)
    restricted = pool(2, communities={C1}, remaining=1)
    d1 = demand(1, community=C1, hours=1)
    d2 = demand(2, community=C2, hours=1)
    assert covers(universal, d1) and covers(universal, d2)
    assert covers(restricted, d1) and not covers(restricted, d2)
    # 恰在开课时到期也可用；早一刻到期不可用
    exact = pool(3, expires="2026-12-20T09:00:00Z", remaining=1)
    early = pool(4, expires="2026-12-20T08:59:59Z", remaining=1)
    assert covers(exact, d1)
    assert not covers(early, d1)


def test_feasible_joint_payment_and_total_shortfall():
    pools = [pool(1, remaining=2), pool(2, remaining=2)]
    assert feasible(pools, [demand(1, hours=3)])  # 多批合付一场
    assert not feasible(pools, [demand(1, hours=5)])
    assert feasible([], [])
    assert not feasible([], [demand(1, hours=1)])


def test_feasible_respects_community_constraints():
    pools = [pool(1, communities={C1}, remaining=1), pool(2, remaining=1)]
    # C2 的场只能用通用券；两场一起仍可行（通用券给 C2，C1 券给 C1）
    assert feasible(pools, [demand(1, community=C2, hours=1)])
    assert feasible(pools, [demand(1, community=C1, hours=1), demand(2, community=C2, hours=1)])
    # 两张 C1 券保不了一个 C2 的场
    only_c1 = [pool(1, communities={C1}, remaining=1), pool(2, communities={C1}, remaining=1)]
    assert not feasible(only_c1, [demand(1, community=C2, hours=1)])


def test_plan_deduction_earliest_expiry_then_batch_no():
    pools = [
        pool(1, no="B-010", expires="2026-12-25T00:00:00Z", remaining=2),
        pool(2, no="B-002", expires="2026-12-25T00:00:00Z", remaining=2),
        pool(3, no="B-001", expires="2027-01-01T00:00:00Z", remaining=2),
    ]
    plan = plan_deduction(pools, [], demand(9, hours=3))
    # 同一到期时刻按批次编号升序：B-002 先于 B-010
    assert plan == {2: 2, 1: 1}


def test_plan_deduction_skips_batch_needed_by_other_booking():
    pools = [
        pool(1, no="B-UNI", expires="2026-12-22T00:00:00Z", remaining=1),
        pool(2, no="B-C1", communities={C1}, expires="2026-12-25T00:00:00Z", remaining=1),
    ]
    other = demand(2, community=C2, starts="2026-12-21T09:00:00Z", hours=1)
    target = demand(1, community=C1, hours=1)
    # B-UNI 更早到期，但它是另一笔 C2 预约的唯一保证 → 只能扣 B-C1
    assert plan_deduction(pools, [other], target) == {2: 1}
    # 没有其他预约时则按最早到期扣 B-UNI
    assert plan_deduction(pools, [], target) == {1: 1}


def test_plan_deduction_raises_when_guarantee_broken():
    with pytest.raises(ValueError):
        plan_deduction([pool(1, remaining=1)], [], demand(1, hours=2))
