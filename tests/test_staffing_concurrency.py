"""教师安排更新、排班发布与开班确认的真实并发：结果须与某个串行次序一致。

SQLite 写事务用 ``BEGIN IMMEDIATE`` + ``busy_timeout`` 串行化。无论谁先提交，
都必须能用一个串行次序解释：

* 开班确认先提交 → 冻结记录成立；随后登记的请假/资质变更只影响后续，
  不改写冻结记录，也不释放该教师本场余下时段；
* 请假先提交 → 开班确认按当前资格拒绝（``session_cannot_open``），排班保留；
* 发布先提交 → 另一批预览因原排班/结果不同而整批拒绝（``preview_stale``）。
"""
from __future__ import annotations

import os
import tempfile
import threading

from fastapi.testclient import TestClient

from app.main import create_app

BEFORE = "2026-11-29T00:00:00Z"
DAY = "2026-12-20"
START = f"{DAY}T09:00:00Z"
END = f"{DAY}T10:00:00Z"
IN_WINDOW = f"{DAY}T09:05:00Z"


def _setup(client):
    for code in ("C1",):
        client.post("/communities", json={"code": code, "name": code})
    for code in ("T1", "T2"):
        client.post("/teachers", json={"code": code, "name": code})
    client.post("/workshops", json={"code": "W1", "title": "w", "community": "C1"})
    client.post("/workshops", json={"code": "W2", "title": "w2", "community": "C1"})
    body = {
        "qualification_windows": [
            {
                "communities": ["C1"],
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": "2027-01-01T00:00:00Z",
            }
        ],
        "availability_windows": [
            {"starts_at": "2026-01-01T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z"}
        ],
        "leave_windows": [],
        "at": BEFORE,
    }
    for teacher in ("T1", "T2"):
        client.put(f"/teachers/{teacher}/schedule", json=body)


def _session(client, workshop="W1"):
    sid = client.post(
        "/sessions", json={"workshop": workshop, "starts_at": START}
    ).json()["id"]
    client.post(
        f"/sessions/{sid}/staffing",
        json={
            "ends_at": END,
            "required_communities": ["C1"],
            "enabled_by": "admin",
            "at": BEFORE,
        },
    )
    return sid


def _published(client, sid):
    pv = client.post(
        "/staffing-batches/preview", json={"session_ids": [sid], "at": BEFORE}
    ).json()
    response = client.post(
        f"/staffing-batches/previews/{pv['preview_id']}/confirm",
        json={"at": BEFORE},
    )
    assert response.status_code == 201, response.text
    return pv, response.json()


