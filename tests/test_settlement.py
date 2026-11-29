"""社区间课时结算：登记、月结、争议、到账与追溯。"""
from __future__ import annotations

import threading

from conftest import issue, observe, ok

# 2026-05 is long over relative to the real clock (2026-11), so it can close.
MAY_START = "2026-05-10T09:00:00Z"
MAY_CHECKIN = "2026-05-10T09:05:00Z"
MAY_DEADLINE = "2026-05-10T10:00:00Z"
JUN_START = "2026-06-10T09:00:00Z"
JUN_CHECKIN = "2026-06-10T09:05:00Z"
JUN_DEADLINE = "2026-06-10T10:00:00Z"
JUL_START = "2026-07-10T09:00:00Z"
JUL_CHECKIN = "2026-07-10T09:05:00Z"
JUL_DEADLINE = "2026-07-10T10:00:00Z"
BEFORE = "2026-04-20T00:00:00Z"


def setup_two_communities(client):
    for code, name in (("C1", "社区一"), ("C2", "社区二")):
        ok(client.post("/communities", json={"code": code, "name": name}), 201)
    for sense in ("APPROVE", "THANK"):
        ok(client.post("/senses", json={"code": sense, "gloss": sense}), 201)
    ok(client.post("/teachers", json={"code": "T1", "name": "老师一"}), 201)
    for community in ("C1", "C2"):
        for sense in ("APPROVE", "THANK"):
            ok(
                client.post(
                    "/norms",
                    json={
                        "community": community,
                        "sense": sense,
                        "accepted_forms": [f"{sense.lower()}-v1"],
                        "effective_from": "2026-01-01T00:00:00Z",
                        "published_at": "2026-01-01T00:00:00Z",
                    },
                ),
                201,
            )
    for code, community in (("W1", "C1"), ("W2", "C2")):
        ok(
            client.post(
                "/workshops",
                json={"code": code, "title": code, "community": community},
            ),
            201,
        )


def session_for(client, community, starts_at, *, hours=1, deadline=None, seats=5):
    workshop = "W1" if community == "C1" else "W2"
    sid = ok(
        client.post("/sessions", json={"workshop": workshop, "starts_at": starts_at}), 201
    )["id"]
    ok(
        client.post(
            f"/sessions/{sid}/gates",
            json={"label": "门槛", "groups": [["APPROVE", "THANK"]]},
        ),
        201,
    )
    ok(
        client.post(
            f"/sessions/{sid}/booking-config",
            json={
                "seats": seats,
                "hours_required": hours,
                "checkin_deadline": deadline or MAY_DEADLINE,
                "at": BEFORE,
            },
        ),
        201,
    )
    return sid


def give(client, batch_no, student, hours, *, communities=(), expires="2027-01-01T00:00:00Z"):
    return client.post(
        "/voucher-batches",
        json={
            "batch_no": batch_no,
            "student_id": student,
            "hours": hours,
            "communities": list(communities),
            "expires_at": expires,
        },
    )


def register(client, batch_no, issuer, price, **extra):
    return client.post(
        f"/voucher-batches/{batch_no}/settlement",
        json={
            "issuer_community": issuer,
            "price_per_hour_fen": price,
            **extra,
        },
    )


def evidence(client, student="S1"):
    observe(client, student, [("APPROVE", "approve-v1")], completed_at="2026-04-01T10:00:00Z")
    observe(
        client,
        student,
        [("THANK", "thank-v1")],
        completed_at="2026-04-02T10:00:00Z",
    )


def attend(client, sid, student, at, code_at="2026-05-01T00:00:00Z"):
    """Book, issue an admission code, check in; return the check-in body."""
    ok(
        client.post(
            "/booking-orders",
            json={"request_id": f"R-{sid}-{student}", "student_id": student,
                  "session_ids": [sid], "at": BEFORE},
        ),
        201,
    )
    code = ok(issue(client, sid, student, at=code_at), 201)["code"]
    return ok(
        client.post(
            f"/sessions/{sid}/check-ins",
            json={"student_id": student, "code": code, "at": at},
        ),
        201,
    )


