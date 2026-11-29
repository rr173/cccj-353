"""Inter-community voucher settlement: month-close, disputes, payments.

Domain recap
------------
A voucher batch is issued by one community (the payer); the session's
workshop belongs to the teaching community.  Teaching fees arise only from
*actual* voucher deductions at check-in (``checkin_voucher_usage``), and only
when issuing community != teaching community.  A session paid with several
batches produces one payable per batch, each attributed to its own issuer.

Month-close
-----------
* Finance closes UTC calendar months in order.  The first close registers
  the first accounting month; every later close must be exactly the next
  month.  A month may only be closed once it has ended.
* A close writes *signed adjustments* (``statement_lines``) — one per
  deduction row and direction — so that the net amount already settled for
  that deduction equals its confirmed target:
  ``delta = confirmed_hours * price - already_settled_amount``.
* The confirmed target is the deduction's hours, unless a resolved dispute
  confirmed a different (possibly zero) total.  While a dispute is open the
  deduction is deferred: no new adjustment is written, prior amounts stand.
* All deductions checked in before the closed month's end (including ones
  from before the first month, or ones registered/resolved late) are
  considered; a zero delta writes nothing.  This makes corrections enter
  later, still-open months instead of rewriting closed statements.
* Per community pair the two directions are netted into ONE signed payment
  instruction per statement.  A statement is retained even when the net is
  zero; its lines keep the full detail and trace back to the check-in and
  deduction rows.
* Unregistered batches (issuer/price unknown) with check-ins before the
  month end block the close and are listed.

Payments
--------
Payments are registered by external reference, direction and positive
integer fen.  The external reference is idempotent (same content replays the
original allocation, different content conflicts).  A payment is allocated
FIFO over the earliest still-unpaid statements *of the same pair and
direction*; overpayment is refused.  Statements in the opposite direction
have their own payable and never cancel an older statement's allocation or
outstanding amount.

All writes run inside the caller's ``BEGIN IMMEDIATE`` transaction, so
closing, disputes and payments serialise with each other.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from typing import Sequence

from .database import dumps, rows_to_dicts
from .errors import (
    Conflict,
    NotFound,
    Overpayment,
    ServiceError,
    SettlementBlocked,
)
from .timeutil import now_utc, to_db

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

LOW_TO_HIGH = "low_to_high"
HIGH_TO_LOW = "high_to_low"


# --------------------------------------------------------------------------
# Month / pair helpers
# --------------------------------------------------------------------------


def normalise_month(text: str) -> str:
    value = (text or "").strip()
    if not MONTH_RE.match(value):
        raise ServiceError(
            "账月必须是 UTC 自然月，格式 YYYY-MM",
            details={"month": text},
        )
    datetime.strptime(value, "%Y-%m")
    return value


def month_of(instant_db: str) -> str:
    """The UTC calendar month of a stored instant (fixed-width format)."""
    return instant_db[:7]


def month_end(month: str) -> str:
    """Exclusive end of ``month`` as a stored instant (first of next month)."""
    parsed = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    year, mon = parsed.year, parsed.month
    if mon == 12:
        year, mon = year + 1, 1
    else:
        mon += 1
    return to_db(datetime(year, mon, 1, tzinfo=timezone.utc))


def next_month(month: str) -> str:
    parsed = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    year, mon = parsed.year, parsed.month
    if mon == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{mon + 1:02d}"


def _ordered_pair(first: int, second: int) -> tuple[int, int]:
    return (first, second) if first < second else (second, first)


def _direction_for(low_id: int, high_id: int, payer_id: int) -> str:
    if payer_id == low_id:
        return LOW_TO_HIGH
    if payer_id == high_id:
        return HIGH_TO_LOW
    raise ServiceError("付款方不属于该社区对")


def _direction_payer(direction: str, low_id: int, high_id: int) -> int:
    return low_id if direction == LOW_TO_HIGH else high_id


def _direction_payee(direction: str, low_id: int, high_id: int) -> int:
    return high_id if direction == LOW_TO_HIGH else low_id


def _community_codes(conn: sqlite3.Connection) -> dict[int, str]:
    return {r["id"]: r["code"] for r in conn.execute("SELECT id, code FROM communities")}


def _community_id(conn: sqlite3.Connection, code: str) -> int:
    row = conn.execute("SELECT id FROM communities WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise NotFound(f"社区 {code} 不存在")
    return row["id"]


def _event(
    conn: sqlite3.Connection,
    event: str,
    at: str,
    actor: str,
    detail: dict,
) -> None:
    conn.execute(
        "INSERT INTO settlement_events (at, event, actor, detail_json) VALUES (?, ?, ?, ?)",
        (at, event, actor, dumps(detail)),
    )


def _payload_hash(content: dict) -> str:
    return hashlib.sha256(dumps(content).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Batch registration (issuer + per-hour price)
# --------------------------------------------------------------------------


def _batch_row(conn: sqlite3.Connection, batch_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM voucher_batches WHERE batch_no = ?", (batch_no,)
    ).fetchone()
    if row is None:
        raise NotFound(f"券批次 {batch_no} 不存在")
    return row


def register_batch_settlement(
    conn: sqlite3.Connection,
    batch_no: str,
    *,
    issuer_community: str,
    price_per_hour_fen: int,
    registered_by: str = "",
    at: str | None = None,
) -> dict:
    batch = _batch_row(conn, batch_no)
    issuer_id = _community_id(conn, issuer_community)
    if not isinstance(price_per_hour_fen, int) or isinstance(price_per_hour_fen, bool):
        raise ServiceError("每课时结算价必须是正整数分")
    if price_per_hour_fen <= 0:
        raise ServiceError("每课时结算价必须是正整数分")
    existing = conn.execute(
        "SELECT * FROM batch_settlements WHERE batch_id = ?", (batch["id"],)
    ).fetchone()
    if existing is not None:
        raise Conflict(
            "该券批次已登记结算信息，登记后固定不变",
            details={"batch_no": batch_no, "settlement": _batch_settlement_payload(existing)},
        )
    at_db = to_db(at) if at else to_db(now_utc())
    conn.execute(
        """
        INSERT INTO batch_settlements
            (batch_id, issuer_community_id, price_per_hour_fen,
             registered_at, registered_by)
        VALUES (?, ?, ?, ?, ?)
        """,
        (batch["id"], issuer_id, price_per_hour_fen, at_db, registered_by),
    )
    _event(
        conn,
        "batch_registered",
        at_db,
        registered_by,
        {"batch_no": batch_no, "issuer_community": issuer_community,
         "price_per_hour_fen": price_per_hour_fen},
    )
    row = conn.execute(
        "SELECT * FROM batch_settlements WHERE batch_id = ?", (batch["id"],)
    ).fetchone()
    return _batch_settlement_payload(row)


def _batch_settlement_payload(row: sqlite3.Row) -> dict:
    return {
        "batch_id": row["batch_id"],
        "issuer_community_id": row["issuer_community_id"],
        "price_per_hour_fen": row["price_per_hour_fen"],
        "registered_at": row["registered_at"],
        "registered_by": row["registered_by"],
    }


def get_batch_settlement(conn: sqlite3.Connection, batch_no: str) -> dict:
    batch = _batch_row(conn, batch_no)
    row = conn.execute(
        "SELECT * FROM batch_settlements WHERE batch_id = ?", (batch["id"],)
    ).fetchone()
    if row is None:
        raise NotFound("该券批次尚未登记结算信息")
    codes = _community_codes(conn)
    return {
        "batch_no": batch["batch_no"],
        "student_id": batch["student_id"],
        "hours": batch["hours"],
        "issuer_community": codes.get(row["issuer_community_id"]),
        "price_per_hour_fen": row["price_per_hour_fen"],
        "registered_at": row["registered_at"],
        "registered_by": row["registered_by"],
    }


def list_batch_settlements(conn: sqlite3.Connection) -> dict:
    codes = _community_codes(conn)
    rows = conn.execute(
        """
        SELECT bs.*, vb.batch_no, vb.student_id, vb.hours
        FROM batch_settlements bs
        JOIN voucher_batches vb ON vb.id = bs.batch_id
        ORDER BY vb.batch_no
        """
    ).fetchall()
    return {
        "batches": [
            {
                "batch_no": r["batch_no"],
                "student_id": r["student_id"],
                "hours": r["hours"],
                "issuer_community": codes.get(r["issuer_community_id"]),
                "price_per_hour_fen": r["price_per_hour_fen"],
                "registered_at": r["registered_at"],
                "registered_by": r["registered_by"],
            }
            for r in rows
        ]
    }


# --------------------------------------------------------------------------
# Deduction views
# --------------------------------------------------------------------------

_USAGE_SELECT = """
SELECT u.id AS usage_id, u.hours AS deducted_hours, u.batch_id,
       vb.batch_no, vb.student_id,
       ci.id AS checkin_id, ci.checked_in_at,
       s.id AS session_id, w.community_id AS teaching_community_id,
       bs.issuer_community_id, bs.price_per_hour_fen
