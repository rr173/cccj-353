from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class CommunityIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1)


class SenseIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    gloss: str = Field(min_length=1)


class TeacherIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1)


class NormIn(BaseModel):
    community: str
    sense: str
    accepted_forms: list[str] = Field(min_length=1)
    effective_from: datetime
    published_at: datetime | None = None
    created_by: str = ""


class WorkshopIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1)
    community: str


class SessionIn(BaseModel):
    workshop: str
    starts_at: datetime


class GateIn(BaseModel):
    label: str = ""
    # Any one group suffices; within a group all listed senses are required.
    groups: list[list[str]] = Field(min_length=1)


class CandidateIn(BaseModel):
    sense: str
    form: str = Field(min_length=1)


class ObservationIn(BaseModel):
    student_id: str = Field(min_length=1)
    teacher: str
    kind: Literal["recording", "live"]
    completed_at: datetime
    expires_at: datetime
    occurred_at: datetime | None = None
    community: str | None = None
    reference: str = ""
    note: str = ""
    candidates: list[CandidateIn] = Field(min_length=1)


class CandidateAddIn(BaseModel):
    teacher: str
    sense: str
    form: str = Field(min_length=1)


class VoidIn(BaseModel):
    teacher: str
    reason: str = ""
    at: datetime | None = None
    replacement_observation_id: int | None = None


class CandidateVoidIn(BaseModel):
    teacher: str
    reason: str = ""
    at: datetime | None = None


class IssueCodeIn(BaseModel):
    student_id: str = Field(min_length=1)
    issued_by: str
    at: datetime | None = None
    replace: bool = False


class RevalidateIn(BaseModel):
    at: datetime | None = None


class CheckInIn(BaseModel):
    student_id: str = Field(min_length=1)
    code: str | None = None
    at: datetime | None = None


class BookingConfigIn(BaseModel):
    seats: int = Field(ge=1)
    hours_required: int = Field(ge=1)
    checkin_deadline: datetime
    enabled_by: str = ""
    at: datetime | None = None


class VoucherBatchIn(BaseModel):
    batch_no: str = Field(min_length=1, max_length=64)
    student_id: str = Field(min_length=1)
    hours: int = Field(ge=1)
    # 可用社区代码列表；空列表表示跨社区通用。
    communities: list[str] = []
    expires_at: datetime


class BookingOrderCreateIn(BaseModel):
    request_id: str = Field(min_length=1, max_length=128)
    student_id: str = Field(min_length=1)
    session_ids: list[int] = Field(min_length=1)
    at: datetime | None = None


class RescheduleIn(BaseModel):
    request_id: str = Field(min_length=1, max_length=128)
    # 新的未开课场次清单；空清单退掉全部未开课席位，已开课场次照旧。
    session_ids: list[int] = []
    at: datetime | None = None


# ------------------------------------------------------- settlement schemas


class BatchSettlementIn(BaseModel):
    issuer_community: str = Field(min_length=1)
    price_per_hour_fen: int = Field(gt=0)
    registered_by: str = ""
    at: datetime | None = None


class DisputeOpenIn(BaseModel):
    reason: str = ""
    opened_by: str = ""
    at: datetime | None = None


class DisputeResolveIn(BaseModel):
    settled_hours: int = Field(ge=0)
    resolved_by: str = ""
    note: str = ""
    at: datetime | None = None


class CloseMonthIn(BaseModel):
    closed_by: str = ""
    at: datetime | None = None


class PaymentIn(BaseModel):
    external_ref: str = Field(min_length=1, max_length=128)
    from_community: str = Field(min_length=1)
    to_community: str = Field(min_length=1)
    amount_fen: int = Field(gt=0)
    paid_at: datetime | None = None
    recorded_by: str = ""
    at: datetime | None = None


class PublishNormResult(BaseModel):
    norm: dict
    affected_sessions: list[dict]


class ErrorBody(BaseModel):
    error: str
    message: str
    details: dict = {}

    @field_validator("details")
    @classmethod
    def _details(cls, value):
        return value or {}
