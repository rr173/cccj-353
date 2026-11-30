"""教师排班、替班预览/发布、开班确认与签到门槛：接口级测试。"""
from __future__ import annotations

import os
import tempfile
import threading

from fastapi.testclient import TestClient

from app.main import create_app
from conftest import (
    add_gate,
    check_in,
    issue,
    make_session,
    observe,
    ok,
)

BEFORE = "2026-11-29T00:00:00Z"
DAY = "2026-12-20"
START = f"{DAY}T09:00:00Z"
END = f"{DAY}T10:30:00Z"
IN_WINDOW = f"{DAY}T09:05:00Z"
AFTER_END = f"{DAY}T10:30:01Z"


def setup(client):
    for code, name in (("C1", "社区一"), ("C2", "社区二")):
        ok(client.post("/communities", json={"code": code, "name": name}), 201)
    for sense in ("APPROVE", "THANK"):
        ok(client.post("/senses", json={"code": sense, "gloss": sense}), 201)
    for teacher in (("T1", "甲"), ("T2", "乙"), ("T3", "丙")):
        ok(client.post("/teachers", json={"code": teacher[0], "name": teacher[1]}), 201)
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
    ok(client.post("/workshops", json={"code": "W1", "title": "工作坊", "community": "C1"}), 201)
    ok(client.post("/workshops", json={"code": "W2", "title": "工作坊二", "community": "C1"}), 201)


def schedule(
    client,
    teacher,
    *,
    communities=("C1",),
    teach=(f"{DAY}T00:00:00Z", "2027-01-01T00:00:00Z"),
    leave=(),
    qual=(f"{DAY}T00:00:00Z", "2027-01-01T00:00:00Z"),
    at=BEFORE,
):
    body = {
        "qualification_windows": [
            {
                "communities": list(communities),
                "effective_from": qual[0],
                "effective_to": qual[1],
            }
        ],
        "availability_windows": [
            {"starts_at": teach[0], "ends_at": teach[1]}
        ],
        "leave_windows": [
            {"starts_at": start, "ends_at": end, "reason": reason}
            for start, end, reason in leave
        ],
        "at": at,
    }
    return client.put(f"/teachers/{teacher}/schedule", json=body)


def staffed_session(
    client,
    starts_at=START,
    *,
    ends_at=END,
    communities=("C1",),
    teacher_schedules=None,
    gate=True,
    workshop="W1",
):
    sid = ok(
        client.post(
            "/sessions", json={"workshop": workshop, "starts_at": starts_at}
        ),
        201,
    )["id"]
    if gate:
        add_gate(client, sid, [["APPROVE", "THANK"]])
    ok(
        client.post(
            f"/sessions/{sid}/staffing",
            json={
                "ends_at": ends_at,
                "required_communities": list(communities),
                "enabled_by": "admin",
                "at": BEFORE,
            },
        ),
        201,
    )
    for teacher, kwargs in (teacher_schedules or {}).items():
        assert schedule(client, teacher, **kwargs).status_code == 200
    return sid


def preview(client, session_ids, at=BEFORE):
    return client.post(
        "/staffing-batches/preview",
        json={"session_ids": list(session_ids), "at": at},
    )


def confirm(client, preview_id, at=BEFORE, **extra):
    return client.post(
        f"/staffing-batches/previews/{preview_id}/confirm",
        json={"at": at, **extra},
    )


def open_session(client, session_id, teacher, at=START, **extra):
    return client.post(
        f"/sessions/{session_id}/opening",
        json={"teacher": teacher, "at": at, **extra},
    )


def staffing(client, session_id, at=None):
    params = {"at": at} if at else None
    return ok(client.get(f"/sessions/{session_id}/staffing", params=params))


# ----------------------------------------------------------- 启用与安排