FROM checkin_voucher_usage u
JOIN checkins ci ON ci.id = u.checkin_id
JOIN sessions s ON s.id = ci.session_id
JOIN workshops w ON w.id = s.workshop_id
JOIN voucher_batches vb ON vb.id = u.batch_id
LEFT JOIN batch_settlements bs ON bs.batch_id = u.batch_id
"""


def _usage_row(conn: sqlite3.Connection, usage_id: int) -> sqlite3.Row:
    row = conn.execute(
        _USAGE_SELECT + " WHERE u.id = ?", (usage_id,)
    ).fetchone()
    if row is None:
        raise NotFound("实扣记录不存在")
    return row


def _open_dispute(conn: sqlite3.Connection, usage_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM settlement_disputes WHERE usage_id = ? AND status = 'open'",
        (usage_id,),
    ).fetchone()


def _latest_resolution(conn: sqlite3.Connection, usage_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM settlement_disputes
        WHERE usage_id = ? AND status = 'resolved'
        ORDER BY resolved_at DESC, id DESC LIMIT 1
        """,
        (usage_id,),
    ).fetchone()


def _settled_amount(conn: sqlite3.Connection, usage_id: int) -> int:
    return conn.execute(
        "SELECT COALESCE(SUM(amount_fen), 0) AS n FROM statement_lines WHERE usage_id = ?",
        (usage_id,),
    ).fetchone()["n"]


