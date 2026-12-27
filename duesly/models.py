"""Domain objects for Duesly, kept free of storage and transport concerns."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any


class Stage(str, Enum):
    """How firm a reminder is. The supervisor never skips backwards."""

    NONE = "none"
    FRIENDLY = "friendly"
    FIRM = "firm"
    FINAL = "final"
    ESCALATED = "escalated"


STAGE_ORDER = [Stage.NONE, Stage.FRIENDLY, Stage.FIRM, Stage.FINAL, Stage.ESCALATED]


def next_stage(stage: Stage) -> Stage:
    i = STAGE_ORDER.index(stage)
    return STAGE_ORDER[min(i + 1, len(STAGE_ORDER) - 1)]


class InvoiceState(str, Enum):
    OPEN = "open"
    PARTIAL = "partial"
    PAID = "paid"
    DISPUTED = "disputed"
    WRITTEN_OFF = "written_off"


@dataclass
class Invoice:
    invoice_id: str
    customer: str
    customer_email: str
    amount_minor: int  # paise/cents, integers only, never floats for money
    currency: str
    issued_on: date
    terms_days: int
    state: InvoiceState = InvoiceState.OPEN
    stage: Stage = Stage.NONE
    reminders_sent: int = 0
    last_reminder_on: date | None = None
    paid_minor: int = 0
    reference: str = ""
    opted_out: bool = False
    dispute_note: str = ""

    @property
    def due_on(self) -> date:
        return self.issued_on + timedelta(days=self.terms_days)

    @property
    def outstanding_minor(self) -> int:
        return max(self.amount_minor - self.paid_minor, 0)

    def days_late(self, today: date) -> int:
        return max((today - self.due_on).days, 0)


@dataclass
class Credit:
    """A bank credit that may or may not settle an invoice."""

    credit_id: str
    payer: str
    amount_minor: int
    currency: str
    value_date: date
    reference: str = ""


@dataclass
class Match:
    credit_id: str
    invoice_id: str
    amount_minor: int
    confidence: float
    reason: str


@dataclass
class Decision:
    """What the supervisor decided, and why. Reasons are load-bearing: they
    end up in the audit trail a human reads when something looks wrong."""

    invoice_id: str
    allow: bool
    stage: Stage
    reason: str
    findings: list[str] = field(default_factory=list)


@dataclass
class Draft:
    invoice_id: str
    stage: Stage
    subject: str
    body: str
    source: str  # "model" or "template"


def idempotency_key(invoice_id: str, stage: Stage, on: date) -> str:
    """One reminder per invoice, stage and day. Replaying a task with the same
    key must never send twice."""
    raw = f"{invoice_id}|{stage.value}|{on.isoformat()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def parse_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    raise ValueError(f"not a date: {value!r}")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_json(obj: Any) -> str:
    if hasattr(obj, "__dataclass_fields__"):
        return json.dumps(asdict(obj), default=str)
    return json.dumps(obj, default=str)


class SchemaError(ValueError):
    """Raised when an agent hands back output the system cannot trust."""


def require(payload: dict, *fields: str) -> None:
    missing = [f for f in fields if f not in payload]
    if missing:
        raise SchemaError(f"missing fields: {', '.join(missing)}")
