from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import service, settlement, staffing
from .database import DEFAULT_DB, connect, init_db, transaction
from .errors import GateFailed, ServiceError
from .schemas import (
    AvailabilityWindowIn,
    BatchSettlementIn,
    BookingConfigIn,
    BookingOrderCreateIn,
    CandidateAddIn,
    CandidateVoidIn,
    CheckInIn,
    CloseMonthIn,
    CommunityIn,
    DisputeOpenIn,
    DisputeResolveIn,
    GateIn,
    IssueCodeIn,
    LeaveWindowIn,
    NormIn,
    ObservationIn,
    OpeningConfirmIn,
    PaymentIn,
    QualificationWindowIn,
    RescheduleIn,
    RevalidateIn,
    SenseIn,
    SessionIn,
    StaffingBatchPreviewIn,
    StaffingConfirmIn,
    StaffingEnableIn,
    TeacherIn,
    TeacherScheduleIn,
    VoidIn,
    VoucherBatchIn,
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

    # -------------------------------------------------------------- staffing

    @app.post("/sessions/{session_id}/staffing", status_code=201)
    def enable_staffing(session_id: int, body: StaffingEnableIn):
        """教务启用教师排班：结束时刻 + 所需社区资质（场次须尚未开课）。"""
        with write_conn() as conn:
            return staffing.enable_session_staffing(
                conn,
                session_id,
                ends_at=to_db(body.ends_at),
                required_communities=body.required_communities,
                enabled_by=body.enabled_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/sessions/{session_id}/staffing")
    def get_staffing(session_id: int, at: str | None = Query(default=None)):
        """场次查询：缺员 / 已有安排但不能开班 / 可按时开班 / 已确认开班。"""
        with read_conn() as conn:
            return staffing.get_session_staffing(
                conn, session_id, at=to_db(at) if at else None
            )

    @app.get("/teachers/{teacher_code}/schedule")
    def get_teacher_schedule(teacher_code: str):
        with read_conn() as conn:
            return staffing.get_teacher_schedule(conn, teacher_code)

    @app.put("/teachers/{teacher_code}/schedule")
    def put_teacher_schedule(teacher_code: str, body: TeacherScheduleIn):
        """教务整体替换教师安排（资质/可授课/请假），旧版本只标记 superseded。"""
        with write_conn() as conn:
            return staffing.set_teacher_schedule(
                conn,
                teacher_code,
                qualification_windows=[w.model_dump() for w in body.qualification_windows],
                availability_windows=[w.model_dump() for w in body.availability_windows],
                leave_windows=[w.model_dump() for w in body.leave_windows],
                updated_by=body.updated_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.post("/teachers/{teacher_code}/qualification-windows", status_code=201)
    def add_qualification_window(teacher_code: str, body: QualificationWindowIn):
        with write_conn() as conn:
            return staffing.add_qualification_window(
                conn,
                teacher_code,
                {
                    "communities": body.communities,
                    "effective_from": body.effective_from,
                    "effective_to": body.effective_to,
                },
                actor="staff",
            )

    @app.post("/teachers/{teacher_code}/availability-windows", status_code=201)
    def add_availability_window(teacher_code: str, body: AvailabilityWindowIn):
        with write_conn() as conn:
            return staffing.add_availability_window(
                conn,
                teacher_code,
                {"starts_at": body.starts_at, "ends_at": body.ends_at},
                actor="staff",
            )

    @app.post("/teachers/{teacher_code}/leave-windows", status_code=201)
    def add_leave_window(teacher_code: str, body: LeaveWindowIn):
        """登记请假（教师或教务均可）；已冻结的开班确认不受影响。"""
        with write_conn() as conn:
            return staffing.add_leave_window(
                conn,
                teacher_code,
                {
                    "starts_at": body.starts_at,
                    "ends_at": body.ends_at,
                    "reason": body.reason,
                },
                actor="staff",
            )

    @app.post("/staffing-batches/preview", status_code=201)
    def preview_staffing_batch(body: StaffingBatchPreviewIn):
        """替班批次预览：按输入优选顺序逐场列出拟任教师或缺员，不占用教师。"""
        with write_conn() as conn:
            return staffing.preview_staffing_batch(
                conn,
                session_ids=body.session_ids,
                requested_by=body.requested_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/staffing-batches/previews/{preview_id}")
    def get_staffing_preview(preview_id: int):
        with read_conn() as conn:
            return staffing.get_preview(conn, preview_id)

    @app.get("/staffing-batches/previews")
    def list_staffing_previews():
        with read_conn() as conn:
            return staffing.list_previews(conn)

    @app.post("/staffing-batches/previews/{preview_id}/confirm", status_code=201)
    def confirm_staffing_batch(preview_id: int, body: StaffingConfirmIn | None = None):
        """确认后一次发布整批；结果与预览不同则整批拒绝（409 preview_stale）。"""
        with write_conn() as conn:
            return staffing.confirm_staffing_batch(
                conn,
                preview_id,
                confirmed_by=body.confirmed_by if body else "",
                at=to_db(body.at) if body and body.at else None,
            )

    @app.get("/staffing-batches")
    def list_staffing_batches():
        with read_conn() as conn:
            return staffing.list_batches(conn)

    @app.get("/staffing-batches/{batch_id}")
    def get_staffing_batch(batch_id: int):
        with read_conn() as conn:
            return staffing.get_batch(conn, batch_id)

    @app.post("/sessions/{session_id}/opening", status_code=201)
    def confirm_opening(session_id: int, body: OpeningConfirmIn):
        """已发布排班的教师确认开班；成功后固定教师、排班与覆盖依据。"""
        with write_conn() as conn:
            return staffing.confirm_opening(
                conn,
                session_id,
                teacher_code=body.teacher,
                at=to_db(body.at) if body.at else None,
                confirmed_by=body.confirmed_by,
            )

    @app.get("/sessions/{session_id}/opening")
    def get_opening(session_id: int):
        with read_conn() as conn:
            return staffing.get_opening(conn, session_id)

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

    # ------------------------------------------------- booking & vouchers

    @app.post("/sessions/{session_id}/booking-config", status_code=201)
    def enable_booking(session_id: int, body: BookingConfigIn):
        """教务启用预约：开课前且无签到记录时设置席位、课时与签到截止。"""
        with write_conn() as conn:
            return service.enable_booking(
                conn,
                session_id,
                seats=body.seats,
                hours_required=body.hours_required,
                checkin_deadline=to_db(body.checkin_deadline),
                enabled_by=body.enabled_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/sessions/{session_id}/booking-config")
    def get_booking_config(session_id: int, at: str | None = Query(default=None)):
        with read_conn() as conn:
            return service.get_booking_config(
                conn, session_id, at=to_db(at) if at else None
            )

    @app.post("/voucher-batches", status_code=201)
    def create_voucher_batch(body: VoucherBatchIn):
        """发券：登记批次、整数课时、可用社区（空 = 跨社区）与到期时刻。"""
        with write_conn() as conn:
            return service.create_voucher_batch(
                conn,
                batch_no=body.batch_no,
                student_id=body.student_id,
                hours=body.hours,
                communities=body.communities,
                expires_at=to_db(body.expires_at),
            )

    @app.get("/students/{student_id}/vouchers")
    def list_vouchers(student_id: str):
        with read_conn() as conn:
            return service.list_student_vouchers(conn, student_id)

    @app.post("/booking-orders", status_code=201)
    def create_booking_order(body: BookingOrderCreateIn):
        """整单预约：全部可安排才生效；带请求号重发返回原结果。"""
        with write_conn() as conn:
            return service.create_booking_order(
                conn,
                request_id=body.request_id,
                student_id=body.student_id,
                session_ids=body.session_ids,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/booking-orders/{order_id}")
    def get_booking_order(order_id: int, at: str | None = Query(default=None)):
        """订单查询：各场状态及已签到场次的扣券明细。"""
        with read_conn() as conn:
            return service.get_booking_order(
                conn, order_id, at=to_db(at) if at else None
            )

    @app.post("/booking-orders/{order_id}/reschedule")
    def reschedule_booking_order(order_id: int, body: RescheduleIn):
        """改签：提交新的未开课场次清单；空清单退掉全部未开课席位。"""
        with write_conn() as conn:
            return service.reschedule_order(
                conn,
                order_id,
                request_id=body.request_id,
                session_ids=body.session_ids,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/health")
    def health():
        return {"status": "ok", "now": to_db(now_utc())}

    # --------------------------------------- settlement: registrations

    @app.post("/voucher-batches/{batch_no}/settlement", status_code=201)
    def register_batch_settlement(batch_no: str, body: BatchSettlementIn):
        """财务登记券批次的发券社区与每课时结算价（正整数分），登记后固定。"""
        with write_conn() as conn:
            return settlement.register_batch_settlement(
                conn,
                batch_no,
                issuer_community=body.issuer_community,
                price_per_hour_fen=body.price_per_hour_fen,
                registered_by=body.registered_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/voucher-batches/{batch_no}/settlement")
    def get_batch_settlement(batch_no: str):
        with read_conn() as conn:
            return settlement.get_batch_settlement(conn, batch_no)

    @app.get("/batch-settlements")
    def list_batch_settlements():
        with read_conn() as conn:
            return settlement.list_batch_settlements(conn)

    # --------------------------------------------- settlement: deductions

    @app.get("/settlement/deductions")
    def list_settlement_deductions(
        before_month: str | None = Query(default=None),
        student_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
    ):
        """实际扣券记录及其结算状态（可追溯回签到与券批次）。"""
        with read_conn() as conn:
            return settlement.list_deductions(
                conn,
                before_month=before_month,
                student_id=student_id,
                settlement_status=status,
            )

    @app.get("/settlement/deductions/{usage_id}")
    def get_settlement_deduction(usage_id: int):
        with read_conn() as conn:
            return settlement.get_deduction(conn, usage_id)

    # ---------------------------------------------- settlement: disputes

    @app.post("/settlement/deductions/{usage_id}/disputes", status_code=201)
    def open_settlement_dispute(usage_id: int, body: DisputeOpenIn):
        """对一条实扣提出争议；同一条实扣同时只能有一笔未结争议。"""
        with write_conn() as conn:
            return settlement.open_dispute(
                conn,
                usage_id,
                reason=body.reason,
                opened_by=body.opened_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/settlement/disputes")
    def list_settlement_disputes(
        status: str | None = Query(default=None),
        usage_id: int | None = Query(default=None),
    ):
        with read_conn() as conn:
            return settlement.list_disputes(conn, status=status, usage_id=usage_id)

    @app.get("/settlement/disputes/{dispute_id}")
    def get_settlement_dispute(dispute_id: int):
        with read_conn() as conn:
            return settlement.get_dispute(conn, dispute_id)

    @app.post("/settlement/disputes/{dispute_id}/resolve")
    def resolve_settlement_dispute(dispute_id: int, body: DisputeResolveIn):
        """结案：确认应结算总课时（可以为 0，但不能超过实扣量）。"""
        with write_conn() as conn:
            return settlement.resolve_dispute(
                conn,
                dispute_id,
                settled_hours=body.settled_hours,
                resolved_by=body.resolved_by,
                note=body.note,
                at=to_db(body.at) if body.at else None,
            )

    # ------------------------------------------------ settlement: closing

    @app.get("/settlement/months")
    def list_settlement_months():
        with read_conn() as conn:
            return settlement.list_month_closes(conn)

    @app.get("/settlement/months/{month}/preview")
    def preview_settlement_month(month: str):
        with read_conn() as conn:
            return settlement.close_preview(conn, month)

    @app.post("/settlement/months/{month}/close", status_code=201)
    def close_settlement_month(month: str, body: CloseMonthIn | None = None):
        """封账：按 UTC 自然月依次进行，重复封同月取回原单。"""
        with write_conn() as conn:
            return settlement.close_month(
                conn,
                month,
                closed_by=body.closed_by if body else "",
                at=to_db(body.at) if body and body.at else None,
            )

    @app.get("/settlement/months/{month}")
    def get_settlement_month(month: str):
        with read_conn() as conn:
            return settlement.get_month_close(conn, month)

    # --------------------------------------------- settlement: statements

    @app.get("/settlement/statements")
    def list_settlement_statements(
        month: str | None = Query(default=None),
        community: str | None = Query(default=None),
        outstanding_only: bool = Query(default=False),
    ):
        with read_conn() as conn:
            return settlement.list_statements(
                conn,
                month=month,
                community=community,
                outstanding_only=outstanding_only,
            )

    @app.get("/settlement/statements/{statement_id}")
    def get_settlement_statement(statement_id: int):
        """月结单：净额、已付、未付与到账分摊，明细可追溯到扣券记录。"""
        with read_conn() as conn:
            return settlement.get_statement(conn, statement_id)

    @app.get("/settlement/balances")
    def settlement_balances(community: str | None = Query(default=None)):
        """每对社区的收付方向与尚欠金额。"""
        with read_conn() as conn:
            return settlement.community_balances(conn, community=community)

    # ----------------------------------------------- settlement: payments

    @app.post("/settlement/payments", status_code=201)
    def register_settlement_payment(body: PaymentIn):
        """按外部付款编号、付款方向与正整数分金额登记到账。"""
        with write_conn() as conn:
            return settlement.register_payment(
                conn,
                external_ref=body.external_ref,
                from_community=body.from_community,
                to_community=body.to_community,
                amount_fen=body.amount_fen,
                paid_at=to_db(body.paid_at) if body.paid_at else None,
                recorded_by=body.recorded_by,
                at=to_db(body.at) if body.at else None,
            )

    @app.get("/settlement/payments")
    def list_settlement_payments(community: str | None = Query(default=None)):
        with read_conn() as conn:
            return settlement.list_payments(conn, community=community)

    @app.get("/settlement/payments/{external_ref}")
    def get_settlement_payment(external_ref: str):
        with read_conn() as conn:
            return settlement.get_payment(conn, external_ref)

    return app


app = create_app()