def test_enable_staffing_registers_end_and_qualifications(client):
    setup(client)
    sid = make_session(client)
    body = ok(
        client.post(
            f"/sessions/{sid}/staffing",
            json={
                "ends_at": END,
                "required_communities": ["C1", "C2"],
                "enabled_by": "admin",
                "at": BEFORE,
            },
        ),
        201,
    )
    assert body["ends_at"] == f"{DAY}T10:30:00.000000Z"
    assert body["required_communities"] == ["C1", "C2"]
    assert body["status"] == "short_staffed"
    assert staffed_session_enabled(client, sid)
    # 重复启用/开课后再启用 → 409；结束早于开始 → 400；未知社区 → 404。
    assert client.post(
        f"/sessions/{sid}/staffing",
        json={"ends_at": END, "required_communities": ["C1"], "at": BEFORE},
    ).status_code == 409
    assert client.post(
        f"/sessions/{sid}/staffing",
        json={"ends_at": f"{DAY}T08:00:00Z", "at": BEFORE},
    ).status_code == 400
    other = make_session(client, f"{DAY}T11:00:00Z")
    assert client.post(
        f"/sessions/{other}/staffing",
        json={"ends_at": f"{DAY}T12:00:00Z", "required_communities": ["C9"], "at": BEFORE},
    ).status_code == 404
    later = make_session(client, f"{DAY}T12:00:00Z")
    assert client.post(
        f"/sessions/{later}/staffing",
        json={"ends_at": f"{DAY}T13:00:00Z", "at": f"{DAY}T12:00:00Z"},
    ).status_code == 409
    # 未启用排班的场次查询 → 409 staffing_not_enabled
    plain = make_session(client, f"{DAY}T14:00:00Z")
    response = client.get(f"/sessions/{plain}/staffing")
    assert response.status_code == 409
    assert response.json()["error"] == "staffing_not_enabled"


def staffed_session_enabled(client, sid):
    return staffing(client, sid)["staffing_enabled"] is True


def test_teacher_schedule_records_and_staff_update(client):
    setup(client)
    ok(
        schedule(
            client,
            "T1",
            communities=("C1",),
            teach=(f"{DAY}T08:00:00Z", f"{DAY}T12:00:00Z"),
            leave=[(f"{DAY}T10:00:00Z", f"{DAY}T11:00:00Z", "看病")],
        ),
        200,
    )
    view = ok(client.get("/teachers/T1/schedule"))
    assert view["qualification_windows"][0]["communities"] == ["C1"]
    assert len(view["availability_windows"]) == 1
    assert view["leave_windows"][0]["reason"] == "看病"
    # 教师可登记、教务可更新：整体替换只保留新版本，旧版本标记 superseded。
    again = ok(schedule(client, "T1", teach=(f"{DAY}T07:00:00Z", f"{DAY}T13:00:00Z")), 200)
    assert [w["id"] for w in again["availability_windows"]] != [
        w["id"] for w in view["availability_windows"]
    ]
    assert len(again["qualification_windows"]) == 1
    # 单个窗口登记接口
    ok(
        client.post(
            "/teachers/T2/availability-windows",
            json={"starts_at": f"{DAY}T08:00:00Z", "ends_at": f"{DAY}T12:00:00Z"},
        ),
        201,
    )
    ok(
        client.post(
            "/teachers/T2/qualification-windows",
            json={
                "communities": ["C1"],
                "effective_from": f"{DAY}T00:00:00Z",
                "effective_to": "2027-01-01T00:00:00Z",
            },
        ),
        201,
    )
    # 起止颠倒 → 400；未知教师 → 404
    assert client.post(
        "/teachers/T2/leave-windows",
        json={"starts_at": f"{DAY}T10:00:00Z", "ends_at": f"{DAY}T09:00:00Z"},
    ).status_code == 400
    assert client.get("/teachers/TX/schedule").status_code == 404


# --------------------------------------------------------- 状态与资格


def test_session_status_distinguishes_short_staffed_and_openable(client):
    setup(client)
    sid = staffed_session(client, teacher_schedules={"T1": {}})
    state = staffing(client, sid)
    # 有人符合但没有发布排班 → 缺员，附可接任教师。
    assert state["status"] == "short_staffed"
    assert state["reasons"][0]["reason"] == "no_assignment"

    pv = ok(preview(client, [sid]), 201)
    assert pv["sessions"][0]["teacher"] == "T1"
    ok(confirm(client, pv["preview_id"]), 201)
    state = staffing(client, sid)
    assert state["status"] == "openable"
    assert state["teacher"] == "T1"
    assert state["coverage"]["missing_communities"] == []
    assert state["coverage"]["qualification_windows"][0]["covers_community"] == "C1"

    # 之后登记请假，状态转为“已有安排但不能开班”，并说明原因。
    ok(
        client.post(
            "/teachers/T1/leave-windows",
            json={"starts_at": f"{DAY}T09:30:00Z", "ends_at": f"{DAY}T10:00:00Z", "reason": "临时"},
        ),
        201,
    )
    state = staffing(client, sid)
    assert state["status"] == "assigned_not_openable"
    assert any(r["reason"] == "on_leave" for r in state["reasons"])
    # 取消请假（整体替换）后恢复可开班。
    ok(schedule(client, "T1", leave=[]), 200)
    assert staffing(client, sid)["status"] == "openable"


