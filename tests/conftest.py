from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client():
    directory = tempfile.mkdtemp(prefix="sl-workshop-")
    app = create_app(os.path.join(directory, "test.sqlite3"))
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def bootstrap(client, *, senses=None, forms=None):
    """Create a community, senses, one teacher and published norms."""
    senses = senses or ["APPROVE", "THANK", "HELLO"]
    forms = forms or {s: [f"{s.lower()}-v1"] for s in senses}
    ok(client.post("/communities", json={"code": "C1", "name": "社区一"}), 201)
    for sense in senses:
        ok(client.post("/senses", json={"code": sense, "gloss": sense}), 201)
    ok(client.post("/teachers", json={"code": "T1", "name": "老师一"}), 201)
    for sense, accepted in forms.items():
        ok(
            client.post(
                "/norms",
                json={
                    "community": "C1",
                    "sense": sense,
                    "accepted_forms": accepted,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "published_at": "2026-01-01T00:00:00Z",
                },
            ),
            201,
        )
    ok(client.post("/workshops", json={"code": "W1", "title": "工作坊", "community": "C1"}), 201)


def make_session(client, starts_at="2026-12-20T09:00:00Z"):
    return ok(
        client.post("/sessions", json={"workshop": "W1", "starts_at": starts_at}), 201
    )["id"]


def add_gate(client, session_id, groups, label="门槛"):
    return ok(
        client.post(
            f"/sessions/{session_id}/gates", json={"label": label, "groups": groups}
        ),
        201,
    )


def observe(
    client,
    student_id,
    candidates,
    *,
    completed_at="2026-11-01T10:00:00Z",
    expires_at="2027-01-01T00:00:00Z",
    kind="live",
    teacher="T1",
):
    return ok(
        client.post(
            "/observations",
            json={
                "student_id": student_id,
                "teacher": teacher,
                "kind": kind,
                "completed_at": completed_at,
                "expires_at": expires_at,
                "candidates": [{"sense": s, "form": f} for s, f in candidates],
            },
        ),
        201,
    )


def evaluate(client, session_id, student_id, at=None):
    params = {"at": at} if at else None
    return ok(client.get(f"/sessions/{session_id}/students/{student_id}/evaluation", params=params))


def issue(client, session_id, student_id, at="2026-11-29T00:00:00Z", **extra):
    return client.post(
        f"/sessions/{session_id}/admission-codes",
        json={"student_id": student_id, "issued_by": "T1", "at": at, **extra},
    )


def check_in(client, session_id, student_id, code, at="2026-12-20T08:55:00Z"):
    return client.post(
        f"/sessions/{session_id}/check-ins",
        json={"student_id": student_id, "code": code, "at": at},
    )
