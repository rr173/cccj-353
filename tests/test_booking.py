"""整单预约、改签与课时券：席位、课时保证、幂等、签到扣量与并发。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from conftest import (
    add_gate,
    bootstrap,
    check_in,
    issue,
    make_session,
    observe,
    ok,
)

START = "2026-12-20T09:00:00Z"
DEADLINE = "2026-12-20T10:00:00Z"
BEFORE = "2026-11-29T00:00:00Z"
IN_WINDOW = "2026-12-20T09:05:00Z"
AFTER_DEADLINE = "2026-12-20T10:00:01Z"


def _deadline_for(starts_at: str) -> str:
    dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00")) + timedelta(hours=1)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def enable(client, session_id, *, seats=5, hours=1, deadline=DEADLINE, at=BEFORE, **extra):
    return client.post(
        f"/sessions/{session_id}/booking-config",
        json={
            "seats": seats,
            "hours_required": hours,
            "checkin_deadline": deadline,
            "at": at,
            **extra,
        },
    )


def enabled_session(client, starts_at=START, *, seats=5, hours=1, deadline=None, gate=True):
    sid = make_session(client, starts_at)
    if gate:
        add_gate(client, sid, [["APPROVE", "THANK"]])
    response = enable(
        client,
        sid,
        seats=seats,
        hours=hours,
        deadline=deadline or _deadline_for(starts_at),
    )
    assert response.status_code == 201, response.text
    return sid


def give(client, batch_no, student_id, hours, communities=(), expires_at="2027-06-01T00:00:00Z"):
    return client.post(
        "/voucher-batches",
        json={
            "batch_no": batch_no,
            "student_id": student_id,
            "hours": hours,
            "communities": list(communities),
            "expires_at": expires_at,
        },
    )


def book(client, student_id, session_ids, request_id, at=BEFORE):
    return client.post(
        "/booking-orders",
        json={
            "request_id": request_id,
            "student_id": student_id,
            "session_ids": list(session_ids),
            "at": at,
        },
    )


def rebook(client, order_id, session_ids, request_id, at="2026-11-30T00:00:00Z"):
    return client.post(
        f"/booking-orders/{order_id}/reschedule",
        json={"request_id": request_id, "session_ids": list(session_ids), "at": at},
    )


def order_items(client, order_id, at=BEFORE):
    return ok(client.get(f"/booking-orders/{order_id}", params={"at": at}))["items"]


def config(client, session_id, at=BEFORE):
    return ok(client.get(f"/sessions/{session_id}/booking-config", params={"at": at}))


def vouchers(client, student_id):
    return {
        b["batch_no"]: b
        for b in ok(client.get(f"/students/{student_id}/vouchers"))["batches"]
    }


def second_community(client):
    ok(client.post("/communities", json={"code": "C2", "name": "社区二"}), 201)
    ok(
        client.post(
            "/workshops", json={"code": "W2", "title": "工作坊二", "community": "C2"}
        ),
        201,
    )


def c2_session(client, starts_at="2026-12-21T09:00:00Z", *, hours=1):
    sid = ok(
        client.post("/sessions", json={"workshop": "W2", "starts_at": starts_at}), 201
    )["id"]
    ok(enable(client, sid, hours=hours, deadline=_deadline_for(starts_at)), 201)
    return sid


def _bookable_pair(client, **kwargs):
    a = enabled_session(client, START, **kwargs)
    b = enabled_session(client, "2026-12-21T09:00:00Z", **kwargs)
    return a, b


def _evidence(client, student="S1", thank_expires_at="2027-01-01T00:00:00Z"):
    observe(client, student, [("APPROVE", "approve-v1")])
    observe(
        client,
        student,
        [("THANK", "thank-v1")],
        completed_at="2026-11-02T10:00:00Z",
        expires_at=thank_expires_at,
    )


def _prepared_booking(client, student="S1", *, seats=5, hours=1, batches=(("B-001", 1),)):
    """Enabled session + evidence + vouchers + booking + admission code."""
    sid = enabled_session(client, START, seats=seats, hours=hours)
    _evidence(client, student)
    for batch_no, batch_hours in batches:
        ok(give(client, batch_no, student, batch_hours), 201)
    ok(book(client, student, [sid], f"R-book-{sid}"), 201)
    code = ok(issue(client, sid, student), 201)["code"]
    return sid, code


# --------------------------------------------------------------- 启用预约


def test_enable_booking_rules(client):
    bootstrap(client)
    sid = make_session(client)
    # 签到截止早于开课 → 请求不合法
    assert enable(client, sid, deadline="2026-12-20T08:00:00Z").status_code == 400
    cfg = ok(enable(client, sid, seats=3, hours=2), 201)
    assert cfg["seats"] == 3
    assert cfg["hours_required"] == 2
    assert cfg["remaining_seats"] == 3
    assert cfg["checkin_deadline"] == "2026-12-20T10:00:00.000000Z"
    # 重复启用 → 409
    assert enable(client, sid).status_code == 409
    # 开课后才启用 → 409
    later = make_session(client, "2026-12-21T09:00:00Z")
    assert (
        enable(
            client,
            later,
            at="2026-12-21T09:00:00Z",
            deadline="2026-12-21T10:00:00Z",
        ).status_code
        == 409
    )
    # 未启用的场次查询配置 → 404
    assert client.get(f"/sessions/{later}/booking-config").status_code == 404


def test_enable_booking_rejected_once_checkins_exist(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _evidence(client)
    code = ok(issue(client, sid, "S1"), 201)["code"]
    # 未启用预约的场次走原流程签到（无窗口限制）
    ok(check_in(client, sid, "S1", code), 201)
    assert enable(client, sid).status_code == 409


# ---------------------------------------------------------------- 课时券


def test_voucher_batch_registration(client):
    bootstrap(client)
    batch = ok(give(client, "B-001", "S1", 4, communities=["C1"]), 201)
    assert batch["remaining_hours"] == 4
    assert batch["cross_community"] is False
    universal = ok(give(client, "B-002", "S1", 2), 201)
    assert universal["cross_community"] is True
    # 批次号重复 → 409；未知社区 → 404；社区重复 → 400；课时非正整数 → 422
    assert give(client, "B-001", "S2", 1).status_code == 409
    assert give(client, "B-003", "S1", 1, communities=["CX"]).status_code == 404
    assert give(client, "B-004", "S1", 1, communities=["C1", "C1"]).status_code == 400
    assert give(client, "B-005", "S1", 0).status_code == 422
    listing = vouchers(client, "S1")
    assert list(listing) == ["B-001", "B-002"]


# --------------------------------------------------------------- 整单预约


def test_create_order_books_multiple_sessions(client):
    bootstrap(client)
    a, b = _bookable_pair(client)
    ok(give(client, "B-001", "S1", 2), 201)
    order = ok(book(client, "S1", [a, b], "R-1"), 201)
    assert [item["status"] for item in order["items"]] == ["booked", "booked"]
    assert {item["session_id"] for item in order["items"]} == {a, b}
    assert config(client, a)["occupied_seats"] == 1
    # 订单查询与创建结果一致
    assert ok(client.get(f"/booking-orders/{order['order_id']}", params={"at": BEFORE})) == order


def test_create_order_validation(client):
    bootstrap(client)
    a = enabled_session(client, START)
    plain = make_session(client, "2026-12-22T09:00:00Z")  # 未启用预约
    ok(give(client, "B-001", "S1", 5), 201)
    assert book(client, "S1", [plain], "R-1").status_code == 400  # 未启用预约
    assert book(client, "S1", [a], "R-2", at=START).status_code == 400  # 已开课
    assert book(client, "S1", [a, a], "R-3").status_code == 400  # 重复场次
    assert book(client, "S1", [], "R-4").status_code == 422  # 空清单
    assert book(client, "S1", [999], "R-5").status_code == 404  # 未知场次


def test_one_active_booking_per_session(client):
    bootstrap(client)
    a = enabled_session(client, START)
    ok(give(client, "B-001", "S1", 5), 201)
    ok(book(client, "S1", [a], "R-1"), 201)
    conflict = book(client, "S1", [a], "R-2")
    assert conflict.status_code == 409
    assert "只能有一个有效预约" in conflict.json()["message"]


def test_seats_insufficient_rolls_back_whole_order(client):
    bootstrap(client)
    a = enabled_session(client, START, seats=1)
    b = enabled_session(client, "2026-12-21T09:00:00Z")
    ok(give(client, "B-001", "S1", 5), 201)
    ok(give(client, "B-002", "S2", 5), 201)
    ok(book(client, "S1", [a], "R-1"), 201)
    # S2 整单 [a, b]：a 席位不足 → 整单失败，b 的席位不被占用
    response = book(client, "S2", [a, b], "R-2")
    assert response.status_code == 409
    assert response.json()["error"] == "seats_insufficient"
    assert config(client, b)["occupied_seats"] == 0
    # 原订单不受影响，S2 改订 b 成功
    ok(book(client, "S2", [b], "R-3"), 201)


def test_hours_insufficient_rolls_back_and_counts_across_orders(client):
    bootstrap(client)
    a, b = _bookable_pair(client)
    ok(give(client, "B-001", "S1", 1), 201)  # 只有 1 课时，两场各需 1
    response = book(client, "S1", [a, b], "R-1")
    assert response.status_code == 409
    assert response.json()["error"] == "hours_insufficient"
    # 全部回滚：两个场的席位都没被占
    for sid in (a, b):
        assert config(client, sid)["occupied_seats"] == 0
    # 单订一场成功；跨订单一起考虑，再订第二场仍不足
    ok(book(client, "S1", [a], "R-2"), 201)
    again = book(client, "S1", [b], "R-3")
    assert again.status_code == 409
    assert again.json()["error"] == "hours_insufficient"


def test_voucher_scope_and_start_validity(client):
    bootstrap(client)
    second_community(client)
    a = enabled_session(client, START)  # C1
    c2 = c2_session(client)  # C2
    # 仅限 C1 的券不能保 C2 的场
    ok(give(client, "B-C1", "S1", 1, communities=["C1"]), 201)
    denied = book(client, "S1", [c2], "R-1")
    assert denied.status_code == 409
    assert denied.json()["error"] == "hours_insufficient"
    # 跨社区券可以
    ok(give(client, "B-ALL", "S1", 1), 201)
    ok(book(client, "S1", [c2], "R-2"), 201)
    # 恰在开课时到期也可用
    ok(give(client, "B-EXACT", "S2", 1, expires_at=START), 201)
    ok(book(client, "S2", [a], "R-3"), 201)
    # 开课前到期不可用
    ok(give(client, "B-EARLY", "S3", 1, expires_at="2026-12-20T08:00:00Z"), 201)
    assert book(client, "S3", [a], "R-4").status_code == 409


def test_joint_payment_and_cross_order_rearrangement(client):
    bootstrap(client)
    second_community(client)
    big = enabled_session(client, START, hours=3)
    ok(give(client, "B-1", "S9", 2), 201)
    ok(give(client, "B-2", "S9", 2), 201)
    # 一场可由多个批次合付
    ok(book(client, "S9", [big], "R-9"), 201)

    a = enabled_session(client, "2026-12-22T09:00:00Z")  # C1，1 课时
    c2 = c2_session(client, "2026-12-23T09:00:00Z")  # C2，1 课时
    ok(give(client, "B-C1", "S1", 1, communities=["C1"]), 201)
    ok(give(client, "B-ALL", "S1", 1), 201)
    # 第一单订 C2 的场：只能用通用券
    ok(book(client, "S1", [c2], "R-1"), 201)
    # 第二单订 C1 的场：系统重排——C1 券保 a，通用券保 c2
    ok(book(client, "S1", [a], "R-2"), 201)
    # 第三单再无足额保证
    third = enabled_session(client, "2026-12-24T09:00:00Z")
    denied = book(client, "S1", [third], "R-3")
    assert denied.status_code == 409
    assert denied.json()["error"] == "hours_insufficient"


# ------------------------------------------------------------------ 幂等


def test_create_order_idempotent_replay(client):
    bootstrap(client)
    a, b = _bookable_pair(client)
    ok(give(client, "B-001", "S1", 2), 201)
    first = ok(book(client, "S1", [a, b], "R-1"), 201)
    replayed = ok(book(client, "S1", [a, b], "R-1"), 201)
    assert replayed == first
    # 不重复预订
    assert config(client, a)["occupied_seats"] == 1
    # 同一请求号不能用于不同内容
    assert book(client, "S1", [a], "R-1").status_code == 409
    assert book(client, "S2", [a, b], "R-1").status_code == 409


def test_reschedule_idempotent_replay(client):
    bootstrap(client)
    a, b = _bookable_pair(client)
    ok(give(client, "B-001", "S1", 1), 201)
    order = ok(book(client, "S1", [a], "R-1"), 201)
    changed = ok(rebook(client, order["order_id"], [b], "R-2"), 200)
    assert ok(rebook(client, order["order_id"], [b], "R-2"), 200) == changed
    statuses = {item["session_id"]: item["status"] for item in changed["items"]}
    assert statuses == {a: "cancelled", b: "booked"}
    # 不重复退订/预订
    assert config(client, b)["occupied_seats"] == 1
    assert rebook(client, order["order_id"], [a], "R-2").status_code == 409


# ------------------------------------------------------------------ 改签


def test_reschedule_replaces_not_started_sessions(client):
    bootstrap(client)
    a = enabled_session(client, START)
    b = enabled_session(client, "2026-12-21T09:00:00Z")
    c = enabled_session(client, "2026-12-22T09:00:00Z")
    d = enabled_session(client, "2026-12-23T09:00:00Z")
    ok(give(client, "B-001", "S1", 3), 201)
    order = ok(book(client, "S1", [a, b, c], "R-1"), 201)
    oid = order["order_id"]
    changed = ok(rebook(client, oid, [b, d], "R-2"), 200)
    statuses = {item["session_id"]: item["status"] for item in changed["items"]}
    assert statuses == {a: "cancelled", b: "booked", c: "cancelled", d: "booked"}
    # 清空清单退掉全部未开课席位
    emptied = ok(rebook(client, oid, [], "R-3"), 200)
    assert {item["status"] for item in emptied["items"]} == {"cancelled"}
    # 课时承诺已释放：同样的三场可以重新整单预约
    ok(book(client, "S1", [a, b, c], "R-4"), 201)


def test_reschedule_keeps_started_sessions(client):
    bootstrap(client)
    a = enabled_session(client, START)  # 12-20 09:00 开课，10:00 截止
    b = enabled_session(client, "2026-12-21T09:00:00Z")
    ok(give(client, "B-001", "S1", 2), 201)
    order = ok(book(client, "S1", [a, b], "R-1"), 201)
    oid = order["order_id"]
    # a 已开课：照旧保留；b 未开课：空清单即退掉
    changed = ok(rebook(client, oid, [], "R-2", at="2026-12-20T09:30:00Z"), 200)
    statuses = {item["session_id"]: item["status"] for item in changed["items"]}
    assert statuses == {a: "booked", b: "cancelled"}
    # 已开课场次不能出现在改签清单里
    assert rebook(client, oid, [a], "R-3", at="2026-12-20T09:30:00Z").status_code == 400


def test_reschedule_failure_preserves_order_seats_and_hours(client):
    bootstrap(client)
    a, b = _bookable_pair(client)
    c = enabled_session(client, "2026-12-22T09:00:00Z")
    ok(give(client, "B-001", "S1", 2), 201)
    order = ok(book(client, "S1", [a, b], "R-1"), 201)
    oid = order["order_id"]
    # 改签成三场需要 3 课时 > 2 → 失败，原订单、席位、课时承诺都保留
    response = rebook(client, oid, [a, b, c], "R-2")
    assert response.status_code == 409
    assert response.json()["error"] == "hours_insufficient"
    assert [i["status"] for i in order_items(client, oid)] == ["booked", "booked"]
    assert config(client, c)["occupied_seats"] == 0
    # 补足课时后 c 可由另一订单订下；改签清单与别的订单的有效预约冲突 → 409
    ok(give(client, "B-002", "S1", 1), 201)
    other = ok(book(client, "S1", [c], "R-9"), 201)
    assert rebook(client, oid, [a, c], "R-3").status_code == 409
    assert [i["status"] for i in order_items(client, other["order_id"])] == ["booked"]


# ------------------------------------------------------------------ 签到


def test_checkin_window_and_booking_required(client):
    bootstrap(client)
    sid = enabled_session(client, START)
    _evidence(client)
    ok(give(client, "B-001", "S1", 1), 201)
    code = ok(issue(client, sid, "S1"), 201)["code"]
    # 开课前不可签到
    assert check_in(client, sid, "S1", code, at="2026-12-20T08:55:00Z").status_code == 409
    # 窗口内但本人无预约 → 409
    assert check_in(client, sid, "S1", code, at=IN_WINDOW).status_code == 409
    ok(book(client, "S1", [sid], "R-1"), 201)
    # 过了签到截止 → 409
    assert check_in(client, sid, "S1", code, at=AFTER_DEADLINE).status_code == 409
    # 截止时刻当日正好可签到
    got = ok(check_in(client, sid, "S1", code, at=DEADLINE), 201)
    assert got["voucher_usage"][0]["batch_no"] == "B-001"


def test_checkin_deducts_once_and_counts_seat(client):
    bootstrap(client)
    sid, code = _prepared_booking(client)
    got = ok(check_in(client, sid, "S1", code, at=IN_WINDOW), 201)
    assert [(u["batch_no"], u["hours"]) for u in got["voucher_usage"]] == [("B-001", 1)]
    batch = vouchers(client, "S1")["B-001"]
    assert batch["deducted_hours"] == 1
    assert batch["remaining_hours"] == 0
    cfg = config(client, sid)
    assert cfg["checked_in"] == 1
    assert cfg["occupied_seats"] == 1  # 成功签到占用的席位计入该场人数
    # 签到重试不再扣
    again = ok(check_in(client, sid, "S1", code, at=IN_WINDOW), 201)
    assert again["id"] == got["id"]
    assert vouchers(client, "S1")["B-001"]["deducted_hours"] == 1
    # 订单查询：该场已签到并带扣券明细
    item = order_items(client, 1, at=IN_WINDOW)[0]
    assert item["status"] == "checked_in"
    assert item["checkin_id"] == got["id"]
    assert [(d["batch_no"], d["hours"]) for d in item["deductions"]] == [("B-001", 1)]


def test_checkin_deducts_earliest_expiry_then_batch_number(client):
    bootstrap(client)
    sid = enabled_session(client, START, hours=3)
    _evidence(client)
    ok(give(client, "B-LATE", "S1", 2, expires_at="2027-01-01T00:00:00Z"), 201)
    ok(give(client, "B-002", "S1", 2, expires_at="2026-12-25T00:00:00Z"), 201)
    ok(give(client, "B-001", "S1", 2, expires_at="2026-12-25T00:00:00Z"), 201)
    ok(book(client, "S1", [sid], "R-1"), 201)
    code = ok(issue(client, sid, "S1"), 201)["code"]
    got = ok(check_in(client, sid, "S1", code, at=IN_WINDOW), 201)
    # 需 3 课时：先扣最早到期的 B-001（2 课时），同时刻按批次号升序再扣 B-002（1 课时）
    assert [(u["batch_no"], u["hours"]) for u in got["voucher_usage"]] == [
        ("B-001", 2),
        ("B-002", 1),
    ]


def test_checkin_deduction_preserves_other_bookings(client):
    bootstrap(client)
    second_community(client)
    a = enabled_session(client, START)  # C1
    c2 = c2_session(client)  # C2，只能靠通用券
    _evidence(client)
    # B-UNI 通用且更早到期；B-C1 仅限 C1、更晚到期
    ok(give(client, "B-UNI", "S1", 1, expires_at="2026-12-22T00:00:00Z"), 201)
    ok(give(client, "B-C1", "S1", 1, communities=["C1"], expires_at="2026-12-25T00:00:00Z"), 201)
    ok(book(client, "S1", [a, c2], "R-1"), 201)
    code = ok(issue(client, a, "S1"), 201)["code"]
    got = ok(check_in(client, a, "S1", code, at=IN_WINDOW), 201)
    # B-UNI 虽然更早到期，但它是 c2 预约的唯一保证 → 本场只能扣 B-C1
    assert [(u["batch_no"], u["hours"]) for u in got["voucher_usage"]] == [("B-C1", 1)]
    batches = vouchers(client, "S1")
    assert batches["B-UNI"]["remaining_hours"] == 1
    assert batches["B-C1"]["remaining_hours"] == 0


def test_failed_checkin_keeps_booking_code_and_hours(client):
    bootstrap(client)
    sid = enabled_session(client, START)
    # THANK 证据恰在开课时到期：开课前签发有效，窗口内重核已过期
    _evidence(client, thank_expires_at="2026-12-20T09:00:00Z")
    ok(give(client, "B-001", "S1", 1), 201)
    ok(book(client, "S1", [sid], "R-1"), 201)
    code = ok(issue(client, sid, "S1"), 201)["code"]

    response = check_in(client, sid, "S1", code, at=IN_WINDOW)
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "gate_not_satisfied"
    assert body["details"]["booking_kept"] is True
    assert body["details"]["admission_code_status"] == "issued"
    # 按原流程记录拒绝：评估可查、补练目标已写
    evaluation = ok(client.get(f"/evaluations/{body['details']['evaluation_id']}"))
    assert evaluation["outcome"] == "failed"
    goals = ok(client.get("/students/S1/remediation", params={"session_id": sid}))
    assert [t["sense_code"] for t in goals["targets"]] == ["THANK"]
    # 预约保留、课时不扣、码不停发
    assert order_items(client, 1, at=IN_WINDOW)[0]["status"] == "booked"
    assert vouchers(client, "S1")["B-001"]["deducted_hours"] == 0
    assert ok(client.get(f"/admission-codes/{code}"))["status"] == "issued"
    # 补测合格证据后，截止前凭同一入课码再试成功并扣课时
    observe(
        client,
        "S1",
        [("THANK", "thank-v1")],
        completed_at="2026-12-20T09:06:00Z",
    )
    got = ok(check_in(client, sid, "S1", code, at="2026-12-20T09:10:00Z"), 201)
    assert [(u["batch_no"], u["hours"]) for u in got["voucher_usage"]] == [("B-001", 1)]


def test_expired_booking_releases_seat_and_hours(client):
    bootstrap(client)
    a = enabled_session(client, START, seats=1)
    b = enabled_session(client, "2026-12-21T09:00:00Z")
    ok(give(client, "B-001", "S1", 1), 201)
    order = ok(book(client, "S1", [a], "R-1"), 201)
    # 截止过后未签到：预约结束，课时与席位都释放，可再订新场
    ok(book(client, "S1", [b], "R-2", at=AFTER_DEADLINE), 201)
    assert order_items(client, order["order_id"], at=AFTER_DEADLINE)[0]["status"] == "expired"
    cfg = ok(client.get(f"/sessions/{a}/booking-config", params={"at": AFTER_DEADLINE}))
    assert cfg["occupied_seats"] == 0


# ------------------------------------------------------------------ 并发


def test_concurrent_booking_competes_for_last_seat(client):
    bootstrap(client)
    a = enabled_session(client, START, seats=1)
    ok(give(client, "B-001", "S1", 1), 201)
    ok(give(client, "B-002", "S2", 1), 201)
    barrier = threading.Barrier(2)
    results: dict[str, int] = {}

    def attempt(student, request_id):
        barrier.wait()
        results[student] = book(client, student, [a], request_id).status_code

    threads = [
        threading.Thread(target=attempt, args=("S1", "R-1")),
        threading.Thread(target=attempt, args=("S2", "R-2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results.values()) == [201, 409]
    assert config(client, a)["occupied_seats"] == 1


def test_concurrent_checkins_deduct_exactly_once(client):
    bootstrap(client)
    sid, code = _prepared_booking(client, batches=(("B-001", 2),))
    barrier = threading.Barrier(4)
    statuses: list[int] = []

    def attempt():
        barrier.wait()
        statuses.append(check_in(client, sid, "S1", code, at=IN_WINDOW).status_code)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert statuses == [201, 201, 201, 201]
    assert len(ok(client.get(f"/sessions/{sid}/check-ins"))["checkins"]) == 1
    assert vouchers(client, "S1")["B-001"]["deducted_hours"] == 1


def test_concurrent_reschedule_and_checkin_stay_consistent(client):
    bootstrap(client)
    a = enabled_session(client, START)
    b = enabled_session(client, "2026-12-21T09:00:00Z")
    _evidence(client)
    ok(give(client, "B-001", "S1", 2), 201)  # 2 课时：a 签到实扣 1，b 预约保证 1
    order = ok(book(client, "S1", [a], "R-1"), 201)
    code = ok(issue(client, a, "S1"), 201)["code"]
    barrier = threading.Barrier(2)
    results: dict[str, int] = {}

    def do_checkin():
        barrier.wait()
        results["checkin"] = check_in(client, a, "S1", code, at=IN_WINDOW).status_code

    def do_reschedule():
        barrier.wait()
        # 把 a 换成 b；若签到先成功，a 已开课照旧，改签只影响未开课场次
        results["reschedule"] = rebook(
            client, order["order_id"], [b], "R-2", at="2026-12-20T09:06:00Z"
        ).status_code

    threads = [threading.Thread(target=do_checkin), threading.Thread(target=do_reschedule)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results["checkin"] == 201
    assert results["reschedule"] == 200
    items = {i["session_id"]: i["status"] for i in order_items(client, order["order_id"], at="2026-12-20T09:06:00Z")}
    # 已开课的 a 照旧（已签到），b 新增预约；课时只实扣一次
    assert items[a] == "checked_in"
    assert items[b] == "booked"
    assert vouchers(client, "S1")["B-001"]["deducted_hours"] == 1


# ------------------------------------------------------- 数据库升级兼容


def test_database_created_by_old_version_keeps_working():
    directory = tempfile.mkdtemp(prefix="sl-olddb-")
    path = os.path.join(directory, "db.sqlite3")
    with TestClient(create_app(path), raise_server_exceptions=True) as client:
        bootstrap(client)
        sid = make_session(client)
        add_gate(client, sid, [["APPROVE", "THANK"]])
        _evidence(client)
        code = ok(issue(client, sid, "S1"), 201)["code"]
        ok(check_in(client, sid, "S1", code), 201)

    # 模拟旧版本库：删掉本次新增的表，保留原有数据
    conn = sqlite3.connect(path)
    for table in [
        "session_booking_configs",
        "voucher_batches",
        "booking_orders",
        "bookings",
        "booking_requests",
        "checkin_voucher_usage",
    ]:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.commit()
    conn.close()

    with TestClient(create_app(path), raise_server_exceptions=True) as client:
        # 旧数据仍在
        assert len(ok(client.get(f"/sessions/{sid}/check-ins"))["checkins"]) == 1
        # 新表自动重建，新功能可用
        new_session = make_session(client, "2026-12-21T09:00:00Z")
        ok(enable(client, new_session, deadline="2026-12-21T10:00:00Z"), 201)
        ok(give(client, "B-001", "S2", 1), 201)
        order = ok(book(client, "S2", [new_session], "R-1"), 201)
        assert order["items"][0]["status"] == "booked"
