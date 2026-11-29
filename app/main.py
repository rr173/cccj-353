from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import service
from .database import DEFAULT_DB, connect, init_db, transaction
from .errors import GateFailed, ServiceError
from .schemas import (
    CandidateAddIn,
    CandidateVoidIn,
    CheckInIn,
    CommunityIn,
    GateIn,
    IssueCodeIn,
    NormIn,
    ObservationIn,
    RevalidateIn,
    SenseIn,
    SessionIn,
    TeacherIn,
    VoidIn,
    WorkshopIn,
)
from .timeutil import now_utc, to_db


def create_app(db_path: str | Path | None = None) -> FastAPI:
    app = FastAPI(
        title="手语工作坊入课门槛服务",
        version="1.0.0",
        description=(
            "教师登记观察证据；每场工作坊按社区规范与时点校验一组可独立满足的"
            "证据组合，签发入课码、签到时冻结证据，并在规范变更或勘误后重核。"
        ),
    )
    path = db_path if db_path is not None else DEFAULT_DB
    boot = connect(path)
    init_db(boot)
    boot.close()

    def _conn() -> sqlite3.Connection:
        return connect(path)

    @contextmanager
    def write_conn() -> Iterator[sqlite3.Connection]:
        """One writer transaction; refusals keep their audit rows.

        ``GateFailed`` means "the request was refused", but the refusal is a
        real outcome: the evaluation, the remediation goals and the code
        revocation must survive.  Other errors roll the whole unit back.
        """
        conn = _conn()
        try:
            with transaction(conn, commit_on=(GateFailed,)):
                yield conn
        finally:
            conn.close()

    @contextmanager
    def read_conn() -> Iterator[sqlite3.Connection]:
        conn = _conn()
        try:
            yield conn
        finally:
            conn.close()

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
        )

    @app.exception_handler(sqlite3.IntegrityError)
    async def _integrity_error(_: Request, exc: sqlite3.IntegrityError):
        return JSONResponse(
            status_code=409,
            content={
                "error": "conflict",
                "message": "写入与现有数据冲突",
                "details": {"sqlite": str(exc)},
            },
        )

    # ---------------------------------------------------------------- setup

    @app.post("/communities", status_code=201)
    def create_community(body: CommunityIn):
        with write_conn() as conn:
            return service.create_community(conn, body.code, body.name)

    @app.post("/senses", status_code=201)
    def create_sense(body: SenseIn):
        with write_conn() as conn:
            return service.create_sense(conn, body.code, body.gloss)

    @app.post("/teachers", status_code=201)
    def create_teacher(body: TeacherIn):
        with write_conn() as conn:
            return service.create_teacher(conn, body.code, body.name)

    @app.post("/norms", status_code=201)
    def publish_norm(body: NormIn):
        with write_conn() as conn:
            norm = service.publish_norm(
                conn,
                community_code=body.community,
                sense_code=body.sense,
                accepted_forms=body.accepted_forms,
                effective_from=to_db(body.effective_from),
                published_at=to_db(body.published_at) if body.published_at else None,
                created_by=body.created_by,
            )
            affected = service.sessions_affected_by_norm(
                conn,
                community_id=norm["community_id"],
                sense_id=norm["sense_id"],
                effective_from=norm["effective_from"],
                published_at=norm["published_at"],
            )
            revalidated = [
                service.revalidate_code(
                    conn,
                    code,
                    at=to_db(now_utc()),
                    cause="norm_published",
                )
                for code in affected["open_code_strings"]
            ]
        return {"norm": norm, "affected": affected["sessions"], "revalidated": revalidated}

    @app.get("/norms")
    def list_norms(community: str, sense: str | None = None):
        with read_conn() as conn:
            return service.list_norms(conn, community, sense)

    @app.post("/workshops", status_code=201)
    def create_workshop(body: WorkshopIn):
        with write_conn() as conn:
            return service.create_workshop(conn, body.code, body.title, body.community)

    @app.post("/sessions", status_code=201)
    def create_session(body: SessionIn):
        with write_conn() as conn:
            return service.create_session(conn, body.workshop, to_db(body.starts_at))

    @app.post("/sessions/{session_id}/gates", status_code=201)
    def add_gate(session_id: int, body: GateIn):
        with write_conn() as conn:
            return service.add_gate(conn, session_id, body.label, body.groups)

    @app.get("/sessions/{session_id}/plan")
    def get_plan(session_id: int):
        """The teaching plan only.  Never issues an admission code."""
        with read_conn() as conn:
            return {
                **service.get_session_plan(conn, session_id),
                "note": "这是计划视图，不签发、不领取入课码，也不固定任何证据。",
            }

    # ----------------------------------------------------------- observations

    @app.post("/observations", status_code=201)
    def create_observation(body: ObservationIn):
        with write_conn() as conn:
            return service.create_observation(conn, body.model_dump())

    @app.get("/students/{student_id}/observations")
    def list_observations(student_id: str):
        with read_conn() as conn:
            return service.list_student_observations(conn, student_id)

    @app.get("/observations/{observation_id}")
    def get_observation(observation_id: int):
        with read_conn() as conn:
            return service.get_observation(conn, observation_id)

    @app.post("/observations/{observation_id}/candidates", status_code=201)
    def add_candidate(observation_id: int, body: CandidateAddIn):
        with write_conn() as conn:
            observation = service.add_candidate(conn, observation_id, body.model_dump())
            impact = service.recheck_after_correction(
                conn,
                observation_id,
                at=to_db(now_utc()),
                cause="candidate_added",
            )
        # Adding a candidate is a correction too: open codes are revalidated
        # because a now-usable sense may change the chosen allocation.
        return {"observation": observation, "recheck": impact}

    @app.post("/observations/{observation_id}/void")
    def void_observation(observation_id: int, body: VoidIn):
        at = to_db(body.at) if body.at else to_db(now_utc())
        with write_conn() as conn:
            service.void_observation(
                conn,
                observation_id,
                {
                    "teacher": body.teacher,
                    "reason": body.reason,
                    "at": at,
                    "replacement_observation_id": body.replacement_observation_id,
                },
            )
            impact = service.recheck_after_correction(
                conn, observation_id, at=at, cause="observation_voided"
            )
        return {"observation_id": observation_id, "recheck": impact}

    @app.post("/observations/{observation_id}/candidates/{candidate_id}/void")
    def void_candidate(observation_id: int, candidate_id: int, body: CandidateVoidIn):
        at = to_db(body.at) if body.at else to_db(now_utc())
        with write_conn() as conn:
            service.void_candidate(
                conn,
                observation_id,
                candidate_id,
                {"teacher": body.teacher, "reason": body.reason, "at": at},
            )
            impact = service.recheck_after_correction(
                conn, observation_id, at=at, cause="candidate_voided"
            )
        return {"observation_id": observation_id, "recheck": impact}

    # ------------------------------------------------------------- evaluation

    @app.get("/sessions/{session_id}/students/{student_id}/evaluation")
    def evaluate(session_id: int, student_id: str, at: str | None = Query(default=None)):
        at_db = to_db(at) if at else to_db(now_utc())
        with read_conn() as conn:
            _, payload, _ = service.evaluate(conn, session_id, student_id, at_db)
            payload["note"] = (
                "只读评估：不生成入课码、不固定证据。"
                "提前查询时证据有效期按预定开班时刻判断。"
            )
            return payload

    @app.get("/evaluations/{evaluation_id}")
    def get_evaluation(evaluation_id: int):
        with read_conn() as conn:
            return service.get_evaluation(conn, evaluation_id)

    # ---------------------------------------------------------- admission codes

    @app.post("/sessions/{session_id}/admission-codes", status_code=201)
    def issue_code(session_id: int, body: IssueCodeIn):
        with write_conn() as conn:
            code = service.issue_admission_code(
                conn,
                session_id,
                student_id=body.student_id,
                issued_by=body.issued_by,
                at=to_db(body.at) if body.at else None,
                replace=body.replace,
            )
        return code

    @app.get("/admission-codes/{code}")
    def get_code(code: str):
        with read_conn() as conn:
            return service.get_admission_code_audited(conn, code)

    @app.post("/admission-codes/{code}/revalidate")
    def revalidate_code(code: str, body: RevalidateIn | None = None):
        at = to_db(body.at) if body and body.at else to_db(now_utc())
        with write_conn() as conn:
            return service.revalidate_code(conn, code, at=at, cause="manual")

    @app.post("/sessions/{session_id}/revalidate")
    def revalidate_session(session_id: int, body: RevalidateIn | None = None):
        at = to_db(body.at) if body and body.at else to_db(now_utc())
        with write_conn() as conn:
            return service.revalidate_session_codes(
                conn, session_id, at=at, cause="session_manual"
            )

    # ---------------------------------------------------------------- check-in

    @app.post("/sessions/{session_id}/check-ins", status_code=201)
    def check_in(session_id: int, body: CheckInIn):
        with write_conn() as conn:
            return service.check_in(
                conn,
                session_id,
                student_id=body.student_id,
                code=body.code,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/check-ins/{checkin_id}")
    def get_checkin(checkin_id: int):
        with read_conn() as conn:
            return service.get_checkin(conn, checkin_id)

    @app.get("/sessions/{session_id}/check-ins")
    def list_checkins(session_id: int):
        with read_conn() as conn:
            return service.list_checkins(conn, session_id)

    # ------------------------------------------------------------ remediation

    @app.get("/students/{student_id}/remediation")
    def remediation(student_id: str, session_id: int | None = None):
        with read_conn() as conn:
            return service.get_remediation(conn, student_id, session_id)

    @app.get("/health")
    def health():
        return {"status": "ok", "now": to_db(now_utc())}

    return app


app = create_app()