def test_slot_claim_requires_full_session_coverage(client):
    setup(client)
    # T1 的可授课时段只覆盖开场前半小时：不能接整场。
    sid = staffed_session(
        client,
        teacher_schedules={
            "T1": {"teach": (f"{DAY}T08:00:00Z", f"{DAY}T09:30:00Z")},
        },
    )
    state = staffing(client, sid)
    reasons = state["reasons"][0]
    assert any(r["reason"] == "not_teachable" for r in reasons["reasons"])
    pv = ok(preview(client, [sid]), 201)
    assert pv["sessions"][0]["status"] == "short_staffed"
    assert pv["sessions"][0]["teacher"] is None
    assert any(
        r.get("reason") == "not_teachable"
        for r in pv["sessions"][0]["reasons"][0]["reasons"]
    )


def test_qualification_must_cover_every_required_community(client):
    setup(client)
    sid = staffed_session(
        client,
        communities=("C1", "C2"),
        teacher_schedules={"T1": {"communities": ("C1",)}},
    )
    state = staffing(client, sid)
    reasons = state["reasons"][0]["reasons"]
    assert {"reason": "missing_qualification", "communities": ["C2"]} in reasons


# --------------------------------------------------------- 预览与发布


def test_preview_lists_each_session_without_claiming_teachers(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}})
    b = staffed_session(client, f"{DAY}T11:00:00Z", ends_at=f"{DAY}T12:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}})
    pv = ok(preview(client, [a, b]), 201)
    assert [s["session_id"] for s in pv["sessions"]] == [a, b]
    assert [s["status"] for s in pv["sessions"]] == ["assignable", "assignable"]
    assert pv["summary"] == {
        "requested": 2,
        "covered": 2,
        "short_staffed": 0,
        "retained_original": 0,
    }
    # 预览不占用教师：状态仍是缺员。
    for sid in (a, b):
        assert staffing(client, sid)["status"] == "short_staffed"
    # 重新预览同一状态复用同一预览，并可按编号查询。
    again = ok(preview(client, [a, b]), 201)
    assert again["preview_id"] == pv["preview_id"]
    assert ok(client.get(f"/staffing-batches/previews/{pv['preview_id']}")) == pv


def test_preview_prefers_earlier_input_sessions_when_short(client):
    setup(client)
    # 只有一个教师，两场重叠。
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    b = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}}, workshop="W2")
    pv = ok(preview(client, [a, b]), 201)
    assert pv["sessions"][0]["teacher"] == "T1"
    assert pv["sessions"][1]["teacher"] is None
    assert pv["sessions"][1]["reasons"][0]["reason"] == "schedule_conflict"


def test_preview_retains_original_teachers(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}})
    # 先发布 T1 到 a（批次外/批次内的原排班）。
    pv0 = ok(preview(client, [a]), 201)
    ok(confirm(client, pv0["preview_id"]), 201)
    # 新的批次里 a 原教师是 T1；T1 仍符合，保留原教师。
    pv = ok(preview(client, [a]), 201)
    assert pv["sessions"][0]["teacher"] == "T1"
    assert pv["sessions"][0]["retained_original"] is True
    assert pv["summary"]["retained_original"] == 1


def test_outside_batch_schedule_occupies_teacher(client):
    setup(client)
    outside = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                              teacher_schedules={"T1": {}})
    pv0 = ok(preview(client, [outside]), 201)
    ok(confirm(client, pv0["preview_id"]), 201)  # T1 已发布到批次外的场次
    inside = staffed_session(client, f"{DAY}T09:30:00Z", ends_at=f"{DAY}T10:30:00Z",
                             teacher_schedules={"T1": {}})
    pv = ok(preview(client, [inside]), 201)
    assert pv["sessions"][0]["teacher"] is None
    assert pv["sessions"][0]["reasons"][0]["reason"] == "schedule_conflict"
    assert (
        pv["sessions"][0]["reasons"][0]["conflicts"][0]["reason"]
        == "outside_batch_schedule"
    )


