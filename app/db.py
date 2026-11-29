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
"""