def close(client, month, **extra):
    return client.post(f"/settlement/months/{month}/close", json=extra)


def statement(client, statement_id):
    return ok(client.get(f"/settlement/statements/{statement_id}"))


def pay(client, ref, payer, payee, amount, **extra):
    return client.post(
        "/settlement/payments",
        json={
            "external_ref": ref,
            "from_community": payer,
            "to_community": payee,
            "amount_fen": amount,
            **extra,
        },
    )


# ------------------------------------------------------------------ 登记


def test_register_issuer_and_price_is_fixed(client):
    setup_two_communities(client)
    ok(give(client, "B-1", "S1", 4), 201)
    got = ok(register(client, "B-1", "C1", 500, registered_by="finance"), 201)
    assert got["issuer_community_id"] == 1
    assert got["price_per_hour_fen"] == 500
    # 登记后固定：重复登记冲突
    assert register(client, "B-1", "C2", 900).status_code == 409
    # 查询
    detail = ok(client.get("/voucher-batches/B-1/settlement"))
    assert detail["issuer_community"] == "C1"
    assert detail["price_per_hour_fen"] == 500
    assert ok(client.get("/batch-settlements"))["batches"][0]["batch_no"] == "B-1"
    # 校验
    assert register(client, "B-MISSING", "C1", 500).status_code == 404
    assert give(client, "B-2", "S1", 1).status_code == 201
    assert register(client, "B-2", "CX", 500).status_code == 404
    assert register(client, "B-2", "C1", 0).status_code == 422
    assert register(client, "B-2", "C1", -1).status_code == 422
    assert client.get("/voucher-batches/B-2/settlement").status_code == 404