def test_batch_may_reassign_its_own_published_schedules(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}})
    b = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}}, workshop="W2")
    pv0 = ok(preview(client, [a, b]), 201)
    ok(confirm(client, pv0["preview_id"]), 201)
    # 批次内一起换人：顺序改成 b 优先，原教师仍各自保留（T1->a、T2->b）
    # 时结果已经最优；保留原教师优先于按输入顺序重排。
    pv = ok(preview(client, [b, a]), 201)
    assert {s["session_id"]: s["teacher"] for s in pv["sessions"]} == {b: "T2", a: "T1"}
    assert pv["summary"]["retained_original"] == 2
    ok(confirm(client, pv["preview_id"]), 201)
    assert staffing(client, b)["teacher"] == "T2"
    assert staffing(client, a)["teacher"] == "T1"


def test_batch_confirm_releases_old_schedule_of_short_staffed_session(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    pv0 = ok(preview(client, [a]), 201)
    ok(confirm(client, pv0["preview_id"]), 201)
    # T1 请假；批次仍包含 a，结果缺员 → 旧排班解除。
    ok(
        client.post(
            "/teachers/T1/leave-windows",
            json={"starts_at": f"{DAY}T09:00:00Z", "ends_at": f"{DAY}T10:00:00Z"},
        ),
        201,
    )
    pv = ok(preview(client, [a]), 201)
    assert pv["sessions"][0]["teacher"] is None
    batch = ok(confirm(client, pv["preview_id"]), 201)
    assert batch["sessions"][0]["teacher"] is None
    assert staffing(client, a)["status"] == "short_staffed"


def test_confirm_publishes_exactly_the_preview_once(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    pv = ok(preview(client, [a]), 201)
    first = ok(confirm(client, pv["preview_id"]), 201)
    again = ok(confirm(client, pv["preview_id"]), 201)
    assert again == first
    assert staffing(client, a)["teacher"] == "T1"
    # 非同批的场次不受影响
    assert ok(client.get(f"/staffing-batches/{first['batch_id']}")) == first


# ------------------------------------------------------- 预览失效


def _preview_and_then_change(client):
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    pv = ok(preview(client, [a]), 201)
    return a, pv


def test_confirm_rejects_if_target_session_started(client):
    setup(client)
    a, pv = _preview_and_then_change(client)
    response = confirm(client, pv["preview_id"], at=f"{DAY}T09:00:00Z")
    assert response.status_code == 409
    assert response.json()["error"] == "preview_stale"
    assert response.json()["details"]["reason"] == "session_started"
    assert staffing(client, a)["status"] == "short_staffed"


def test_confirm_rejects_if_original_schedule_changed(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}})
    pv = ok(preview(client, [a]), 201)
    # 另一个批次先把 a 排给 T2：原排班变了。
    ok(schedule(client, "T1", communities=("C2",)), 200)
    other = ok(preview(client, [a]), 201)
    assert other["sessions"][0]["teacher"] == "T2"
    ok(confirm(client, other["preview_id"]), 201)
    assert staffing(client, a)["teacher"] == "T2"
    response = confirm(client, pv["preview_id"], at=BEFORE)
    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "assignment_changed"


def test_confirm_rejects_if_result_changed(client):
    setup(client)
    a, pv = _preview_and_then_change(client)
    ok(
        client.post(
            "/teachers/T1/leave-windows",
            json={"starts_at": f"{DAY}T09:00:00Z", "ends_at": f"{DAY}T10:00:00Z"},
        ),
        201,
    )
    response = confirm(client, pv["preview_id"])
    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "result_changed"
    assert staffing(client, a)["status"] == "short_staffed"


def test_irrelevant_changes_do_not_invalidate_preview(client):
    setup(client)
    a, pv = _preview_and_then_change(client)
    b = staffed_session(client, f"{DAY}T12:00:00Z", ends_at=f"{DAY}T13:00:00Z",
                        teacher_schedules={"T2": {}})
    # 批次外的场次排班、与本批无关的教师安排都不会改变本批结果。
    other = ok(preview(client, [b]), 201)
    ok(confirm(client, other["preview_id"]), 201)
    ok(schedule(client, "T2", communities=("C2",)), 200)
    ok(confirm(client, pv["preview_id"]), 201)
    assert staffing(client, a)["teacher"] == "T1"


# ------------------------------------------------------- 开班确认


