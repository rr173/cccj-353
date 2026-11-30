from __future__ import annotations

class ServiceError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFound(ServiceError):
    status_code = 404
    code = "not_found"


class Conflict(ServiceError):
    status_code = 409
    code = "conflict"


class GateFailed(ServiceError):
    status_code = 422
    code = "gate_not_satisfied"


class SeatsInsufficient(ServiceError):
    status_code = 409
    code = "seats_insufficient"


class HoursInsufficient(ServiceError):
    status_code = 409
    code = "hours_insufficient"


class SettlementBlocked(ServiceError):
    """月结被阻断：存在尚无法确定发券方或单价的实扣。"""

    status_code = 409
    code = "settlement_blocked"


class Overpayment(ServiceError):
    status_code = 409
    code = "overpayment"


class StaffingNotEnabled(ServiceError):
    """该场次没有启用教师排班，不能做排班/开班确认相关操作。"""

    status_code = 409
    code = "staffing_not_enabled"


class SessionNotOpened(ServiceError):
    """启用教师排班的场次尚未确认开班，暂不接受新的签到。"""

    status_code = 409
    code = "session_not_opened"


class SessionCannotOpen(ServiceError):
    """已发布排班的教师当前不满足开班条件（资质、可授课、请假或时间冲突）。"""

    status_code = 409
    code = "session_cannot_open"


class PreviewStale(Conflict):
    """预览已失效：场次已开课、原排班已变或重算结果与预览不同。"""

    code = "preview_stale"