def test_legacy_batch_can_be_registered_after_checkin(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-OLD", "S1", 1), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    # 未登记前：实扣待补登记并阻止封账
    pending = ok(client.get("/settlement/deductions"))["deductions"]
    assert pending[0]["settlement_status"] == "pending_registration"
    assert set(pending[0]["missing"]) == {"issuer_community", "price_per_hour_fen"}
    blocked = close(client, "2026-06")
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "settlement_blocked"
    assert blocked.json()["details"]["blockers"][0]["usage_id"] == pending[0]["usage_id"]
    # 旧批次补登记后即可封账
    ok(register(client, "B-OLD", "C1", 300), 201)
    body = ok(close(client, "2026-06"), 201)
    assert body["statements"][0]["net"]["amount_fen"] == 300


# -------------------------------------------------- 计费范围：只算异地实扣


def test_only_cross_community_actual_deductions_create_fees(client):
    setup_two_communities(client)
    evidence(client)
    cross = session_for(client, "C2", MAY_START)
    local = session_for(client, "C1", "2026-05-11T09:00:00Z", deadline="2026-05-11T10:00:00Z")
    ok(give(client, "B-CROSS", "S1", 1), 201)  # 跨社区券，登记发券方 C1
    ok(give(client, "B-LOCAL", "S2", 1), 201)  # 同社区券，登记发券方 C1
    ok(register(client, "B-CROSS", "C1", 500), 201)
    ok(register(client, "B-LOCAL", "C1", 500), 201)
    evidence(client, "S2")
    attend(client, cross, "S1", MAY_CHECKIN)
    attend(client, local, "S2", "2026-05-11T09:05:00Z", code_at="2026-05-01T00:00:00Z")
    # 只预约不签到 → 没有教学费
    ok(give(client, "B-NOSHOW", "S3", 1), 201)
    ok(
        client.post(
            "/booking-orders",
            json={"request_id": "R-noshow", "student_id": "S3",
                  "session_ids": [cross], "at": BEFORE},
        ),
        201,
    )
    rows = ok(client.get("/settlement/deductions"))["deductions"]
    by_batch = {r["batch_no"]: r for r in rows}
    assert by_batch["B-CROSS"]["settlement_status"] == "unsettled"
    assert by_batch["B-CROSS"]["payer_community"] == "C1"
    assert by_batch["B-CROSS"]["payee_community"] == "C2"
    assert by_batch["B-LOCAL"]["settlement_status"] == "no_fee"
    assert "B-NOSHOW" not in by_batch
    body = ok(close(client, "2026-06"), 201)
    nets = [(s["net"]["from_community"], s["net"]["to_community"], s["net"]["amount_fen"]) for s in body["statements"]]
    assert nets == [("C1", "C2", 500)]


def test_two_batches_in_one_session_go_to_their_issuers(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START, hours=2)
    ok(give(client, "B-A", "S1", 1), 201)  # 发券方 C1：异地 1 小时
    ok(give(client, "B-B", "S1", 1), 201)  # 发券方 C2：本地 1 小时
    ok(register(client, "B-A", "C1", 400), 201)
    ok(register(client, "B-B", "C2", 700), 201)
    got = attend(client, sid, "S1", MAY_CHECKIN)
    assert [(u["batch_no"], u["hours"]) for u in got["voucher_usage"]] == [
        ("B-A", 1),
        ("B-B", 1),
    ]
    rows = {
        r["batch_no"]: r
        for r in ok(client.get("/settlement/deductions"))["deductions"]
    }
    assert rows["B-A"]["direction"] == "low_to_high"
    assert rows["B-A"]["target_amount_fen"] == 400
    assert rows["B-B"]["settlement_status"] == "no_fee"
    body = ok(close(client, "2026-06"), 201)
    assert len(body["statements"]) == 1
    line = body["statements"][0]["lines"][0]
    assert line["batch_no"] == "B-A"
    assert line["amount_fen"] == 400
    assert line["checkin_month"] == "2026-05"
    # 可追溯：月结明细 → 扣券记录 → 签到 → 券批次
    assert line["usage_id"] and line["checkin_id"] == got["id"]
    detail = ok(client.get(f"/settlement/deductions/{line['usage_id']}"))
    assert detail["checkin_id"] == got["id"]
    assert detail["statement_lines"][0]["period_month"] == "2026-06"


# ------------------------------------------------------------------ 封账


def test_first_month_and_sequential_month_close(client):
    setup_two_communities(client)
    evidence(client)
    may = session_for(client, "C2", MAY_START)
    jun = session_for(client, "C2", JUN_START, deadline=JUN_DEADLINE)
    ok(give(client, "B-MAY", "S1", 1), 201)
    ok(give(client, "B-JUN", "S2", 1), 201)
    ok(register(client, "B-MAY", "C1", 500), 201)
    ok(register(client, "B-JUN", "C1", 500), 201)
    evidence(client, "S2")
    attend(client, may, "S1", MAY_CHECKIN)
    attend(client, jun, "S2", JUN_CHECKIN)
    # 只能封已经结束的月份
    assert close(client, "2026-12").status_code == 409
    # 首个账月任意选择：选 6 月，5 月的实扣并入首月
    first = ok(close(client, "2026-06"), 201)
    assert first["sequence"] == 1
    assert [l["checkin_month"] for l in first["statements"][0]["lines"]] == [
        "2026-05",
        "2026-06",
    ]
    assert first["statements"][0]["low_to_high_fen"] == 1000
    # 重复封同月 → 取回原单
    again = ok(close(client, "2026-06"), 201)
    assert again["already_closed"] is True
    assert again["statements"] == first["statements"]
    # 依次封账：不能跳月，不能回头
    assert close(client, "2026-08").status_code == 409
    assert close(client, "2026-05").status_code == 409
    ok(close(client, "2026-07"), 201)
    assert close(client, "2026-07").status_code == 201
    assert close(client, "2026-09").status_code == 409
    months = ok(client.get("/settlement/months"))
    assert [m["month"] for m in months["months"]] == ["2026-06", "2026-07"]
    assert months["next_month"] == "2026-08"
    assert ok(client.get("/settlement/months/2026-06"))["statements"] == first["statements"]


def test_late_deduction_enters_next_open_month(client):
    setup_two_communities(client)
    evidence(client)
    may = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    ok(close(client, "2026-06"), 201)  # 先封 6 月：此时还没有实扣
    attend(client, may, "S1", MAY_CHECKIN)  # 5 月的实扣晚入库
    jun = ok(close(client, "2026-07"), 201)
    line = jun["statements"][0]["lines"][0]
    assert line["checkin_month"] == "2026-05"
    assert line["amount_fen"] == 500
    assert jun["statements"][0]["month"] == "2026-07"


def test_zero_net_statement_keeps_detail(client):
    setup_two_communities(client)
    evidence(client)
    c2 = session_for(client, "C2", MAY_START)
    c1 = session_for(client, "C1", "2026-05-11T09:00:00Z", deadline="2026-05-11T10:00:00Z")
    # C1 发券、在 C2 上课 → C1 欠 C2 500
    ok(give(client, "B-A", "S1", 1), 201)
    ok(register(client, "B-A", "C1", 500), 201)
    # C2 发券、在 C1 上课 → C2 欠 C1 500
    ok(give(client, "B-B", "S2", 1), 201)
    ok(register(client, "B-B", "C2", 500), 201)
    evidence(client, "S2")
    attend(client, c2, "S1", MAY_CHECKIN)
    attend(client, c1, "S2", "2026-05-11T09:05:00Z")
    body = ok(close(client, "2026-06"), 201)
    assert len(body["statements"]) == 1
    st = body["statements"][0]
    assert st["low_to_high_fen"] == 500
    assert st["high_to_low_fen"] == 500
    assert st["net"]["direction"] is None
    assert st["net"]["amount_fen"] == 0
    assert len(st["lines"]) == 2
    assert st["outstanding_fen"] == 0


# ------------------------------------------------------------------ 争议


def test_dispute_blocks_new_settlement_until_resolved(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    got = attend(client, sid, "S1", MAY_CHECKIN)
    usage_id = got["voucher_usage"][0]["batch_id"]  # batch id, need usage id
    usage_id = ok(client.get("/settlement/deductions"))["deductions"][0]["usage_id"]

    opened = ok(
        client.post(
            f"/settlement/deductions/{usage_id}/disputes",
            json={"reason": "时长有误", "opened_by": "finance"},
        ),
        201,
    )
    # 同一实扣同时只能有一笔未结争议
    assert (
        client.post(f"/settlement/deductions/{usage_id}/disputes", json={}).status_code
        == 409
    )
    # 未结案：暂缓新增结算，但封账不被阻断
    body = ok(close(client, "2026-06"), 201)
    assert body["statements"] == []
    # 结案可以为 0，但不能超过实扣量
    assert (
        client.post(
            f"/settlement/disputes/{opened['id']}/resolve",
            json={"settled_hours": 2},
        ).status_code
        == 400
    )
    resolved = ok(
        client.post(
            f"/settlement/disputes/{opened['id']}/resolve",
            json={"settled_hours": 0, "resolved_by": "finance", "note": "缺席"},
        )
    )
    assert resolved["status"] == "resolved"
    # 结案后可以再提
    again = client.post(f"/settlement/deductions/{usage_id}/disputes", json={})
    assert again.status_code == 201
    ok(
        client.post(
            f"/settlement/disputes/{again.json()['id']}/resolve",
            json={"settled_hours": 1},
        )
    )
    # 结案只影响中心间教学费：签到、实扣量、券余额、预约照旧
    checkin = ok(client.get(f"/check-ins/{got['id']}"))
    assert checkin["voucher_usage"][0]["hours"] == 1
    voucher = ok(client.get("/students/S1/vouchers"))["batches"][0]
    assert voucher["deducted_hours"] == 1
    order = ok(client.get("/booking-orders/1", params={"at": MAY_CHECKIN}))
    assert order["items"][0]["status"] == "checked_in"
    # 7 月封账结入确认的 1 小时
    jul = ok(close(client, "2026-07"), 201)
    line = jul["statements"][0]["lines"][0]
    assert line["settled_hours"] == 1
    assert line["amount_fen"] == 500
    assert line["checkin_month"] == "2026-05"


def test_correction_after_close_is_signed_delta_and_keeps_history(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    usage_id = ok(client.get("/settlement/deductions"))["deductions"][0]["usage_id"]
    may = ok(close(client, "2026-06"), 201)
    statement_id = may["statements"][0]["statement_id"]
    assert statement(client, statement_id)["net"]["amount_fen"] == 500
    # 已封账后到账
    ok(pay(client, "PAY-1", "C1", "C2", 500, paid_at="2026-07-01T00:00:00Z"), 201)
    # 之后才提出争议并结案为 0
    dispute = ok(
        client.post(f"/settlement/deductions/{usage_id}/disputes", json={}), 201
    )
    ok(
        client.post(
            f"/settlement/disputes/{dispute['id']}/resolve",
            json={"settled_hours": 0},
        )
    )
    jul = ok(close(client, "2026-07"), 201)
    line = jul["statements"][0]["lines"][0]
    assert line["amount_fen"] == -500
    assert line["checkin_month"] == "2026-05"
    # 原单与到账历史不变
    original = statement(client, statement_id)
    assert original["net"]["amount_fen"] == 500
    assert original["paid_fen"] == 500
    assert original["outstanding_fen"] == 0
    assert original["allocations"][0]["external_ref"] == "PAY-1"
    # 更正形成的新单是另一方向的应付款；旧单到账不受影响
    balances = ok(client.get("/settlement/balances"))["pairs"][0]
    assert balances["low_to_high"]["paid_fen"] == 500
    assert balances["low_to_high"]["outstanding_fen"] == 0
    assert balances["high_to_low"]["outstanding_fen"] == 500
    assert balances["net_outstanding"]["direction"] == "high_to_low"
    ok(pay(client, "PAY-2", "C2", "C1", 500), 201)
    assert (
        ok(client.get("/settlement/balances"))["pairs"][0]["net_outstanding"]["amount_fen"]
        == 0
    )
    # 7 月单净额为负 → C2 应向 C1 付 500
    assert jul["statements"][0]["net"]["direction"] == "high_to_low"


# ------------------------------------------------------------------ 到账


def test_payment_fifo_split_and_idempotent(client):
    setup_two_communities(client)
    evidence(client)
    may = session_for(client, "C2", MAY_START)
    jul = session_for(client, "C2", JUL_START, deadline=JUL_DEADLINE)
    ok(give(client, "B-1", "S1", 2), 201)
    ok(register(client, "B-1", "C1", 500), 201)  # 2 小时
    # 一场 1 小时 × 两场 = 2 小时，分属两个账月
    attend(client, may, "S1", MAY_CHECKIN)
    attend(client, jul, "S1", JUL_CHECKIN)
    may_close = ok(close(client, "2026-06"), 201)
    jun_close = ok(close(client, "2026-07"), 201)
    may_id = may_close["statements"][0]["statement_id"]
    jun_id = jun_close["statements"][0]["statement_id"]
    assert may_close["statements"][0]["net"]["amount_fen"] == 500
    assert jun_close["statements"][0]["net"]["amount_fen"] == 500

    # 分次付款 + 一次结清多个账月：先付 1200，按最早尚欠依次抵扣
    first = ok(pay(client, "P-1", "C1", "C2", 700), 201)
    assert [(a["statement_id"], a["amount_fen"]) for a in first["allocations"]] == [
        (may_id, 500),
        (jun_id, 200),
    ]
    # 同号同内容重发 → 返回原分摊
    assert ok(pay(client, "P-1", "C1", "C2", 700), 201) == first
    # 同号不同内容 → 冲突
    assert pay(client, "P-1", "C1", "C2", 800).status_code == 409
    # 超额付款拒绝
    over = pay(client, "P-2", "C1", "C2", 400)
    assert over.status_code == 409
    assert over.json()["error"] == "overpayment"
    assert over.json()["details"]["outstanding_fen"] == 300
    # 结清余款
    second = ok(pay(client, "P-2", "C1", "C2", 300), 201)
    assert second["allocations"][0]["statement_id"] == jun_id
    st = statement(client, jun_id)
    assert st["paid_fen"] == 500
    assert st["outstanding_fen"] == 0
    # 已结清后再付 → 超额
    assert pay(client, "P-3", "C1", "C2", 1).status_code == 409


def test_payment_direction_and_balance(client):
    setup_two_communities(client)
    evidence(client)
    may = session_for(client, "C2", MAY_START)
    jul = session_for(client, "C1", JUL_START, deadline=JUL_DEADLINE)
    ok(give(client, "B-A", "S1", 1), 201)  # C1 发券，C2 上课
    ok(register(client, "B-A", "C1", 800), 201)
    ok(give(client, "B-B", "S2", 1), 201)  # C2 发券，C1 上课
    ok(register(client, "B-B", "C2", 300), 201)
    evidence(client, "S2")
    attend(client, may, "S1", MAY_CHECKIN)
    attend(client, jul, "S2", JUL_CHECKIN)
    may_close = ok(close(client, "2026-06"), 201)
    jun_close = ok(close(client, "2026-07"), 201)
    # 6 月：C1 欠 C2 800；7 月：C2 欠 C1 300（不同账单，两方向不互抵）
    assert may_close["statements"][0]["net"]["amount_fen"] == 800
    assert jun_close["statements"][0]["net"]["amount_fen"] == 300
    assert jun_close["statements"][0]["net"]["direction"] == "high_to_low"
    # 付 C1→C2 800
    ok(pay(client, "PAY-A", "C1", "C2", 800), 201)
    # 另一方向 300 仍在，且不能冲掉旧单到账
    pairs = ok(client.get("/settlement/balances", params={"community": "C1"}))["pairs"]
    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["low_to_high"]["paid_fen"] == 800
    assert pair["low_to_high"]["outstanding_fen"] == 0
    assert pair["high_to_low"]["outstanding_fen"] == 300
    assert pair["net_outstanding"]["direction"] == "high_to_low"
    assert pair["net_outstanding"]["amount_fen"] == 300
    # C2→C1 付 300
    ok(pay(client, "PAY-B", "C2", "C1", 300), 201)
    assert ok(client.get("/settlement/balances"))["pairs"][0]["net_outstanding"]["amount_fen"] == 0
    # 没有付款方向时的错误
    assert pay(client, "PAY-C", "C1", "C1", 1).status_code == 400
    assert pay(client, "PAY-D", "CX", "C1", 1).status_code == 404
    assert pay(client, "PAY-E", "C1", "C2", 0).status_code == 422


def test_payment_cannot_prepay_before_close(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    refused = pay(client, "P-EARLY", "C1", "C2", 500)
    assert refused.status_code == 409
    assert refused.json()["error"] == "overpayment"
    ok(close(client, "2026-06"), 201)
    ok(pay(client, "P-EARLY", "C1", "C2", 500), 201)


# -------------------------------------------------------------- 并发一致


def test_concurrent_close_dispute_payment_is_serialisable(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    usage_id = ok(client.get("/settlement/deductions"))["deductions"][0]["usage_id"]
    dispute = ok(
        client.post(f"/settlement/deductions/{usage_id}/disputes", json={}), 201
    )
    barrier = threading.Barrier(3)
    results: dict[str, int] = {}

    def do_close():
        barrier.wait()
        results["close"] = close(client, "2026-06").status_code

    def do_resolve():
        barrier.wait()
        results["resolve"] = client.post(
            f"/settlement/disputes/{dispute['id']}/resolve",
            json={"settled_hours": 1},
        ).status_code

    def do_pay():
        barrier.wait()
        results["pay"] = pay(client, "P-1", "C1", "C2", 500).status_code

    threads = [
        threading.Thread(target=do_close),
        threading.Thread(target=do_resolve),
        threading.Thread(target=do_pay),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # 与某个串行次序一致：要么封账时争议未结（无单，付款超额），
    # 要么争议先结（有 500 的单，付款成功）。
    assert results["close"] == 201
    assert results["resolve"] == 200
    statements = ok(client.get("/settlement/statements"))["statements"]
    payments = ok(client.get("/settlement/payments"))["payments"]
    if statements:
        assert statements[0]["net"]["amount_fen"] == 500
        assert statements[0]["paid_fen"] + statements[0]["outstanding_fen"] == 500
        if results["pay"] == 201:
            assert statements[0]["paid_fen"] == 500
        else:
            assert results["pay"] == 409
            assert statements[0]["outstanding_fen"] == 500
    else:
        assert results["pay"] == 409
        assert payments == []
    # 争议不再阻断：后续账月能补结
    nxt = ok(close(client, "2026-07"), 201)
    total = sum(s["net"]["amount_fen"] for s in nxt["statements"])
    assert total + sum(s["net"]["amount_fen"] for s in statements) == 500


def test_duplicate_close_does_not_rewrite_after_late_resolution(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    usage_id = ok(client.get("/settlement/deductions"))["deductions"][0]["usage_id"]
    first = ok(close(client, "2026-06"), 201)
    statement_id = first["statements"][0]["statement_id"]
    # 封账后提出并结案为 0
    dispute = ok(
        client.post(f"/settlement/deductions/{usage_id}/disputes", json={}), 201
    )
    ok(
        client.post(
            f"/settlement/disputes/{dispute['id']}/resolve",
            json={"settled_hours": 0},
        )
    )
    # 重复封同月：取回原单，不因日后更正改变原单
    again = ok(close(client, "2026-06"), 201)
    assert again["statements"][0]["statement_id"] == statement_id
    assert statement(client, statement_id)["net"]["amount_fen"] == 500
    assert statement(client, statement_id)["lines"][0]["amount_fen"] == 500
    # 更正进入后续账月
    jul = ok(close(client, "2026-07"), 201)
    assert jul["statements"][0]["lines"][0]["amount_fen"] == -500


def test_unregistered_same_community_deduction_blocks_close(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    # 无法判断发券方是否与授课社区相同 → 必须补登记后才能封账
    preview = ok(client.get("/settlement/months/2026-06/preview"))
    assert preview["blocked"] is True
    blocked = close(client, "2026-06")
    assert blocked.status_code == 409
    assert blocked.json()["details"]["blockers"][0]["batch_no"] == "B-1"
    # 补登记发券方为授课社区本身：不产生教学费，可以封账
    ok(register(client, "B-1", "C2", 500), 201)
    body = ok(close(client, "2026-06"), 201)
    assert body["statements"] == []


def test_payment_does_not_depend_on_paid_at_within_ref(client):
    setup_two_communities(client)
    evidence(client)
    sid = session_for(client, "C2", MAY_START)
    ok(give(client, "B-1", "S1", 1), 201)
    ok(register(client, "B-1", "C1", 500), 201)
    attend(client, sid, "S1", MAY_CHECKIN)
    ok(close(client, "2026-06"), 201)
    first = ok(pay(client, "P-1", "C1", "C2", 200), 201)
    # 同号同内容（含 paid_at）→ 原分摊；paid_at 不同视为不同内容
    assert ok(pay(client, "P-1", "C1", "C2", 200), 201) == first
    assert pay(client, "P-1", "C1", "C2", 200, paid_at="2026-07-02T00:00:00Z").status_code == 409
    # 分次付清剩余
    rest = ok(pay(client, "P-2", "C1", "C2", 300), 201)
    assert rest["allocations"][0]["amount_fen"] == 300


def test_month_format_validation(client):
    setup_two_communities(client)
    assert client.get("/settlement/months/2026-13/preview").status_code == 400
    assert client.get("/settlement/months/2026-6/preview").status_code == 400
    assert close(client, "2026-13").status_code == 400