def test_opening_only_from_scheduled_start_and_by_assigned_teacher(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}, "T2": {}})
    pv = ok(preview(client, [a]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    # 开课前 → 409
    early = open_session(client, a, "T1", at=f"{DAY}T08:59:00Z")
    assert early.status_code == 409
    # 非本场排班教师 → 409
    assert open_session(client, a, "T2").status_code == 409
    # 本场教师 → 201，并冻结
    opening = ok(open_session(client, a, "T1"), 201)
    assert opening["teacher"] == "T1"
    assert opening["frozen"] is True
    assert opening["coverage"]["qualification_windows"]
    # 同一教师重试取回原记录
    again = ok(open_session(client, a, "T1"), 201)
    assert again == opening
    assert ok(client.get(f"/sessions/{a}/opening"))["teacher"] == "T1"
    # 其他教师不能再开
    assert open_session(client, a, "T2").status_code == 409


def test_opening_requires_current_qualification_and_no_leave(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    pv = ok(preview(client, [a]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    ok(
        client.post(
            "/teachers/T1/leave-windows",
            json={"starts_at": f"{DAY}T09:00:00Z", "ends_at": f"{DAY}T09:30:00Z"},
        ),
        201,
    )
    response = open_session(client, a, "T1")
    assert response.status_code == 409
    assert response.json()["error"] == "session_cannot_open"
    assert any(r["reason"] == "on_leave" for r in response.json()["details"]["reasons"])


def test_short_staffed_session_cannot_open(client):
    setup(client)
    a = staffed_session(client)  # 没有合格教师
    response = open_session(client, a, "T1")
    assert response.status_code == 409
    assert response.json()["error"] == "session_cannot_open"
    assert response.json()["details"]["reasons"][0]["reason"] == "no_assignment"


def test_opening_after_end_is_refused(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    pv = ok(preview(client, [a]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    response = open_session(client, a, "T1", at=f"{DAY}T10:00:00Z")
    assert response.status_code == 409


def test_opening_freezes_coverage_against_later_changes(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    b = staffed_session(client, f"{DAY}T10:00:00Z", ends_at=f"{DAY}T11:00:00Z",
                        teacher_schedules={"T1": {}})
    pv = ok(preview(client, [a, b]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    opening = ok(open_session(client, a, "T1"), 201)
    # 开班后登记请假与资质变更：不可改写已冻结记录，也不释放 b 的时段。
    ok(
        client.post(
            "/teachers/T1/leave-windows",
            json={"starts_at": f"{DAY}T09:00:00Z", "ends_at": f"{DAY}T11:00:00Z"},
        ),
        201,
    )
    ok(schedule(client, "T1", communities=(), qual=(f"{DAY}T00:00:00Z", f"{DAY}T01:00:00Z")), 200)
    assert staffing(client, a)["status"] == "opened"
    assert staffing(client, a)["coverage"] == opening["coverage"]
    assert ok(open_session(client, a, "T1"), 201) == opening
    # 开班冻结不释放本场余下时段：a 的确认记录仍完整保留覆盖依据。
    stored = ok(client.get(f"/sessions/{a}/opening"))
    assert stored["coverage"] == opening["coverage"]
    assert staffing(client, a)["teacher"] == "T1"


# --------------------------------------------------- 学员签到（沿用流程）


def _evidence(client, student="S1"):
    observe(client, student, [("APPROVE", "approve-v1")])
    observe(
        client,
        student,
        [("THANK", "thank-v1")],
        completed_at="2026-11-02T10:00:00Z",
    )


def test_checkin_waiting_for_opening_consumes_nothing(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    _evidence(client)
    code = ok(issue(client, a, "S1"), 201)["code"]
    # 未确认开班：拒绝签到，但码不消耗、无签到。
    response = check_in(client, a, "S1", code, at=IN_WINDOW)
    assert response.status_code == 409
    assert response.json()["error"] == "session_not_opened"
    assert ok(client.get(f"/admission-codes/{code}"))["status"] == "issued"
    assert ok(client.get(f"/sessions/{a}/check-ins"))["checkins"] == []
    # 发布排班并确认开班后，同一码照常签到。
    pv = ok(preview(client, [a]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    ok(open_session(client, a, "T1"), 201)
    ok(check_in(client, a, "S1", code, at=IN_WINDOW), 201)


def test_checkin_after_opening_normal_conditions_still_apply(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    _evidence(client)
    code = ok(issue(client, a, "S1"), 201)["code"]
    pv = ok(preview(client, [a]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    ok(open_session(client, a, "T1"), 201)
    # 开班后按原流程核对证据：S2 没有证据，拒绝且不停发别人的码。
    s2 = issue(client, a, "S2")
    assert s2.status_code == 422
    assert s2.json()["error"] == "gate_not_satisfied"
    # S1 正常签到。
    first = ok(check_in(client, a, "S1", code, at=IN_WINDOW), 201)
    # 已有签到可照常重放（证据随后被勘误作废也不改写已冻结的签到）。
    observations = ok(client.get("/students/S1/observations"))
    if isinstance(observations, dict):
        observations = observations["observations"]
    observe_id = next(
        o["id"]
        for o in observations
        if o["candidates"] and o["candidates"][0]["sense"] == "THANK"
    )
    impact = ok(
        client.post(
            f"/observations/{observe_id}/void",
            json={"teacher": "T1", "reason": "错登", "at": f"{DAY}T08:00:00Z"},
        )
    )
    assert any(
        entry["kind"] == "checkin_frozen" for entry in impact["recheck"]["impacts"]
    )
    replay = ok(check_in(client, a, "S1", code, at=IN_WINDOW), 201)
    assert replay["id"] == first["id"]
    # 冻结证据不被改写：同样的组/观察/词义/版本，后来的勘误只追加注记。
    def keys(rows):
        return {
            (r["gate_group_id"], r["observation_id"], r["sense_id"], r["form_code"])
            for r in rows
        }

    assert keys(replay["evidence"]) == keys(first["evidence"])


def test_waiting_rejection_does_not_deduct_voucher_hours(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    ok(
        client.post(
            f"/sessions/{a}/booking-config",
            json={
                "seats": 5,
                "hours_required": 1,
                "checkin_deadline": f"{DAY}T10:00:00Z",
                "enabled_by": "admin",
                "at": BEFORE,
            },
        ),
        201,
    )
    ok(
        client.post(
            "/voucher-batches",
            json={
                "batch_no": "B-1",
                "student_id": "S1",
                "hours": 2,
                "communities": [],
                "expires_at": "2027-01-01T00:00:00Z",
            },
        ),
        201,
    )
    ok(
        client.post(
            "/booking-orders",
            json={"request_id": "R-1", "student_id": "S1", "session_ids": [a], "at": BEFORE},
        ),
        201,
    )
    _evidence(client)
    code = ok(issue(client, a, "S1"), 201)["code"]
    response = check_in(client, a, "S1", code, at=IN_WINDOW)
    assert response.status_code == 409
    voucher = ok(client.get("/students/S1/vouchers"))["batches"][0]
    assert voucher["deducted_hours"] == 0
    assert ok(client.get(f"/sessions/{a}/booking-config"))["booked"] == 1


def test_legacy_session_keeps_original_flow(client):
    setup(client)
    plain = make_session(client)
    add_gate(client, plain, [["APPROVE", "THANK"]])
    _evidence(client)
    code = ok(issue(client, plain, "S1"), 201)["code"]
    ok(check_in(client, plain, "S1", code, at="2026-12-20T08:55:00Z"), 201)


# ------------------------------------------------------------- 并发


def test_opening_and_schedule_update_serialise(client):
    setup(client)
    a = staffed_session(client, f"{DAY}T09:00:00Z", ends_at=f"{DAY}T10:00:00Z",
                        teacher_schedules={"T1": {}})
    pv = ok(preview(client, [a]), 201)
    ok(confirm(client, pv["preview_id"]), 201)
    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict]] = {}

    def do_open():
        barrier.wait()
        r = open_session(client, a, "T1", at=IN_WINDOW)
        results["open"] = (r.status_code, r.json())

    def do_leave():
        barrier.wait()
        r = client.post(
            "/teachers/T1/leave-windows",
            json={"starts_at": f"{DAY}T09:00:00Z", "ends_at": f"{DAY}T10:00:00Z"},
        )
        results["leave"] = (r.status_code, r.json())

    threads = [threading.Thread(target=do_open), threading.Thread(target=do_leave)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    opening_status, opening_body = results["open"]
    leave_status, _ = results["leave"]
    assert leave_status == 201
    assert opening_status in (201, 409)
    if opening_status == 409:
        assert opening_body["error"] == "session_cannot_open"
    # 两种串行次序都自洽：要么开班先冻结（leave 后登记），要么请假先到
    # （开班被拒）。
    state = staffing(client, a)
    if state["status"] == "opened":
        assert state["coverage"]
    else:
        assert state["status"] == "assigned_not_openable"
