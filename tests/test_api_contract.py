from __future__ import annotations

import os
import tempfile

from fastapi.testclient import TestClient

from app.main import create_app


def _client() -> TestClient:
    directory = tempfile.mkdtemp(prefix="sl-openapi-")
    return TestClient(
        create_app(os.path.join(directory, "openapi.sqlite3")),
        raise_server_exceptions=True,
    )


def test_openapi_schema_is_generated():
    with _client() as client:
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        paths = schema.json()["paths"]
        for path in [
            "/sessions/{session_id}/plan",
            "/sessions/{session_id}/students/{student_id}/evaluation",
            "/sessions/{session_id}/admission-codes",
            "/sessions/{session_id}/check-ins",
            "/observations/{observation_id}/candidates",
            "/students/{student_id}/remediation",
            "/sessions/{session_id}/booking-config",
            "/voucher-batches",
            "/students/{student_id}/vouchers",
            "/booking-orders",
            "/booking-orders/{order_id}",
            "/booking-orders/{order_id}/reschedule",
            "/voucher-batches/{batch_no}/settlement",
            "/batch-settlements",
            "/settlement/deductions",
            "/settlement/deductions/{usage_id}",
            "/settlement/deductions/{usage_id}/disputes",
            "/settlement/disputes",
            "/settlement/disputes/{dispute_id}",
            "/settlement/disputes/{dispute_id}/resolve",
            "/settlement/months",
            "/settlement/months/{month}",
            "/settlement/months/{month}/close",
            "/settlement/months/{month}/preview",
            "/settlement/statements",
            "/settlement/statements/{statement_id}",
            "/settlement/balances",
            "/settlement/payments",
            "/settlement/payments/{external_ref}",
            "/sessions/{session_id}/staffing",
            "/sessions/{session_id}/opening",
            "/teachers/{teacher_code}/schedule",
            "/teachers/{teacher_code}/qualification-windows",
            "/teachers/{teacher_code}/availability-windows",
            "/teachers/{teacher_code}/leave-windows",
            "/staffing-batches/preview",
            "/staffing-batches/previews",
            "/staffing-batches/previews/{preview_id}",
            "/staffing-batches/previews/{preview_id}/confirm",
            "/staffing-batches",
            "/staffing-batches/{batch_id}",
        ]:
            assert path in paths


def test_unknown_resources_return_structured_errors():
    with _client() as client:
        response = client.get("/sessions/999/plan")
        assert response.status_code == 404
        body = response.json()
        assert body["error"] == "not_found"
        assert body["details"] == {}


def test_docs_are_available():
    with _client() as client:
        assert client.get("/docs").status_code == 200
