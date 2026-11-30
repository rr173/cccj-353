"""SQLite schema for the sign-language workshop gate service.

Modelling notes
---------------
* A *sense* (关键词义) is a language concept (e.g. ``APPROVE``).  A *form*
  (动作版本) is a community-specific acceptable production of that sense.
  A community publishes complete accepted-form sets per sense, each with an
  explicit ``effective_from`` instant and a ``published_at`` instant (when
  it became known; defaults to the effective date).  The set in force for a
  session is the latest version with ``effective_from <= session.starts_at``
  and ``published_at <= session.starts_at``.  Norm versions effective after
  the session started never retroactively change that session.
* A workshop *session* therefore pins its norm basis at ``starts_at``.
  Check-ins freeze their evidence and their basis; later norms cannot
  invalidate them.  Unredeemed codes are revalidated against the same pinned
  basis (a norm that becomes effective, and is published, before the
  session starts can still change the outcome).
* A *gate* (课前门槛) contains one or more *groups*; any one satisfied group
  admits the student.  A group lists distinct senses that must all be held,
  each by an observation of an accepted form.
* One observation item is one recording or live assessment round.  It may
  carry candidates for several senses (teachers may add more later), but
  inside a single gate group at most one sense may use it -- this is the
  evidence-sharing conflict.
* Check-ins freeze the exact evidence rows and the exact norm/check
  instants used.  Corrections never rewrite those rows.  Every mutating
  gate evaluation is written to ``gate_evaluations`` with its basis.
* All instants are stored as fixed-width UTC ISO-8601 strings with
  microseconds, so lexicographic and chronological order coincide.
"""
from __future__ import annotations

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS communities (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS senses (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    gloss       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS teachers (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL
);

-- Complete accepted-form set for one (community, sense) from an explicit
-- instant.  ``accepted_forms`` is a JSON array of form codes.
CREATE TABLE IF NOT EXISTS community_sense_norms (
    id              INTEGER PRIMARY KEY,
    community_id    INTEGER NOT NULL REFERENCES communities(id),
    sense_id        INTEGER NOT NULL REFERENCES senses(id),
    effective_from  TEXT NOT NULL,
    published_at    TEXT NOT NULL,
    accepted_forms  TEXT NOT NULL,
    created_by      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    UNIQUE (community_id, sense_id, effective_from)
);
CREATE INDEX IF NOT EXISTS idx_norm_lookup
    ON community_sense_norms(community_id, sense_id, effective_from, published_at);

CREATE TABLE IF NOT EXISTS workshops (
    id              INTEGER PRIMARY KEY,
    code            TEXT NOT NULL UNIQUE,
    title           TEXT NOT NULL,
    community_id    INTEGER NOT NULL REFERENCES communities(id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id              INTEGER PRIMARY KEY,
    workshop_id     INTEGER NOT NULL REFERENCES workshops(id),
    starts_at       TEXT NOT NULL,
    UNIQUE (workshop_id, starts_at)
);

CREATE TABLE IF NOT EXISTS session_gates (
    id              INTEGER PRIMARY KEY,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    position        INTEGER NOT NULL,
    label           TEXT NOT NULL DEFAULT '',
    UNIQUE (session_id, position)
);

CREATE TABLE IF NOT EXISTS gate_groups (
    id              INTEGER PRIMARY KEY,
    gate_id         INTEGER NOT NULL REFERENCES session_gates(id),
    position        INTEGER NOT NULL,
    UNIQUE (gate_id, position)
);

CREATE TABLE IF NOT EXISTS gate_group_senses (
    id              INTEGER PRIMARY KEY,
    group_id        INTEGER NOT NULL REFERENCES gate_groups(id),
    sense_id        INTEGER NOT NULL REFERENCES senses(id),
    UNIQUE (group_id, sense_id)
);

-- One performance recording or live assessment round.
CREATE TABLE IF NOT EXISTS observations (
    id              INTEGER PRIMARY KEY,
    student_id      TEXT NOT NULL,
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    community_id    INTEGER REFERENCES communities(id),
    occurred_at     TEXT,
    completed_at    TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('recording', 'live')),
    reference       TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    superseded_by   INTEGER REFERENCES observations(id),
    invalidated_at  TEXT,
    invalidated_by_teacher_id INTEGER REFERENCES teachers(id),
    invalidation_reason TEXT,
    created_at      TEXT NOT NULL,
    CHECK (completed_at <= expires_at)
);

CREATE INDEX IF NOT EXISTS idx_obs_student
    ON observations(student_id, completed_at);

-- Which senses an observation may evidence.  A teacher may later add other
-- candidate senses to the same round (同一回合的其他可能词义).
CREATE TABLE IF NOT EXISTS observation_candidates (
    id              INTEGER PRIMARY KEY,
    observation_id  INTEGER NOT NULL REFERENCES observations(id),
    sense_id        INTEGER NOT NULL REFERENCES senses(id),
    form_code       TEXT NOT NULL,
    added_by_teacher_id INTEGER NOT NULL REFERENCES teachers(id),
    added_at        TEXT NOT NULL,
    voided_at       TEXT,
    voided_by_teacher_id INTEGER REFERENCES teachers(id),
    void_reason     TEXT,
    UNIQUE (observation_id, sense_id, form_code)
);

-- Append-only correction history.
CREATE TABLE IF NOT EXISTS observation_events (
    id              INTEGER PRIMARY KEY,
    observation_id  INTEGER NOT NULL REFERENCES observations(id),
    event           TEXT NOT NULL CHECK (event IN
        ('created', 'candidate_added', 'candidate_voided', 'voided')),
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    at              TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    replacement_observation_id INTEGER REFERENCES observations(id),
    detail_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS admission_codes (
    id              INTEGER PRIMARY KEY,
    code            TEXT NOT NULL UNIQUE,
    student_id      TEXT NOT NULL,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    issued_at       TEXT NOT NULL,
    issued_by       TEXT NOT NULL,
    norm_as_of      TEXT NOT NULL,
    norm_ids_json   TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN
        ('issued', 'redeemed', 'revoked', 'expired')),
    issue_evaluation_id INTEGER,
    last_evaluation_id  INTEGER,
    last_checked_at TEXT,
    revoked_at      TEXT,
    revoke_reason   TEXT,
    redeemed_at     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_code
    ON admission_codes(student_id, session_id) WHERE status = 'issued';

-- Snapshot of the evidence set that currently justifies an issued code.
CREATE TABLE IF NOT EXISTS admission_code_evidence (
    id                INTEGER PRIMARY KEY,
    admission_code_id INTEGER NOT NULL REFERENCES admission_codes(id),
    gate_group_id     INTEGER NOT NULL REFERENCES gate_groups(id),
    observation_id    INTEGER NOT NULL REFERENCES observations(id),
    sense_id          INTEGER NOT NULL REFERENCES senses(id),
    form_code         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkins (
    id                INTEGER PRIMARY KEY,
    session_id        INTEGER NOT NULL REFERENCES sessions(id),
    student_id        TEXT NOT NULL,
    admission_code_id INTEGER REFERENCES admission_codes(id),
    evaluation_id     INTEGER,
    checked_in_at     TEXT NOT NULL,
    recorded_at       TEXT NOT NULL,
    norm_as_of        TEXT NOT NULL,
    norm_ids_json     TEXT NOT NULL,
    check_at          TEXT NOT NULL,
    evidence_digest   TEXT NOT NULL,
    UNIQUE (session_id, student_id)
);

-- Frozen evidence actually used at check-in.  Never rewritten.
CREATE TABLE IF NOT EXISTS checkin_evidence (
    id              INTEGER PRIMARY KEY,
    checkin_id      INTEGER NOT NULL REFERENCES checkins(id),
    gate_group_id   INTEGER NOT NULL REFERENCES gate_groups(id),
    observation_id  INTEGER NOT NULL REFERENCES observations(id),
    sense_id        INTEGER NOT NULL REFERENCES senses(id),
    form_code       TEXT NOT NULL
);

-- Immutable audit trail: every mutating gate evaluation records its basis.
CREATE TABLE IF NOT EXISTS gate_evaluations (
    id              INTEGER PRIMARY KEY,
    subject_type    TEXT NOT NULL,
    subject_id      INTEGER,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    student_id      TEXT NOT NULL,
    evaluated_at    TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    norm_as_of      TEXT NOT NULL,
    norm_ids_json   TEXT NOT NULL,
    check_at        TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('passed', 'failed')),
    satisfied_groups_json TEXT NOT NULL DEFAULT '[]',
    detail_json     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gate_evaluation_evidence (
    id              INTEGER PRIMARY KEY,
    evaluation_id   INTEGER NOT NULL REFERENCES gate_evaluations(id),
    gate_group_id   INTEGER NOT NULL REFERENCES gate_groups(id),
    observation_id  INTEGER NOT NULL REFERENCES observations(id),
    sense_id        INTEGER NOT NULL REFERENCES senses(id),
    form_code       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remediation_goals (
    id              INTEGER PRIMARY KEY,
    student_id      TEXT NOT NULL,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    sense_id        INTEGER NOT NULL REFERENCES senses(id),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    reason          TEXT NOT NULL,
    gate_label      TEXT NOT NULL DEFAULT '',
    source_evaluation_id INTEGER REFERENCES gate_evaluations(id),
    resolved_at     TEXT,
    UNIQUE (student_id, session_id, sense_id)
);

-- ---------------------------------------------------------------------
-- 整单预约 / 课时券 (booking & class-hour vouchers)
-- ---------------------------------------------------------------------

-- Booking configuration for one session: staff enable booking before the
-- session starts and before any check-in exists.  Sessions without a row
-- here keep the original (no-booking) flow.
CREATE TABLE IF NOT EXISTS session_booking_configs (
    id               INTEGER PRIMARY KEY,
    session_id       INTEGER NOT NULL UNIQUE REFERENCES sessions(id),
    seats            INTEGER NOT NULL CHECK (seats > 0),
    hours_required   INTEGER NOT NULL CHECK (hours_required > 0),
    checkin_deadline TEXT NOT NULL,
    enabled_by       TEXT NOT NULL DEFAULT '',
    enabled_at       TEXT NOT NULL
);

-- A voucher batch issued to a student.  ``communities_json`` lists the
-- community codes the batch may pay for; an empty array means the batch is
-- cross-community (usable everywhere).  ``hours`` is an integer and never
-- changes after registration; deductions are separate rows so the batch
-- itself stays immutable.
CREATE TABLE IF NOT EXISTS voucher_batches (
    id               INTEGER PRIMARY KEY,
    batch_no         TEXT NOT NULL UNIQUE,
    student_id       TEXT NOT NULL,
    hours            INTEGER NOT NULL CHECK (hours > 0),
    communities_json TEXT NOT NULL DEFAULT '[]',
    expires_at       TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_voucher_student ON voucher_batches(student_id);

CREATE TABLE IF NOT EXISTS booking_orders (
    id              INTEGER PRIMARY KEY,
    student_id      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_student ON booking_orders(student_id);

-- One booking per (order, session).  ``status`` lifecycle:
--   booked -> checked_in (check-in froze it, hours deducted)
--   booked -> cancelled  (reschedule dropped it before the session started)
--   booked -> expired    (check-in deadline passed without a check-in)
CREATE TABLE IF NOT EXISTS bookings (
    id              INTEGER PRIMARY KEY,
    order_id        INTEGER NOT NULL REFERENCES booking_orders(id),
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    student_id      TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN
        ('booked', 'checked_in', 'cancelled', 'expired')),
    created_at      TEXT NOT NULL,
    cancelled_at    TEXT,
    checkin_id      INTEGER REFERENCES checkins(id)
);
-- 同一学生在一场只能有一个有效预约。
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_booking
    ON bookings(student_id, session_id) WHERE status IN ('booked', 'checked_in');
CREATE INDEX IF NOT EXISTS idx_booking_session ON bookings(session_id, status);
CREATE INDEX IF NOT EXISTS idx_booking_order ON bookings(order_id);

-- Idempotency ledger for create / reschedule requests.  Only successful
-- requests are recorded; replaying the same request_id with the same
-- content returns the stored response, with different content conflicts.
CREATE TABLE IF NOT EXISTS booking_requests (
    id              INTEGER PRIMARY KEY,
    request_id      TEXT NOT NULL UNIQUE,
    action          TEXT NOT NULL CHECK (action IN ('create', 'reschedule')),
    student_id      TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    order_id        INTEGER NOT NULL REFERENCES booking_orders(id),
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

-- Actual per-batch deduction recorded together with a check-in.  These
-- rows are immutable: 已经实扣的课时不能换券或返还。
CREATE TABLE IF NOT EXISTS checkin_voucher_usage (
    id              INTEGER PRIMARY KEY,
    checkin_id      INTEGER NOT NULL REFERENCES checkins(id),
    booking_id      INTEGER NOT NULL REFERENCES bookings(id),
    batch_id        INTEGER NOT NULL REFERENCES voucher_batches(id),
    hours           INTEGER NOT NULL CHECK (hours > 0)
);
CREATE INDEX IF NOT EXISTS idx_usage_batch ON checkin_voucher_usage(batch_id);
CREATE INDEX IF NOT EXISTS idx_usage_checkin ON checkin_voucher_usage(checkin_id);

-- ---------------------------------------------------------------------
-- 社区间课时券结算 / 月结 / 到账登记 (inter-community settlement)
-- ---------------------------------------------------------------------
--
-- A voucher batch is issued by one community (the payer).  The teaching
-- community is taken from the checked-in session.  Teaching fees arise ONLY
-- from actual voucher deductions at check-in, and only for cross-community
-- attendance (issuing community != teaching community).  Each deducted batch
-- contributes its own payable row; its per-hour price is frozen at
-- registration time, so later settlements never re-price old deductions.
--
-- Statements and statement lines are append-only.  A line is a signed
-- *adjustment* for one actual deduction (one checkin_voucher_usage row),
-- for one community pair and one direction, entered in the accounting month
-- that first settles it.  Every report is computed from these rows, so a
-- correction after closing can never rewrite an original statement or the
-- payment history -- it only ever adds a new signed adjustment to a later,
-- still-open month.

-- Finance registers the issuing community and the integer fen price per
-- class hour for a batch.  Registration is final; legacy batches may be
-- registered later.
CREATE TABLE IF NOT EXISTS batch_settlements (
    id              INTEGER PRIMARY KEY,
    batch_id        INTEGER NOT NULL UNIQUE REFERENCES voucher_batches(id),
    issuer_community_id INTEGER NOT NULL REFERENCES communities(id),
    price_per_hour_fen  INTEGER NOT NULL CHECK (price_per_hour_fen > 0),
    registered_at   TEXT NOT NULL,
    registered_by   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS accounting_periods (
    id              INTEGER PRIMARY KEY,
    month           TEXT NOT NULL UNIQUE,   -- 'YYYY-MM' (UTC calendar month)
    month_end       TEXT NOT NULL,          -- exclusive: first instant of next month
    sequence        INTEGER NOT NULL UNIQUE,
    first_month     INTEGER NOT NULL,       -- 1 = the first period ever closed
    closed_at       TEXT NOT NULL,
    closed_by       TEXT NOT NULL DEFAULT ''
);

-- One settlement statement per (period, ordered community pair).  A pair is
-- stored ordered by community id; the two directions are netted into ONE
-- signed payment instruction on the statement.
CREATE TABLE IF NOT EXISTS statements (
    id                    INTEGER PRIMARY KEY,
    period_month          TEXT NOT NULL,
    low_community_id      INTEGER NOT NULL REFERENCES communities(id),
    high_community_id     INTEGER NOT NULL REFERENCES communities(id),
    closed_at             TEXT NOT NULL,
    closed_by             TEXT NOT NULL DEFAULT '',
    UNIQUE (period_month, low_community_id, high_community_id)
);

-- Signed adjustments written by one close, for one deduction row and one
-- direction.  ``direction`` is 'low_to_high' or 'high_to_low'; a positive
-- amount means the direction's payer owes its payee that amount, a negative
-- one reverses it.  ``settled_hours`` is the confirmed class-hour total this
-- close settles the deduction at (the delta is amount_fen).
CREATE TABLE IF NOT EXISTS statement_lines (
    id              INTEGER PRIMARY KEY,
    statement_id    INTEGER NOT NULL REFERENCES statements(id),
    usage_id        INTEGER NOT NULL REFERENCES checkin_voucher_usage(id),
    direction       TEXT NOT NULL CHECK (direction IN ('low_to_high', 'high_to_low')),
    amount_fen      INTEGER NOT NULL CHECK (amount_fen != 0),
    settled_hours   INTEGER NOT NULL CHECK (settled_hours >= 0),
    price_per_hour_fen INTEGER NOT NULL CHECK (price_per_hour_fen > 0),
    deducted_hours  INTEGER NOT NULL CHECK (deducted_hours > 0),
    checkin_month   TEXT NOT NULL,
    checkin_id      INTEGER NOT NULL REFERENCES checkins(id),
    batch_id        INTEGER NOT NULL REFERENCES voucher_batches(id),
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lines_statement ON statement_lines(statement_id);
CREATE INDEX IF NOT EXISTS idx_lines_usage ON statement_lines(usage_id);

-- Disputes: at most one open per deduction row.  The resolution confirms how
-- many class hours should be settled (0 .. deducted hours) for that
-- deduction.  It changes only the inter-community teaching fee; student
-- check-in, deduction, voucher balance and bookings are untouched.
CREATE TABLE IF NOT EXISTS settlement_disputes (
    id              INTEGER PRIMARY KEY,
    usage_id        INTEGER NOT NULL REFERENCES checkin_voucher_usage(id),
    student_id      TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    opened_at       TEXT NOT NULL,
    opened_by       TEXT NOT NULL DEFAULT '',
    settled_hours   INTEGER CHECK (settled_hours IS NULL OR settled_hours >= 0),
    status          TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    resolved_at     TEXT,
    resolved_by     TEXT NOT NULL DEFAULT '',
    resolution_note TEXT NOT NULL DEFAULT ''
);
-- 同一条实扣一次只能有一笔未结争议。
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_dispute
    ON settlement_disputes(usage_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_dispute_usage ON settlement_disputes(usage_id);

-- External payment registration.  ``direction`` names the paying side:
-- 'low_to_high' means the lower-id community pays the higher-id community.
-- The external number is idempotent: same content replays the original
-- allocation, different content conflicts.
CREATE TABLE IF NOT EXISTS payments (
    id              INTEGER PRIMARY KEY,
    external_ref    TEXT NOT NULL UNIQUE,
    low_community_id    INTEGER NOT NULL REFERENCES communities(id),
    high_community_id   INTEGER NOT NULL REFERENCES communities(id),
    direction       TEXT NOT NULL CHECK (direction IN ('low_to_high', 'high_to_low')),
    amount_fen      INTEGER NOT NULL CHECK (amount_fen > 0),
    paid_at         TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    recorded_by     TEXT NOT NULL DEFAULT ''
);

-- FIFO allocation of one payment over the earliest-open statements of its
-- direction and pair.  Never exceeds what the statement owes at that time.
CREATE TABLE IF NOT EXISTS payment_allocations (
    id              INTEGER PRIMARY KEY,
    payment_id      INTEGER NOT NULL REFERENCES payments(id),
    statement_id    INTEGER NOT NULL REFERENCES statements(id),
    amount_fen      INTEGER NOT NULL CHECK (amount_fen > 0),
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alloc_statement ON payment_allocations(statement_id);
CREATE INDEX IF NOT EXISTS idx_alloc_payment ON payment_allocations(payment_id);

-- Append-only audit of settlement operations.
CREATE TABLE IF NOT EXISTS settlement_events (
    id              INTEGER PRIMARY KEY,
    at              TEXT NOT NULL,
    event           TEXT NOT NULL,
    actor           TEXT NOT NULL DEFAULT '',
    detail_json     TEXT NOT NULL DEFAULT '{}'
);

-- ---------------------------------------------------------------------
-- 教师排班与开班确认 (teacher staffing & session opening)
-- ---------------------------------------------------------------------
--
-- Staffing is opt-in per session.  A session with no ``session_staffing`` row
-- keeps the original flow (no teacher assignment, no opening gate).
--
-- * Each date-scoped ``session_staffing`` row records the prerequisites a
--   substitute must meet: the session's end instant and the required
--   community qualifications.  One teacher is responsible for the whole
--   session (no relief mid-session).
-- * A teacher's availability is a set of date-scoped records:
--     - qualification windows (community code + UTC from/to, at most one
--       version per community and start instant; the latest registered
--       version wins, so duplicate starts are not allowed);
--     - teachable windows (UTC from/to);
--     - leave intervals (UTC from/to).
--   Staff (教务) may replace a teacher's records; a replacement is a new
--   date-scoped version, old versions are never edited in place, so records
--   frozen by an opening confirmation keep their snapshot.
-- * Assignments (``session_staffing_assignments``) are dated versions of one
--   session's published teacher plan.  ``released_at`` marks a version that
--   has been superseded or removed (the batch released a short-staffed
--   session's old plan); the latest version with ``released_at IS NULL`` is
--   the session's published assignment.  Sessions without any version are
--   short-staffed (缺员).
-- * Release/assignment batches are recorded so a confirm can prove it is
--   publishing exactly the previewed result.  A batch lists every session in
--   the input order; a confirmed session records the teacher and the frozen
--   snapshot of the qualification and teachable intervals that covered it.
-- * ``session_staffing_confirmations`` freezes, per session, the confirming
--   teacher and the coverage used.  Later leave or qualification changes
--   never rewrite a confirmation, and a confirmed session's teacher keeps
--   the rest of that session free.
-- * All instants are UTC; intervals are half-open ``[from, to)`` and are
--   compared in UTC only.
CREATE TABLE IF NOT EXISTS session_staffing (
    id                  INTEGER PRIMARY KEY,
    session_id          INTEGER NOT NULL UNIQUE REFERENCES sessions(id),
    ends_at             TEXT NOT NULL,
    required_communities_json TEXT NOT NULL DEFAULT '[]',
    enabled_by          TEXT NOT NULL DEFAULT '',
    enabled_at          TEXT NOT NULL
);

-- Date-scoped version of one teacher's qualification sets: JSON array of
-- community codes valid over [effective_from, effective_to).  ``superseded_at``
-- marks a row replaced by a later full schedule version; replaced rows are
-- kept for audit but never used again.
CREATE TABLE IF NOT EXISTS teacher_qualification_windows (
    id              INTEGER PRIMARY KEY,
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    communities_json TEXT NOT NULL,
    effective_from  TEXT NOT NULL,
    effective_to    TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    superseded_at   TEXT,
    CHECK (effective_from < effective_to)
);
CREATE INDEX IF NOT EXISTS idx_qual_teacher
    ON teacher_qualification_windows(teacher_id, effective_from);

-- Date-scoped teachable window: teacher can teach over [starts_at, ends_at).
CREATE TABLE IF NOT EXISTS teacher_availability_windows (
    id              INTEGER PRIMARY KEY,
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    starts_at       TEXT NOT NULL,
    ends_at         TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    superseded_at   TEXT,
    CHECK (starts_at < ends_at)
);
CREATE INDEX IF NOT EXISTS idx_avail_teacher
    ON teacher_availability_windows(teacher_id, starts_at);

-- Date-scoped leave interval: teacher is unavailable over [starts_at, ends_at).
CREATE TABLE IF NOT EXISTS teacher_leave_windows (
    id              INTEGER PRIMARY KEY,
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    starts_at       TEXT NOT NULL,
    ends_at         TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    recorded_at     TEXT NOT NULL,
    superseded_at   TEXT,
    CHECK (starts_at < ends_at)
);
CREATE INDEX IF NOT EXISTS idx_leave_teacher
    ON teacher_leave_windows(teacher_id, starts_at);

-- Previews are persisted so confirm can compare the recomputed result with
-- exactly what staff saw.  A preview itself never occupies teacher time.
CREATE TABLE IF NOT EXISTS staffing_previews (
    id              INTEGER PRIMARY KEY,
    preview_key     TEXT NOT NULL UNIQUE,
    created_at      TEXT NOT NULL,
    session_ids_json TEXT NOT NULL,
    original_assignments_json TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    result_hash     TEXT NOT NULL
);

-- Publish batches: one per confirm.  ``session_ids_json`` holds the input
-- order; ``preview_id`` ties the batch to the preview it publishes.
CREATE TABLE IF NOT EXISTS staffing_batches (
    id              INTEGER PRIMARY KEY,
    batch_key       TEXT NOT NULL UNIQUE,
    preview_id      INTEGER REFERENCES staffing_previews(id),
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL DEFAULT '',
    session_ids_json TEXT NOT NULL,
    confirmed_json  TEXT NOT NULL
);

-- Published assignment versions for staffed sessions.  ``batch_id`` is the
-- publish batch that wrote the version (NULL for direct staff writes).
CREATE TABLE IF NOT EXISTS session_staffing_assignments (
    id              INTEGER PRIMARY KEY,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    batch_id        INTEGER REFERENCES staffing_batches(id),
    created_at      TEXT NOT NULL,
    released_at     TEXT,
    release_reason  TEXT
);
CREATE INDEX IF NOT EXISTS idx_assignment_session
    ON session_staffing_assignments(session_id, released_at);

-- Frozen opening confirmation.  Replays return this record; later changes
-- never rewrite it.  ``coverage_json`` snapshots the teacher, the required
-- communities and the qualification/teachable windows that covered the
-- session at the moment it opened.
CREATE TABLE IF NOT EXISTS session_staffing_confirmations (
    id              INTEGER PRIMARY KEY,
    session_id      INTEGER NOT NULL UNIQUE REFERENCES sessions(id),
    teacher_id      INTEGER NOT NULL REFERENCES teachers(id),
    assignment_id   INTEGER NOT NULL REFERENCES session_staffing_assignments(id),
    batch_id        INTEGER REFERENCES staffing_batches(id),
    confirmed_at    TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    coverage_json   TEXT NOT NULL,
    confirmed_by    TEXT NOT NULL DEFAULT ''
);

-- Append-only audit of staffing operations.
CREATE TABLE IF NOT EXISTS staffing_events (
    id              INTEGER PRIMARY KEY,
    at              TEXT NOT NULL,
    event           TEXT NOT NULL,
    actor           TEXT NOT NULL DEFAULT '',
    detail_json     TEXT NOT NULL DEFAULT '{}'
);
"""
