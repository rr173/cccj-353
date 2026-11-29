"""Concurrent check-in and correction must stay explainable.

The service serialises writers with ``BEGIN IMMEDIATE``.  Whichever wins, the
stored audit trail must say which basis was used: a committed check-in freezes
its evidence and the correction reports that it hit a frozen record; a
correction that commits first revokes the code and the check-in is refused.
No interleaving may produce a check-in whose evidence was never evaluated.
"""
from __future__ import annotations

import os
import tempfile
import threading

from fastapi.testclient import TestClient

from app.main import create_app
from conftest import (
    add_gate,
    bootstrap,
    check_in,
    evaluate,
    issue,
    make_session,
    observe,
    ok,
)


def _prepare(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(client, "S1", [("APPROVE", "approve-v1")])
    thank = observe(
        client, "S1", [("THANK", "thank-v1")], completed_at="2026-11-02T10:00:00Z"
    )
    issued = ok(issue(client, sid, "S1"), 201)
    assert evaluate(client, sid, "S1")["outcome"] == "passed"
    return sid, issued["code"], thank["id"]


def _run_race(client, sid, code, thank_id, at):
    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict]] = {}

    def do_check_in():
        barrier.wait()
        response = check_in(client, sid, "S1", code, at=at)
        results["check_in"] = (response.status_code, response.json())

    def do_correction():
        barrier.wait()
        response = client.post(
            f"/observations/{thank_id}/void",
            json={"teacher": "T1", "reason": "并发勘误", "at": at},
        )
        results["correction"] = (response.status_code, response.json())

    threads = [threading.Thread(target=do_check_in), threading.Thread(target=do_correction)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def _assert_consistent(client, sid, code, results):
    check_in_status, check_in_body = results["check_in"]
    correction_status, correction_body = results["correction"]
    assert correction_status == 200
    impact = correction_body["recheck"]["impacts"][0]
    stored_code = ok(client.get(f"/admission-codes/{code}"))
    checkins = ok(client.get(f"/sessions/{sid}/check-ins"))["checkins"]

    if check_in_status == 201:
        # The check-in won the race: it is frozen and the correction says so.
        assert len(checkins) == 1
        assert impact["kind"] == "checkin_frozen"
        assert impact["checkin_id"] == checkins[0]["id"]
        assert stored_code["status"] == "redeemed"
        frozen = checkins[0]["evidence"]
        # Every frozen row carries the evaluation it was committed under.
        evaluation = ok(client.get(f"/evaluations/{checkins[0]['evaluation_id']}"))
        assert evaluation["subject_type"] == "checkin"
        assert evaluation["subject_id"] == checkins[0]["id"]
        frozen_keys = {
            (row["gate_group_id"], row["observation_id"], row["sense_id"], row["form_code"])
            for row in frozen
        }
        evaluation_keys = {
            (row["gate_group_id"], row["observation_id"], row["sense_id"], row["form_code"])
            for row in evaluation["evidence"]
        }
        assert evaluation_keys == frozen_keys
        # The later correction annotates but never rewrites the frozen rows.
        assert any(row["invalidated_at"] for row in frozen)
    else:
        # The correction won: the code is revoked and nothing was frozen.
        assert check_in_status == 422
        assert check_in_body["error"] == "gate_not_satisfied"
        assert checkins == []
        assert stored_code["status"] == "revoked"
        assert impact["kind"] == "admission_code_revalidated"
        assert impact["outcome"] == "revoked"
        goals = ok(client.get("/students/S1/remediation", params={"session_id": sid}))
        assert [t["sense_code"] for t in goals["targets"]] == ["THANK"]


def test_concurrent_checkin_and_correction_at_same_instant():
    for _attempt in range(5):
        directory = tempfile.mkdtemp(prefix="sl-race-")
        with TestClient(
            create_app(os.path.join(directory, "race.sqlite3")),
            raise_server_exceptions=True,
        ) as fresh:
            sid, code, thank_id = _prepare(fresh)
            results = _run_race(fresh, sid, code, thank_id, "2026-12-20T08:55:00Z")
            _assert_consistent(fresh, sid, code, results)


def test_correction_immediately_before_checkin_blocks_entry(client):
    sid, code, thank_id = _prepare(client)
    ok(
        client.post(
            f"/observations/{thank_id}/void",
            json={"teacher": "T1", "reason": "错登", "at": "2026-12-20T08:54:00Z"},
        )
    )
    response = check_in(client, sid, "S1", code, at="2026-12-20T08:55:00Z")
    assert response.status_code == 422
    assert ok(client.get(f"/sessions/{sid}/check-ins"))["checkins"] == []


def test_repeat_concurrent_checkins_freeze_one_row(client):
    sid, code, _ = _prepare(client)
    barrier = threading.Barrier(4)
    statuses: list[int] = []

    def attempt():
        barrier.wait()
        response = check_in(client, sid, "S1", code, at="2026-12-20T08:55:00Z")
        statuses.append(response.status_code)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert statuses == [201, 201, 201, 201]
    checkins = ok(client.get(f"/sessions/{sid}/check-ins"))["checkins"]
    assert len(checkins) == 1
    assert len(checkins[0]["evidence"]) == 2


def test_checkin_without_code_cannot_look_up_plan_as_entry(client):
    sid, _, _ = _prepare(client)
    response = client.post(
        f"/sessions/{sid}/check-ins", json={"student_id": "S1", "at": "2026-12-20T08:55:00Z"}
    )
    assert response.status_code == 409
    assert ok(client.get(f"/sessions/{sid}/check-ins"))["checkins"] == []
