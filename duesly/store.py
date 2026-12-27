"""SQLite persistence: invoices, credits, a durable task queue with leases,
an idempotent send log, and an append-only audit trail.

The queue is the part that has to survive a process dying mid-task, so it is
written as a lease table rather than an in-memory queue: a worker claims a row
for a fixed window, and if it dies the lease expires and the row comes back.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator

from .models import Credit, Invoice, InvoiceState, Stage, parse_date, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    invoice_id      TEXT PRIMARY KEY,
    customer        TEXT NOT NULL,
    customer_email  TEXT NOT NULL,
    amount_minor    INTEGER NOT NULL,
    currency        TEXT NOT NULL,
    issued_on       TEXT NOT NULL,
    terms_days      INTEGER NOT NULL,
    state           TEXT NOT NULL,
    stage           TEXT NOT NULL,
    reminders_sent  INTEGER NOT NULL DEFAULT 0,
    last_reminder_on TEXT,
    paid_minor      INTEGER NOT NULL DEFAULT 0,
    reference       TEXT NOT NULL DEFAULT '',
    opted_out       INTEGER NOT NULL DEFAULT 0,
    dispute_note    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS credits (
    credit_id    TEXT PRIMARY KEY,
    payer        TEXT NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency     TEXT NOT NULL,
    value_date   TEXT NOT NULL,
    reference    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id       TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    payload       TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'pending',   -- pending|leased|done|dead
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_attempts  INTEGER NOT NULL DEFAULT 5,
    run_after     TEXT NOT NULL,
    leased_until  TEXT,
    lease_owner   TEXT,
    last_error    TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sends (
    idem_key   TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL,
    stage      TEXT NOT NULL,
    sent_on    TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    invoice_id TEXT,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS tasks_ready ON tasks (state, run_after);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ utils
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()

    # --------------------------------------------------------------- invoices
    def add_invoice(self, inv: Invoice) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO invoices
               (invoice_id, customer, customer_email, amount_minor, currency, issued_on,
                terms_days, state, stage, reminders_sent, last_reminder_on, paid_minor,
                reference, opted_out, dispute_note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                inv.invoice_id, inv.customer, inv.customer_email, inv.amount_minor,
                inv.currency, inv.issued_on.isoformat(), inv.terms_days, inv.state.value,
                inv.stage.value, inv.reminders_sent,
                inv.last_reminder_on.isoformat() if inv.last_reminder_on else None,
                inv.paid_minor, inv.reference, int(inv.opted_out), inv.dispute_note,
            ),
        )

    def get_invoice(self, invoice_id: str) -> Invoice | None:
        row = self.conn.execute("SELECT * FROM invoices WHERE invoice_id=?", (invoice_id,)).fetchone()
        return _row_to_invoice(row) if row else None

    def invoices(self) -> list[Invoice]:
        rows = self.conn.execute("SELECT * FROM invoices ORDER BY invoice_id").fetchall()
        return [_row_to_invoice(r) for r in rows]

    def update_invoice(self, inv: Invoice) -> None:
        self.add_invoice(inv)

    # ---------------------------------------------------------------- credits
    def add_credit(self, c: Credit) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO credits
               (credit_id, payer, amount_minor, currency, value_date, reference)
               VALUES (?,?,?,?,?,?)""",
            (c.credit_id, c.payer, c.amount_minor, c.currency, c.value_date.isoformat(), c.reference),
        )

    def credits(self) -> list[Credit]:
        rows = self.conn.execute("SELECT * FROM credits ORDER BY value_date, credit_id").fetchall()
        return [
            Credit(
                credit_id=r["credit_id"], payer=r["payer"], amount_minor=r["amount_minor"],
                currency=r["currency"], value_date=parse_date(r["value_date"]), reference=r["reference"],
            )
            for r in rows
        ]

    # ------------------------------------------------------------------ queue
    def enqueue(self, kind: str, payload: dict[str, Any], run_after: datetime | None = None,
                max_attempts: int = 5) -> str:
        task_id = uuid.uuid4().hex[:16]
        self.conn.execute(
            """INSERT INTO tasks (task_id, kind, payload, state, attempts, max_attempts, run_after, created_at)
               VALUES (?,?,?, 'pending', 0, ?, ?, ?)""",
            (task_id, kind, json.dumps(payload), max_attempts,
             _iso(run_after or utcnow()), _iso(utcnow())),
        )
        return task_id

    def lease(self, owner: str, lease_seconds: int = 30, now: datetime | None = None) -> dict | None:
        """Claim one ready task, atomically. Expired leases are reclaimable,
        which is what makes a killed worker harmless."""
        now = now or utcnow()
        with self.tx() as c:
            c.execute(
                """UPDATE tasks SET state='pending', lease_owner=NULL, leased_until=NULL
                   WHERE state='leased' AND leased_until < ?""",
                (_iso(now),),
            )
            row = c.execute(
                """SELECT * FROM tasks
                   WHERE state='pending' AND run_after <= ?
                   ORDER BY run_after, created_at LIMIT 1""",
                (_iso(now),),
            ).fetchone()
            if row is None:
                return None
            until = _iso(now + timedelta(seconds=lease_seconds))
            c.execute(
                """UPDATE tasks SET state='leased', lease_owner=?, leased_until=?, attempts=attempts+1
                   WHERE task_id=?""",
                (owner, until, row["task_id"]),
            )
        return dict(row)

    def complete(self, task_id: str) -> None:
        self.conn.execute("UPDATE tasks SET state='done', leased_until=NULL WHERE task_id=?", (task_id,))

    def fail(self, task_id: str, error: str, backoff_base: float = 2.0, jitter: float = 0.0) -> str:
        """Exponential backoff with optional jitter; dead-letter after max_attempts."""
        row = self.conn.execute("SELECT attempts, max_attempts FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        if row["attempts"] >= row["max_attempts"]:
            self.conn.execute(
                "UPDATE tasks SET state='dead', last_error=?, leased_until=NULL WHERE task_id=?",
                (error[:500], task_id),
            )
            return "dead"
        delay = backoff_base ** row["attempts"] + jitter
        run_after = utcnow() + timedelta(seconds=delay)
        self.conn.execute(
            """UPDATE tasks SET state='pending', last_error=?, run_after=?, leased_until=NULL
               WHERE task_id=?""",
            (error[:500], _iso(run_after), task_id),
        )
        return "retry"

    def task_counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT state, count(*) n FROM tasks GROUP BY state").fetchall()
        return {r["state"]: r["n"] for r in rows}

    def dead_tasks(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM tasks WHERE state='dead'").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ sends
    def record_send(self, idem_key: str, invoice_id: str, stage: Stage, on: date,
                    subject: str, body: str) -> bool:
        """Returns False when this exact reminder was already sent, which is the
        whole point: the caller treats False as a no-op, not an error."""
        try:
            self.conn.execute(
                "INSERT INTO sends (idem_key, invoice_id, stage, sent_on, subject, body) VALUES (?,?,?,?,?,?)",
                (idem_key, invoice_id, stage.value, on.isoformat(), subject, body),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    def sends(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM sends ORDER BY sent_on, idem_key").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ audit
    def audit(self, actor: str, action: str, invoice_id: str | None = None,
              reason: str = "", detail: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit (ts, invoice_id, actor, action, reason, detail) VALUES (?,?,?,?,?,?)",
            (_iso(utcnow()), invoice_id, actor, action, reason, json.dumps(detail or {}, default=str)),
        )

    def audit_rows(self, invoice_id: str | None = None) -> list[dict]:
        if invoice_id:
            rows = self.conn.execute("SELECT * FROM audit WHERE invoice_id=? ORDER BY seq", (invoice_id,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def audit_head(self) -> str:
        row = self.conn.execute("SELECT seq FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        return f"{row['seq']}" if row else "0"


def _row_to_invoice(row: sqlite3.Row) -> Invoice:
    return Invoice(
        invoice_id=row["invoice_id"],
        customer=row["customer"],
        customer_email=row["customer_email"],
        amount_minor=row["amount_minor"],
        currency=row["currency"],
        issued_on=parse_date(row["issued_on"]),
        terms_days=row["terms_days"],
        state=InvoiceState(row["state"]),
        stage=Stage(row["stage"]),
        reminders_sent=row["reminders_sent"],
        last_reminder_on=parse_date(row["last_reminder_on"]) if row["last_reminder_on"] else None,
        paid_minor=row["paid_minor"],
        reference=row["reference"],
        opted_out=bool(row["opted_out"]),
        dispute_note=row["dispute_note"],
    )