def _usage_view(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    codes: dict[int, str],
) -> dict:
    """State of one actual deduction with respect to settlement."""
    teaching_id = row["teaching_community_id"]
    issuer_id = row["issuer_community_id"]
    price = row["price_per_hour_fen"]
    dispute = _open_dispute(conn, row["usage_id"])
    resolution = _latest_resolution(conn, row["usage_id"])
    prior = _settled_amount(conn, row["usage_id"])

    base = {
        "usage_id": row["usage_id"],
        "checkin_id": row["checkin_id"],
        "session_id": row["session_id"],
        "student_id": row["student_id"],
        "batch_id": row["batch_id"],
        "batch_no": row["batch_no"],
        "checked_in_at": row["checked_in_at"],
        "checkin_month": month_of(row["checked_in_at"]),
        "deducted_hours": row["deducted_hours"],
        "teaching_community": codes.get(teaching_id),
        "issuer_community": codes.get(issuer_id) if issuer_id is not None else None,
        "price_per_hour_fen": price,
        "settled_amount_fen": prior,
        "open_dispute_id": dispute["id"] if dispute else None,
        "latest_resolved_dispute_id": resolution["id"] if resolution else None,
    }

    if issuer_id is None or price is None:
        base.update(
            {
                "settlement_status": "pending_registration",
                "missing": [
                    item
                    for item, value in (
                        ("issuer_community", issuer_id is not None),
                        ("price_per_hour_fen", price is not None),
                    )
                    if not value
                ],
                "direction": None,
                "payer_community": None,
                "payee_community": None,
                "target_hours": None,
                "target_amount_fen": None,
                "pending_delta_fen": None,
            }
        )
        return base

    if issuer_id == teaching_id:
        base.update(
            {
                "settlement_status": "no_fee",
                "direction": None,
                "payer_community": None,
                "payee_community": None,
                "target_hours": row["deducted_hours"],
                "target_amount_fen": 0,
                "pending_delta_fen": 0,
            }
        )
        return base

    low_id, high_id = _ordered_pair(issuer_id, teaching_id)
    direction = _direction_for(low_id, high_id, issuer_id)

    if dispute is not None:
        status = "deferred_dispute"
        target_hours = None
        target_amount = None
        delta = None
    else:
        target_hours = (
            resolution["settled_hours"]
            if resolution is not None
            else row["deducted_hours"]
        )
        target_amount = target_hours * price
        delta = target_amount - prior
        status = "settled" if delta == 0 else "unsettled"

    base.update(
        {
            "settlement_status": status,
            "direction": direction,
            "payer_community": codes.get(issuer_id),
            "payee_community": codes.get(teaching_id),
            "target_hours": target_hours,
            "target_amount_fen": target_amount,
            "pending_delta_fen": delta,
        }
    )
    return base


def list_deductions(
    conn: sqlite3.Connection,
    *,
    before_month: str | None = None,
    student_id: str | None = None,
    settlement_status: str | None = None,
) -> dict:
    sql = _USAGE_SELECT
    params: list = []
    clauses = []
    if before_month is not None:
        clauses.append("ci.checked_in_at < ?")
        params.append(month_end(normalise_month(before_month)))
    if student_id is not None:
        clauses.append("vb.student_id = ?")
        params.append(student_id)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ci.checked_in_at, u.id"
    codes = _community_codes(conn)
    views = [_usage_view(conn, row, codes) for row in conn.execute(sql, params)]
    if settlement_status is not None:
        views = [v for v in views if v["settlement_status"] == settlement_status]
    return {"deductions": views}


def get_deduction(conn: sqlite3.Connection, usage_id: int) -> dict:
    codes = _community_codes(conn)
    view = _usage_view(conn, _usage_row(conn, usage_id), codes)
    lines = _lines_for_usage(conn, usage_id, codes)
    disputes = rows_to_dicts(
        conn.execute(
            "SELECT * FROM settlement_disputes WHERE usage_id = ? ORDER BY id",
            (usage_id,),
        )
    )
    return {**view, "statement_lines": lines, "disputes": disputes}


def _lines_for_usage(
    conn: sqlite3.Connection, usage_id: int, codes: dict[int, str]
) -> list[dict]:
    rows = conn.execute(
        """
        SELECT sl.*, st.period_month, st.low_community_id, st.high_community_id
        FROM statement_lines sl
        JOIN statements st ON st.id = sl.statement_id
        WHERE sl.usage_id = ?
        ORDER BY sl.id
        """,
        (usage_id,),
    ).fetchall()
    return [
        {
            "statement_id": r["statement_id"],
            "period_month": r["period_month"],
            "direction": r["direction"],
            "amount_fen": r["amount_fen"],
            "checkin_month": r["checkin_month"],
            "settled_hours": r["settled_hours"],
            "deducted_hours": r["deducted_hours"],
            "price_per_hour_fen": r["price_per_hour_fen"],
            "from_community": codes.get(
                _direction_payer(r["direction"], r["low_community_id"], r["high_community_id"])
            ),
            "to_community": codes.get(
                _direction_payee(r["direction"], r["low_community_id"], r["high_community_id"])
            ),
        }
        for r in rows
    ]


