"""Admission codes, check-in freezing and revalidation after norm changes."""
from __future__ import annotations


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


def _student_with_valid_evidence(client):
    observe(client, "S1", [("APPROVE", "approve-v1")])
    observe(
        client, "S1", [("THANK", "thank-v1")], completed_at="2026-11-02T10:00:00Z"
    )


def test_plan_view_never_issues_a_code(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    plan = ok(client.get(f"/sessions/{sid}/plan"))
    assert plan["gates"][0]["groups"][0]["senses"] == ["APPROVE", "THANK"]
    assert "note" in plan
    assert client.get("/admission-codes/ADM-NOTHING").status_code == 404


def test_primary_evaluation_does_not_create_a_code(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    evaluate(client, sid, "S1")
    codes = client.get("/students/S1/remediation").json()
    assert codes["targets"] == []


def test_issue_requires_a_full_solution(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(client, "S1", [("APPROVE", "approve-v1")])
    response = issue(client, sid, "S1")
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "gate_not_satisfied"
    assert body["details"]["failed_gates"][0]["groups"][0]["status"] == "no_candidate"
    assert [t["sense_code"] for t in body["details"]["remediation_targets"]] == ["THANK"]
    # The refusal is audited and queryable.
    evaluation = ok(client.get(f"/evaluations/{body['details']['evaluation_id']}"))
    assert evaluation["outcome"] == "failed"


def test_checkin_freezes_exact_evidence(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    code = issue(client, sid, "S1").json()["code"]
    checkin = ok(check_in(client, sid, "S1", code), 201)
    frozen = sorted(
        (row["sense_code"], row["form_code"], row["observation_id"])
        for row in checkin["evidence"]
    )
    assert [row[0] for row in frozen] == ["APPROVE", "THANK"]
    assert checkin["norm_as_of"] == "2026-12-20T09:00:00.000000Z"
    assert checkin["frozen"] is True

    # Repeating the check-in returns the same frozen row.
    again = ok(check_in(client, sid, "S1", code), 201)
    assert again["id"] == checkin["id"]
    assert again["evidence"] == checkin["evidence"]


def test_norm_effective_after_session_does_not_invalidate_checkin(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    code = issue(client, sid, "S1").json()["code"]
    checkin = ok(check_in(client, sid, "S1", code), 201)

    response = ok(
        client.post(
            "/norms",
            json={
                "community": "C1",
                "sense": "APPROVE",
                "accepted_forms": ["approve-v9"],
                "effective_from": "2026-12-25T00:00:00Z",
                "published_at": "2026-11-29T00:00:00Z",
            },
        ),
        201,
    )
    assert response["affected"] == []
    stored = ok(client.get(f"/check-ins/{checkin['id']}"))
    assert [
        (row["sense_code"], row["observation_id"], row["form_code"])
        for row in stored["evidence"]
    ] == [
        (row["sense_code"], row["observation_id"], row["form_code"])
        for row in checkin["evidence"]
    ]
    assert all(row["invalidated_at"] is None for row in stored["evidence"])
    assert stored["norm_as_of"] == "2026-12-20T09:00:00.000000Z"


def test_norm_before_session_revokes_code_without_alternative_evidence(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    code = issue(client, sid, "S1").json()["code"]

    response = ok(
        client.post(
            "/norms",
            json={
                "community": "C1",
                "sense": "APPROVE",
                "accepted_forms": ["approve-v9"],
                "effective_from": "2026-12-01T00:00:00Z",
                "published_at": "2026-11-29T01:00:00Z",
            },
        ),
        201,
    )
    assert [row["session_id"] for row in response["affected"]] == [sid]
    revalidated = response["revalidated"][0]
    assert revalidated["outcome"] == "revoked"
    stored = ok(client.get(f"/admission-codes/{code}"))
    assert stored["status"] == "revoked"
    targets = ok(client.get("/students/S1/remediation", params={"session_id": sid}))
    assert [t["sense_code"] for t in targets["targets"]] == ["APPROVE"]


def test_norm_before_session_keeps_code_with_alternative_evidence(client):
    bootstrap(
        client,
        forms={
            "APPROVE": ["approve-old", "approve-alt"],
            "THANK": ["thank-v1"],
            "HELLO": ["hello-v1"],
        },
    )
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(client, "S1", [("APPROVE", "approve-old")])
    observe(
        client,
        "S1",
        [("APPROVE", "approve-alt")],
        completed_at="2026-11-05T10:00:00Z",
    )
    observe(client, "S1", [("THANK", "thank-v1")], completed_at="2026-11-02T10:00:00Z")
    issued = ok(issue(client, sid, "S1"), 201)
    before = {(row["sense_code"], row["form_code"]) for row in issued["evidence"]}
    assert ("APPROVE", "approve-old") in before

    response = ok(
        client.post(
            "/norms",
            json={
                "community": "C1",
                "sense": "APPROVE",
                "accepted_forms": ["approve-alt"],
                "effective_from": "2026-12-01T00:00:00Z",
                "published_at": "2026-11-29T01:00:00Z",
            },
        ),
        201,
    )
    assert response["revalidated"][0]["outcome"] == "kept"
    stored = ok(client.get(f"/admission-codes/{issued['code']}"))
    assert stored["status"] == "issued"
    after = {(row["sense_code"], row["form_code"]) for row in stored["evidence"]}
    assert ("APPROVE", "approve-alt") in after
    assert ("APPROVE", "approve-old") not in after
    # And the student can still check in.
    assert check_in(client, sid, "S1", issued["code"]).status_code == 201


def test_early_query_judges_expiry_at_scheduled_start(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(
        client,
        "S1",
        [("APPROVE", "approve-v1")],
        completed_at="2026-11-01T10:00:00Z",
        expires_at="2026-12-10T00:00:00Z",
    )
    observe(
        client,
        "S1",
        [("THANK", "thank-v1")],
        completed_at="2026-11-02T10:00:00Z",
        expires_at="2027-01-01T00:00:00Z",
    )
    # Queried now, but the workshop starts later: evidence must be valid then.
    early = evaluate(client, sid, "S1", at="2026-11-29T00:00:00Z")
    assert early["outcome"] == "failed"
    group = early["failed_gates"][0]["groups"][0]
    assert group["status"] == "expired"
    assert early["basis"]["check_at"] == "2026-12-20T09:00:00.000000Z"


def test_caching_norm_effective_after_start_is_ignored_but_still_published(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    response = ok(
        client.post(
            "/norms",
            json={
                "community": "C1",
                "sense": "APPROVE",
                "accepted_forms": ["approve-v9"],
                "effective_from": "2026-12-21T00:00:00Z",
                "published_at": "2026-11-01T00:00:00Z",
            },
        ),
        201,
    )
    assert response["affected"] == []
    assert evaluate(client, sid, "S1")["outcome"] == "passed"


def test_correction_revokes_unredeemed_code_and_writes_goals(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    issued = ok(issue(client, sid, "S1"), 201)
    thank_obs = [
        o
        for o in ok(client.get("/students/S1/observations"))
        if o["candidates"][0]["sense"] == "THANK"
    ][0]

    result = ok(
        client.post(
            f"/observations/{thank_obs['id']}/void",
            json={"teacher": "T1", "reason": "错登", "at": "2026-12-01T00:00:00Z"},
        )
    )
    impact = result["recheck"]["impacts"][0]
    assert impact["kind"] == "admission_code_revalidated"
    assert impact["outcome"] == "revoked"
    assert ok(client.get(f"/admission-codes/{issued['code']}"))["status"] == "revoked"
    checkin = check_in(client, sid, "S1", issued["code"])
    assert checkin.status_code == 422
    assert checkin.json()["error"] == "gate_not_satisfied"
    targets = ok(client.get("/students/S1/remediation", params={"session_id": sid}))
    assert [t["sense_code"] for t in targets["targets"]] == ["THANK"]


def test_correction_cannot_retroactively_change_a_checkin(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    issued = ok(issue(client, sid, "S1"), 201)
    checkin = ok(check_in(client, sid, "S1", issued["code"]), 201)
    thank_obs = [
        o
        for o in ok(client.get("/students/S1/observations"))
        if o["candidates"][0]["sense"] == "THANK"
    ][0]

    result = ok(
        client.post(
            f"/observations/{thank_obs['id']}/void",
            json={"teacher": "T1", "reason": "事后勘误", "at": "2026-12-21T00:00:00Z"},
        )
    )
    impact = result["recheck"]["impacts"][0]
    assert impact["kind"] == "checkin_frozen"
    assert impact["checkin_id"] == checkin["id"]
    stored = ok(client.get(f"/check-ins/{checkin['id']}"))
    # The frozen rows are unchanged; the later void is only annotated.
    assert [
        (row["sense_code"], row["observation_id"], row["form_code"])
        for row in stored["evidence"]
    ] == [
        (row["sense_code"], row["observation_id"], row["form_code"])
        for row in checkin["evidence"]
    ]
    assert any(row["invalidated_at"] for row in stored["evidence"])
    history = ok(client.get(f"/admission-codes/{issued['code']}"))["basis_history"]
    # Issue evaluation, check-in evaluation, and nothing that rewrote it.
    assert [row["subject_type"] for row in history[-1:]] == ["checkin"]


def test_code_evidence_history_explains_the_basis_used(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    _student_with_valid_evidence(client)
    issued = ok(issue(client, sid, "S1"), 201)
    checkin = ok(check_in(client, sid, "S1", issued["code"]), 201)
    stored = ok(client.get(f"/admission-codes/{issued['code']}"))
    history = stored["basis_history"]
    assert [row["subject_type"] for row in history] == ["admission_code", "checkin"]
    assert history[-1]["check_at"] == "2026-12-20T09:00:00.000000Z"
    assert history[-1]["norm_as_of"] == "2026-12-20T09:00:00.000000Z"
    assert stored["status"] == "redeemed"
    evidence = ok(client.get(f"/check-ins/{checkin['id']}"))["evidence"]
    assert {row["observation_id"] for row in evidence} == {
        row["observation_id"] for row in checkin["evidence"]
    }
