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