# --------------------------------------------------------------------------
# Disputes
# --------------------------------------------------------------------------


def open_dispute(
    conn: sqlite3.Connection,
    usage_id: int,
    *,
    reason: str = "",
    opened_by: str = "",
    at: str | None = None,
) -> dict:
    usage = _usage_row(conn, usage_id)
    if _open_dispute(conn, usage_id) is not None:
        raise Conflict("该条实扣已有一笔未结争议")
    at_db = to_db(at) if at else to_db(now_utc())
    try:
        cur = conn.execute(
            """
            INSERT INTO settlement_disputes
                (usage_id, student_id, reason, opened_at, opened_by, status)
            VALUES (?, ?, ?, ?, ?, 'open')
            """,
            (usage_id, usage["student_id"], reason, at_db, opened_by),
        )
    except sqlite3.IntegrityError:
        raise Conflict("该条实扣已有一笔未结争议")
    _event(conn, "dispute_opened", at_db, opened_by, {"usage_id": usage_id, "dispute_id": cur.lastrowid})
    return get_dispute(conn, cur.lastrowid)


def _dispute_payload(row: sqlite3.Row, usage: sqlite3.Row | None = None) -> dict:
    out = dict(row)
    if usage is not None:
        out["deducted_hours"] = usage["deducted_hours"]
        out["batch_no"] = usage["batch_no"]
        out["student_id"] = usage["student_id"]
        out["checkin_id"] = usage["checkin_id"]
        out["checked_in_at"] = usage["checked_in_at"]
    return out


def get_dispute(conn: sqlite3.Connection, dispute_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM settlement_disputes WHERE id = ?", (dispute_id,)
    ).fetchone()
    if row is None:
        raise NotFound("争议不存在")
    usage = _usage_row(conn, row["usage_id"])
    return _dispute_payload(row, usage)


def list_disputes(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    usage_id: int | None = None,
) -> dict:
    clauses = []
    params: list = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if usage_id is not None:
        clauses.append("usage_id = ?")
        params.append(usage_id)
    sql = "SELECT * FROM settlement_disputes"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    out = []
    for row in conn.execute(sql, params):
        out.append(_dispute_payload(row, _usage_row(conn, row["usage_id"])))
    return {"disputes": out}


def resolve_dispute(
    conn: sqlite3.Connection,
    dispute_id: int,
    *,
    settled_hours: int,
    resolved_by: str = "",
    note: str = "",
    at: str | None = None,
) -> dict:
    row = conn.execute(
        "SELECT * FROM settlement_disputes WHERE id = ?", (dispute_id,)
    ).fetchone()
    if row is None:
        raise NotFound("争议不存在")
    if row["status"] != "open":
        raise Conflict("该争议已结案")
    usage = _usage_row(conn, row["usage_id"])
    if (
        not isinstance(settled_hours, int)
        or isinstance(settled_hours, bool)
        or settled_hours < 0
    ):
        raise ServiceError("应结算总课时必须是非负整数")
    if settled_hours > usage["deducted_hours"]:
        raise ServiceError(
            "应结算总课时不能超过实扣量",
            details={
                "usage_id": usage["usage_id"],
                "deducted_hours": usage["deducted_hours"],
                "settled_hours": settled_hours,
            },
        )
    at_db = to_db(at) if at else to_db(now_utc())
    conn.execute(
        """
        UPDATE settlement_disputes
        SET status = 'resolved', settled_hours = ?, resolved_at = ?,
            resolved_by = ?, resolution_note = ?
        WHERE id = ? AND status = 'open'
        """,
        (settled_hours, at_db, resolved_by, note, dispute_id),
    )
    _event(
        conn,
        "dispute_resolved",
        at_db,
        resolved_by,
        {"usage_id": usage["usage_id"], "dispute_id": dispute_id,
         "settled_hours": settled_hours},
    )
    return get_dispute(conn, dispute_id)


# --------------------------------------------------------------------------
# Month close
# --------------------------------------------------------------------------


def _closed_periods(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM accounting_periods ORDER BY sequence"
    ).fetchall()