def _race(left, right):
    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict]] = {}

    def run(name, action):
        barrier.wait()
        response = action()
        results[name] = (response.status_code, response.json())

    threads = [
        threading.Thread(target=run, args=("left", left)),
        threading.Thread(target=run, args=("right", right)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_opening_versus_leave_is_serialisable():
    for _attempt in range(5):
        directory = tempfile.mkdtemp(prefix="sl-staff-race-")
        with TestClient(
            create_app(os.path.join(directory, "race.sqlite3")),
            raise_server_exceptions=True,
        ) as fresh:
            _setup(fresh)
            sid = _session(fresh)
            _published(fresh, sid)
            results = _race(
                lambda: fresh.post(
                    f"/sessions/{sid}/opening",
                    json={"teacher": "T1", "at": IN_WINDOW},
                ),
                lambda: fresh.post(
                    "/teachers/T1/leave-windows",
                    json={"starts_at": START, "ends_at": END},
                ),
            )
            opening_status, opening_body = results["left"]
            leave_status, _ = results["right"]
            assert leave_status == 201
            if opening_status == 201:
                # Opening committed first: frozen, and the later leave does not
                # rewrite it.
                state = fresh.get(f"/sessions/{sid}/staffing").json()
                assert state["status"] == "opened"
                opening = fresh.get(f"/sessions/{sid}/opening").json()
                assert opening["teacher"] == "T1"
                assert opening["frozen"] is True
                assert opening["coverage"]["leave_windows"] == []
            else:
                # Leave committed first: opening is refused with the reason.
                assert opening_status == 409
                assert opening_body["error"] == "session_cannot_open"
                assert any(
                    r["reason"] == "on_leave"
                    for r in opening_body["details"]["reasons"]
                )
                state = fresh.get(f"/sessions/{sid}/staffing").json()
                assert state["status"] == "assigned_not_openable"


def test_publish_versus_schedule_change_is_serialisable():
    for _attempt in range(5):
        directory = tempfile.mkdtemp(prefix="sl-staff-race2-")
        with TestClient(
            create_app(os.path.join(directory, "race.sqlite3")),
            raise_server_exceptions=True,
        ) as fresh:
            _setup(fresh)
            sid = _session(fresh)
            pv = fresh.post(
                "/staffing-batches/preview", json={"session_ids": [sid], "at": BEFORE}
            ).json()
            assert pv["sessions"][0]["teacher"] == "T1"
            results = _race(
                lambda: fresh.post(
                    f"/staffing-batches/previews/{pv['preview_id']}/confirm",
                    json={"at": BEFORE},
                ),
                lambda: fresh.put(
                    "/teachers/T1/schedule",
                    json={
                        "qualification_windows": [],
                        "availability_windows": [
                            {
                                "starts_at": "2026-01-01T00:00:00Z",
                                "ends_at": "2027-01-01T00:00:00Z",
                            }
                        ],
                        "leave_windows": [],
                        "at": BEFORE,
                    },
                ),
            )
            publish_status, publish_body = results["left"]
            change_status, _ = results["right"]
            assert change_status == 200
            state = fresh.get(f"/sessions/{sid}/staffing").json()
            if publish_status == 201:
                # Publish committed first: T1 has the plan; the later
                # qualification change makes it "assigned but not openable".
                assert state["teacher"] == "T1"
                assert state["status"] == "assigned_not_openable"
                assert any(
                    r["reason"] == "missing_qualification"
                    for r in state["reasons"]
                )
            else:
                # The change committed first: the recomputed result differs,
                # so the whole batch is refused and nothing is published.
                assert publish_status == 409
                assert publish_body["error"] == "preview_stale"
                assert state["status"] == "short_staffed"


def test_two_batches_publishing_same_session_keep_one_plan():
    for _attempt in range(5):
        directory = tempfile.mkdtemp(prefix="sl-staff-race3-")
        with TestClient(
            create_app(os.path.join(directory, "race.sqlite3")),
            raise_server_exceptions=True,
        ) as fresh:
            _setup(fresh)
            a = _session(fresh, "W1")
            b = _session(fresh, "W2")
            # Both previews see no published plan.
            pa = fresh.post(
                "/staffing-batches/preview", json={"session_ids": [a], "at": BEFORE}
            ).json()
            pb = fresh.post(
                "/staffing-batches/preview", json={"session_ids": [b], "at": BEFORE}
            ).json()
            results = _race(
                lambda: fresh.post(
                    f"/staffing-batches/previews/{pa['preview_id']}/confirm",
                    json={"at": BEFORE},
                ),
                lambda: fresh.post(
                    f"/staffing-batches/previews/{pb['preview_id']}/confirm",
                    json={"at": BEFORE},
                ),
            )
            statuses = sorted(status for status, _ in results.values())
            # Both may succeed: they are different sessions, T1 can only be in
            # one place at a time, so the second sees the first's published
            # schedule and must refuse (or succeed if the solver chose T2).
            assert 201 in statuses
            for sid in (a, b):
                state = fresh.get(f"/sessions/{sid}/staffing").json()
                assert state["status"] in (
                    "openable",
                    "short_staffed",
                    "assigned_not_openable",
                )
            # A teacher is never published to two overlapping sessions.
            teachers = []
            for sid in (a, b):
                state = fresh.get(f"/sessions/{sid}/staffing").json()
                if state["teacher"] is not None:
                    teachers.append(state["teacher"])
            assert len(teachers) == len(set(teachers))
