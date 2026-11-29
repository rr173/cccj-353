from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .db import SCHEMA

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "workshop.sqlite3"


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    if path is None:
        path = DEFAULT_DB
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(
    conn: sqlite3.Connection,
    commit_on: tuple[type[BaseException], ...] = (),
) -> Iterator[sqlite3.Connection]:
    """Serialise writers so concurrent check-ins / corrections linearise.

    ``commit_on`` lists exception types that are *outcomes* rather than
    failures (e.g. a gate refusal that still writes its audit trail and
    remediation goals).  Those are committed, then re-raised.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException as exc:
        if commit_on and isinstance(exc, commit_on):
            conn.execute("COMMIT")
            raise
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
