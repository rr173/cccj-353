"""Gate shape, community form norms and the evidence-sharing solver."""
from __future__ import annotations

from conftest import add_gate, bootstrap, evaluate, make_session, observe, ok


def test_any_one_group_suffices_but_all_senses_in_a_group_are_required(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"], ["HELLO"]])

    # Only THANK: group 1 incomplete, group 2 incomplete.
    observe(client, "S1", [("THANK", "thank-v1")])
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "failed"
    assert {g["status"] for g in result["failed_gates"][0]["groups"]} == {"no_candidate"}

    # HELLO alone satisfies the second group.
    observe(client, "S2", [("HELLO", "hello-v1")])
    result = evaluate(client, sid, "S2")
    assert result["outcome"] == "passed"
    assert [row["sense_code"] for row in result["evidence"]] == ["HELLO"]


def test_community_rejects_a_form_for_this_session(client):
    bootstrap(
        client,
        forms={
            "APPROVE": ["approve-old"],
            "THANK": ["thank-v1"],
            "HELLO": ["hello-v1"],
        },
    )
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(
        client,
        "S1",
        [("APPROVE", "approve-v2"), ("THANK", "thank-v1")],
        completed_at="2026-11-01T10:00:00Z",
    )
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "failed"
    group = result["failed_gates"][0]["groups"][0]
    assert group["status"] == "form_not_accepted"
    assert group["produced_only_in_rejected_forms"] == {"APPROVE": ["approve-v2"]}
    assert result["remediation_targets"][0]["accepted_forms"] == ["approve-old"]


def test_same_round_cannot_cover_two_senses_of_one_group(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    round_one = observe(
        client, "S1", [("APPROVE", "approve-v1"), ("THANK", "thank-v1")]
    )
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "failed"
    group = result["failed_gates"][0]["groups"][0]
    assert group["shared_evidence_conflicts"][0]["observation_ids"] == [round_one["id"]]
    assert set(group["conflicting_senses"]) == {"APPROVE", "THANK"}
    assert group["status"] == "shared_evidence"

    # A second round for THANK resolves it.
    observe(
        client,
        "S1",
        [("THANK", "thank-v1")],
        completed_at="2026-11-02T10:00:00Z",
        kind="recording",
    )
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "passed"
    assert len({row["observation_id"] for row in result["evidence"]}) == 2


def test_teacher_can_add_other_possible_senses_to_same_round(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    round_one = observe(client, "S1", [("APPROVE", "approve-v1")])
    assert evaluate(client, sid, "S1")["outcome"] == "failed"

    # Teacher adds another possible sense to that same round, then registers a
    # distinct round for it; the solver must pick the independent set.
    ok(
        client.post(
            f"/observations/{round_one['id']}/candidates",
            json={"teacher": "T1", "sense": "THANK", "form": "thank-v1"},
        ),
        201,
    )
    observe(
        client,
        "S1",
        [("THANK", "thank-v1")],
        completed_at="2026-11-03T10:00:00Z",
        kind="recording",
    )
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "passed"
    picked = {row["sense_code"]: row["observation_id"] for row in result["evidence"]}
    assert picked["APPROVE"] == round_one["id"]
    assert picked["THANK"] != round_one["id"]


def test_evidence_shared_across_gates_is_allowed(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE"]], label="g1")
    add_gate(client, sid, [["APPROVE", "THANK"]], label="g2")
    observe(client, "S1", [("APPROVE", "approve-v1")])
    observe(
        client,
        "S1",
        [("THANK", "thank-v1")],
        completed_at="2026-11-02T10:00:00Z",
    )
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "passed"


def test_expired_evidence_is_reported_separately(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(
        client,
        "S1",
        [("APPROVE", "approve-v1")],
        completed_at="2026-01-01T10:00:00Z",
        expires_at="2026-02-01T10:00:00Z",
    )
    observe(client, "S1", [("THANK", "thank-v1")])
    result = evaluate(client, sid, "S1")
    group = result["failed_gates"][0]["groups"][0]
    assert group["status"] == "expired"
    assert group["unusable_evidence"]["APPROVE"][0]["reason"] == "expired"


def test_missing_community_norm_is_a_configuration_error(client):
    bootstrap(client, senses=["APPROVE", "THANK"], forms={"APPROVE": ["approve-v1"]})
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(client, "S1", [("APPROVE", "approve-v1"), ("THANK", "thank-v1")])
    result = evaluate(client, sid, "S1")
    group = result["failed_gates"][0]["groups"][0]
    assert group["status"] == "no_norm"
    assert group["missing_norm_senses"] == ["THANK"]


def test_voided_observation_stops_counting(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    observe(client, "S1", [("APPROVE", "approve-v1")])
    second = observe(
        client, "S1", [("THANK", "thank-v1")], completed_at="2026-11-02T10:00:00Z"
    )
    assert evaluate(client, sid, "S1")["outcome"] == "passed"
    ok(
        client.post(
            f"/observations/{second['id']}/void",
            json={"teacher": "T1", "reason": "误登", "at": "2026-11-03T00:00:00Z"},
        )
    )
    result = evaluate(client, sid, "S1")
    assert result["outcome"] == "failed"
    assert result["failed_gates"][0]["groups"][0]["status"] == "no_candidate"


def test_voided_candidate_does_not_count(client):
    bootstrap(client)
    sid = make_session(client)
    add_gate(client, sid, [["APPROVE", "THANK"]])
    first = observe(client, "S1", [("APPROVE", "approve-v1")])
    observe(client, "S1", [("THANK", "thank-v1")], completed_at="2026-11-02T10:00:00Z")
    candidate_id = first["candidates"][0]["id"]
    ok(
        client.post(
            f"/observations/{first['id']}/candidates/{candidate_id}/void",
            json={"teacher": "T1", "reason": "识别错", "at": "2026-11-03T00:00:00Z"},
        )
    )
    assert evaluate(client, sid, "S1")["outcome"] == "failed"