def close_preview(conn: sqlite3.Connection, month: str) -> dict:
    """What the close would write and what blocks it (no writes)."""
    month = normalise_month(month)
    end = month_end(month)
    codes = _community_codes(conn)
    rows = conn.execute(
        _USAGE_SELECT + " WHERE ci.checked_in_at < ? ORDER BY ci.checked_in_at, u.id",
        (end,),
    ).fetchall()
    blockers = []
    lines = []
    for row in rows:
        view = _usage_view(conn, row, codes)
        if view["settlement_status"] == "pending_registration":
            blockers.append(view)
            continue
        if view["settlement_status"] in ("no_fee", "deferred_dispute"):
            continue
        if view["pending_delta_fen"]:
            lines.append(view)
    periods = _closed_periods(conn)
    already = next((p for p in periods if p["month"] == month), None)
    return {
        "month": month,
        "month_end": end,
        "already_closed": already is not None,
        "blockers": blockers,
        "would_write": lines,
        "blocked": bool(blockers),
    }


def close_month(
    conn: sqlite3.Connection,
    month: str,
    *,
    closed_by: str = "",
    at: str | None = None,
) -> dict:
    month = normalise_month(month)
    at_db = to_db(at) if at else to_db(now_utc())
    end = month_end(month)

    if at_db < end:
        raise Conflict(
            "只能封已经结束的账月",
            details={"month": month, "month_end": end, "at": at_db},
        )

    periods = _closed_periods(conn)
    existing = next((p for p in periods if p["month"] == month), None)
    if existing is not None:
        # 重复封同月：取回原单，绝不重算或改写。
        statements = _statements_for_period(conn, month)
        return {
            "month": month,
            "month_end": end,
            "sequence": existing["sequence"],
            "already_closed": True,
            "statements": statements,
        }

    if periods:
        last = periods[-1]
        if month <= last["month"]:
            raise Conflict(
                "该账月早于已封账月份，不能再封；封账只能按 UTC 自然月依次进行",
                details={"month": month, "last_closed_month": last["month"]},
            )
        if month != next_month(last["month"]):
            raise Conflict(
                "封账必须紧接上一个已封账月，按 UTC 自然月依次进行",
                details={
                    "month": month,
                    "last_closed_month": last["month"],
                    "expected_month": next_month(last["month"]),
                },
            )
    sequence = (periods[-1]["sequence"] + 1) if periods else 1

    codes = _community_codes(conn)
    rows = conn.execute(
        _USAGE_SELECT + " WHERE ci.checked_in_at < ? ORDER BY ci.checked_in_at, u.id",
        (end,),
    ).fetchall()
    blockers: list[dict] = []
    adjustments: list[tuple[sqlite3.Row, dict, int]] = []
    for row in rows:
        view = _usage_view(conn, row, codes)
        if view["settlement_status"] == "pending_registration":
            blockers.append(view)
            continue
        if view["settlement_status"] in ("no_fee", "deferred_dispute"):
            continue
        delta = view["pending_delta_fen"]
        if delta:
            adjustments.append((row, view, delta))
    if blockers:
        raise SettlementBlocked(
            "存在尚无法确定发券方或单价的实扣，不能封账",
            details={"month": month, "blockers": blockers},
        )

    period_id = conn.execute(
        """
        INSERT INTO accounting_periods
            (month, month_end, sequence, first_month, closed_at, closed_by)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (month, end, sequence, 1 if not periods else 0, at_db, closed_by),
    ).lastrowid

    # Group adjustments by ordered pair, then write one statement per pair.
    grouped: dict[tuple[int, int], list[tuple[sqlite3.Row, dict, int]]] = {}
    for row, view, delta in adjustments:
        issuer_id = row["issuer_community_id"]
        teaching_id = row["teaching_community_id"]
        grouped.setdefault(_ordered_pair(issuer_id, teaching_id), []).append(
            (row, view, delta)
        )

    created: list[dict] = []
    for (low_id, high_id) in sorted(grouped):
        entries = grouped[(low_id, high_id)]
        statement_id = conn.execute(
            """
            INSERT INTO statements
                (period_month, low_community_id, high_community_id,
                 closed_at, closed_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (month, low_id, high_id, at_db, closed_by),
        ).lastrowid
        for row, view, delta in entries:
            conn.execute(
                """
                INSERT INTO statement_lines
                    (statement_id, usage_id, direction, amount_fen,
                     settled_hours, price_per_hour_fen, deducted_hours,
                     checkin_month, checkin_id, batch_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    statement_id,
                    row["usage_id"],
                    view["direction"],
                    delta,
                    view["target_hours"],
                    view["price_per_hour_fen"],
                    row["deducted_hours"],
                    view["checkin_month"],
                    row["checkin_id"],
                    row["batch_id"],
                    at_db,
                ),
            )
        created.append(_statement_payload_by_id(conn, statement_id, codes))

    _event(
        conn,
        "month_closed",
        at_db,
        closed_by,
        {
            "month": month,
            "sequence": sequence,
            "statement_ids": [s["statement_id"] for s in created],
        },
    )
    return {
        "month": month,
        "month_end": end,
        "sequence": sequence,
        "period_id": period_id,
        "already_closed": False,
        "statements": created,
    }


def get_month_close(conn: sqlite3.Connection, month: str) -> dict:
    month = normalise_month(month)
    row = conn.execute(
        "SELECT * FROM accounting_periods WHERE month = ?", (month,)
    ).fetchone()
    if row is None:
        raise NotFound(f"账月 {month} 尚未封账")
    return {
        "month": row["month"],
        "month_end": row["month_end"],
        "sequence": row["sequence"],
        "first_month": bool(row["first_month"]),
        "closed_at": row["closed_at"],
        "closed_by": row["closed_by"],
        "statements": _statements_for_period(conn, month),
    }


def list_month_closes(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT * FROM accounting_periods ORDER BY sequence"
    ).fetchall()
    return {
        "months": [
            {
                "month": r["month"],
                "month_end": r["month_end"],
                "sequence": r["sequence"],
                "closed_at": r["closed_at"],
                "closed_by": r["closed_by"],
            }
            for r in rows
        ],
        "next_month": next_month(rows[-1]["month"]) if rows else None,
    }


# --------------------------------------------------------------------------
# Statements
# --------------------------------------------------------------------------


def _statement_payload_by_id(
    conn: sqlite3.Connection, statement_id: int, codes: dict[int, str] | None = None
) -> dict:
    row = conn.execute(
        "SELECT * FROM statements WHERE id = ?", (statement_id,)
    ).fetchone()
    if row is None:
        raise NotFound("月结单不存在")
    return _statement_payload(conn, row, codes or _community_codes(conn))


def _statement_payload(
    conn: sqlite3.Connection, row: sqlite3.Row, codes: dict[int, str]
) -> dict:
    low_id = row["low_community_id"]
    high_id = row["high_community_id"]
    line_rows = conn.execute(
        "SELECT * FROM statement_lines WHERE statement_id = ? ORDER BY id",
        (row["id"],),
    ).fetchall()
    lines = []
    low_to_high = 0
    high_to_low = 0
    for line in line_rows:
        amount = line["amount_fen"]
        if line["direction"] == LOW_TO_HIGH:
            low_to_high += amount
        else:
            high_to_low += amount
        lines.append(
            {
                "line_id": line["id"],
                "usage_id": line["usage_id"],
                "checkin_id": line["checkin_id"],
                "checkin_month": line["checkin_month"],
                "batch_id": line["batch_id"],
                "batch_no": _one_value(
                    conn, "SELECT batch_no FROM voucher_batches WHERE id = ?",
                    (line["batch_id"],),
                ),
                "student_id": _one_value(
                    conn, "SELECT student_id FROM voucher_batches WHERE id = ?",
                    (line["batch_id"],),
                ),
                "teaching_community": codes.get(
                    _direction_payee(
                        line["direction"], low_id, high_id
                    )
                ),
                "direction": line["direction"],
                "from_community": codes.get(
                    _direction_payer(line["direction"], low_id, high_id)
                ),
                "to_community": codes.get(
                    _direction_payee(line["direction"], low_id, high_id)
                ),
                "deducted_hours": line["deducted_hours"],
                "settled_hours": line["settled_hours"],
                "price_per_hour_fen": line["price_per_hour_fen"],
                "amount_fen": amount,
            }
        )
    net_signed = low_to_high - high_to_low
    if net_signed > 0:
        net_direction: str | None = LOW_TO_HIGH
        net_amount = net_signed
    elif net_signed < 0:
        net_direction = HIGH_TO_LOW
        net_amount = -net_signed
    else:
        net_direction = None
        net_amount = 0

    allocations = rows_to_dicts(
        conn.execute(
            """
            SELECT pa.id AS allocation_id, pa.amount_fen, pa.created_at,
                   p.id AS payment_id, p.external_ref, p.direction,
                   p.paid_at, p.recorded_at, p.recorded_by
            FROM payment_allocations pa
            JOIN payments p ON p.id = pa.payment_id
            WHERE pa.statement_id = ?
            ORDER BY pa.id
            """,
            (row["id"],),
        )
    )
    for allocation in allocations:
        allocation["from_community"] = codes.get(
            _direction_payer(
                allocation["direction"], row["low_community_id"], row["high_community_id"]
            )
        )
        allocation["to_community"] = codes.get(
            _direction_payee(
                allocation["direction"], row["low_community_id"], row["high_community_id"]
            )
        )
    paid = sum(a["amount_fen"] for a in allocations)
    return {
        "statement_id": row["id"],
        "month": row["period_month"],
        "low_community": codes.get(low_id),
        "high_community": codes.get(high_id),
        "closed_at": row["closed_at"],
        "closed_by": row["closed_by"],
        "lines": lines,
        "low_to_high_fen": low_to_high,
        "high_to_low_fen": high_to_low,
        "net": {
            "direction": net_direction,
            "from_community": codes.get(
                _direction_payer(net_direction, low_id, high_id)
            )
            if net_direction
            else None,
            "to_community": codes.get(
                _direction_payee(net_direction, low_id, high_id)
            )
            if net_direction
            else None,
            "amount_fen": net_amount,
        },
        "paid_fen": paid,
        "outstanding_fen": net_amount - paid,
        "allocations": allocations,
    }


def _one_value(conn: sqlite3.Connection, sql: str, params: Sequence) -> object | None:
    row = conn.execute(sql, params).fetchone()
    return row[0] if row is not None else None


def _statements_for_period(conn: sqlite3.Connection, month: str) -> list[dict]:
    codes = _community_codes(conn)
    rows = conn.execute(
        """
        SELECT * FROM statements WHERE period_month = ?
        ORDER BY low_community_id, high_community_id
        """,
        (month,),
    ).fetchall()
    return [_statement_payload(conn, row, codes) for row in rows]


def get_statement(conn: sqlite3.Connection, statement_id: int) -> dict:
    return _statement_payload_by_id(conn, statement_id)


def list_statements(
    conn: sqlite3.Connection,
    *,
    month: str | None = None,
    community: str | None = None,
    outstanding_only: bool = False,
) -> dict:
    codes = _community_codes(conn)
    clauses = []
    params: list = []
    if month is not None:
        clauses.append("st.period_month = ?")
        params.append(normalise_month(month))
    if community is not None:
        cid = _community_id(conn, community)
        clauses.append("(st.low_community_id = ? OR st.high_community_id = ?)")
        params.extend([cid, cid])
    sql = """
        SELECT st.id, st.period_month, ap.sequence
        FROM statements st
        JOIN accounting_periods ap ON ap.month = st.period_month
    """
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ap.sequence, st.low_community_id, st.high_community_id"
    payloads = [
        _statement_payload(conn, conn.execute("SELECT * FROM statements WHERE id = ?", (r["id"],)).fetchone(), codes)
        for r in conn.execute(sql, params)
    ]
    if outstanding_only:
        payloads = [p for p in payloads if p["outstanding_fen"] != 0]
    return {"statements": payloads}


# --------------------------------------------------------------------------
# Balances ("which pair owes which direction, how much is still open")
# --------------------------------------------------------------------------


def community_balances(
    conn: sqlite3.Connection, *, community: str | None = None
) -> dict:
    codes = _community_codes(conn)
    wanted = _community_id(conn, community) if community else None
    rows = conn.execute(
        """
        SELECT st.*, ap.sequence
        FROM statements st
        JOIN accounting_periods ap ON ap.month = st.period_month
        ORDER BY ap.sequence, st.low_community_id, st.high_community_id
        """
    ).fetchall()
    pairs: dict[tuple[int, int], dict] = {}
    for row in rows:
        low_id = row["low_community_id"]
        high_id = row["high_community_id"]
        if wanted is not None and wanted not in (low_id, high_id):
            continue
        entry = pairs.setdefault(
            (low_id, high_id),
            {
                "low_community": codes.get(low_id),
                "high_community": codes.get(high_id),
                LOW_TO_HIGH: {"billed_fen": 0, "paid_fen": 0, "outstanding_fen": 0},
                HIGH_TO_LOW: {"billed_fen": 0, "paid_fen": 0, "outstanding_fen": 0},
                "statement_ids": [],
            },
        )
        payload = _statement_payload(conn, row, codes)
        net = payload["net"]
        entry["statement_ids"].append(payload["statement_id"])
        if net["direction"] is not None:
            bucket = entry[net["direction"]]
            bucket["billed_fen"] += net["amount_fen"]
            bucket["paid_fen"] += payload["paid_fen"]
            bucket["outstanding_fen"] += payload["outstanding_fen"]

    out = []
    for (low_id, high_id), entry in sorted(pairs.items()):
        net_out = entry[LOW_TO_HIGH]["outstanding_fen"] - entry[HIGH_TO_LOW]["outstanding_fen"]
        if net_out > 0:
            net_direction: str | None = LOW_TO_HIGH
            net_amount = net_out
        elif net_out < 0:
            net_direction = HIGH_TO_LOW
            net_amount = -net_out
        else:
            net_direction = None
            net_amount = 0
        out.append(
            {
                **entry,
                "net_outstanding": {
                    "direction": net_direction,
                    "from_community": codes.get(
                        _direction_payer(net_direction, low_id, high_id)
                    ) if net_direction else None,
                    "to_community": codes.get(
                        _direction_payee(net_direction, low_id, high_id)
                    ) if net_direction else None,
                    "amount_fen": net_amount,
                },
            }
        )
    return {"pairs": out}


# --------------------------------------------------------------------------
# Payment registration (external reference, direction, integer fen)
# --------------------------------------------------------------------------


def register_payment(
    conn: sqlite3.Connection,
    *,
    external_ref: str,
    from_community: str,
    to_community: str,
    amount_fen: int,
    paid_at: str | None = None,
    recorded_by: str = "",
    at: str | None = None,
) -> dict:
    external_ref = (external_ref or "").strip()
    if not external_ref:
        raise ServiceError("外部付款编号不能为空")
    if not isinstance(amount_fen, int) or isinstance(amount_fen, bool) or amount_fen <= 0:
        raise ServiceError("付款金额必须是正整数分")
    if from_community == to_community:
        raise ServiceError("付款方与收款方不能相同")
    from_id = _community_id(conn, from_community)
    to_id = _community_id(conn, to_community)
    low_id, high_id = _ordered_pair(from_id, to_id)
    direction = _direction_for(low_id, high_id, from_id)

    requested_paid_at = to_db(paid_at) if paid_at else None
    digest = _payload_hash(
        {
            "external_ref": external_ref,
            "from_community": from_community,
            "to_community": to_community,
            "amount_fen": amount_fen,
            "paid_at": requested_paid_at,
        }
    )
    existing = conn.execute(
        "SELECT * FROM payments WHERE external_ref = ?", (external_ref,)
    ).fetchone()
    if existing is not None:
        if existing["payload_hash"] == digest:
            return _payment_payload(conn, existing)
        raise Conflict(
            "同一外部付款编号不能用于不同内容",
            details={"external_ref": external_ref},
        )

    at_db = to_db(at) if at else to_db(now_utc())
    paid_db = requested_paid_at or at_db

    # FIFO over the earliest still-unpaid statements of this pair and
    # direction.  A statement's payable direction is its *net* direction, so
    # a pair may carry different directions in different months; each is a
    # separate payable and statements of the other direction are ignored.
    candidates = conn.execute(
        """
        SELECT st.id
        FROM statements st
        JOIN accounting_periods ap ON ap.month = st.period_month
        WHERE st.low_community_id = ? AND st.high_community_id = ?
        ORDER BY ap.sequence, st.id
        """,
        (low_id, high_id),
    ).fetchall()
    open_statements: list[tuple[int, str, int]] = []
    for stmt in candidates:
        payload = _statement_payload_by_id(conn, stmt["id"])
        if payload["net"]["direction"] != direction:
            continue
        if payload["outstanding_fen"] > 0:
            open_statements.append(
                (stmt["id"], payload["month"], payload["outstanding_fen"])
            )
    total_open = sum(item[2] for item in open_statements)
    if amount_fen > total_open:
        raise Overpayment(
            "付款金额超过该方向尚欠月结金额",
            details={
                "external_ref": external_ref,
                "direction": direction,
                "from_community": from_community,
                "to_community": to_community,
                "amount_fen": amount_fen,
                "outstanding_fen": total_open,
            },
        )

    payment_id = conn.execute(
        """
        INSERT INTO payments
            (external_ref, low_community_id, high_community_id, direction,
             amount_fen, paid_at, payload_hash, recorded_at, recorded_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            external_ref,
            low_id,
            high_id,
            direction,
            amount_fen,
            paid_db,
            digest,
            at_db,
            recorded_by,
        ),
    ).lastrowid
    remaining = amount_fen
    for statement_id, _month, outstanding in open_statements:
        if remaining == 0:
            break
        applied = min(remaining, outstanding)
        conn.execute(
            """
            INSERT INTO payment_allocations
                (payment_id, statement_id, amount_fen, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (payment_id, statement_id, applied, at_db),
        )
        remaining -= applied
    _event(
        conn,
        "payment_registered",
        at_db,
        recorded_by,
        {
            "external_ref": external_ref,
            "direction": direction,
            "amount_fen": amount_fen,
        },
    )
    row = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    return _payment_payload(conn, row)


def _payment_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    codes = _community_codes(conn)
    allocations = rows_to_dicts(
        conn.execute(
            """
            SELECT pa.statement_id, pa.amount_fen,
                   st.period_month, st.low_community_id, st.high_community_id
            FROM payment_allocations pa
            JOIN statements st ON st.id = pa.statement_id
            WHERE pa.payment_id = ?
            ORDER BY pa.id
            """,
            (row["id"],),
        )
    )
    for allocation in allocations:
        allocation["direction"] = row["direction"]
        allocation["from_community"] = codes.get(
            _direction_payer(row["direction"], row["low_community_id"], row["high_community_id"])
        )
        allocation["to_community"] = codes.get(
            _direction_payee(row["direction"], row["low_community_id"], row["high_community_id"])
        )
    return {
        "payment_id": row["id"],
        "external_ref": row["external_ref"],
        "direction": row["direction"],
        "from_community": codes.get(
            _direction_payer(row["direction"], row["low_community_id"], row["high_community_id"])
        ),
        "to_community": codes.get(
            _direction_payee(row["direction"], row["low_community_id"], row["high_community_id"])
        ),
        "amount_fen": row["amount_fen"],
        "paid_at": row["paid_at"],
        "recorded_at": row["recorded_at"],
        "recorded_by": row["recorded_by"],
        "allocations": allocations,
    }


def get_payment(conn: sqlite3.Connection, external_ref: str) -> dict:
    row = conn.execute(
        "SELECT * FROM payments WHERE external_ref = ?", (external_ref,)
    ).fetchone()
    if row is None:
        raise NotFound("付款记录不存在")
    return _payment_payload(conn, row)


def list_payments(
    conn: sqlite3.Connection, *, community: str | None = None
) -> dict:
    clauses = []
    params: list = []
    if community is not None:
        cid = _community_id(conn, community)
        clauses.append("(low_community_id = ? OR high_community_id = ?)")
        params.extend([cid, cid])
    sql = "SELECT * FROM payments"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    return {"payments": [_payment_payload(conn, r) for r in conn.execute(sql, params)]}
