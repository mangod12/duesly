"""Tools the agents are allowed to call, and the failure handling around them.

Every outbound effect goes through one of these, which is where retries,
timeouts and circuit breaking live. The model is treated as an unreliable
external tool: when it is slow, down, or returns junk, the workflow must still
finish with a correct, plainer message rather than stopping.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from .models import Draft, Invoice, SchemaError, Stage, require


class ToolError(RuntimeError):
    """A tool failed in a way the caller may retry."""


class CircuitOpen(RuntimeError):
    """Too many recent failures; fail fast instead of queueing more timeouts."""


class CircuitBreaker:
    """Trips after `threshold` consecutive failures and stays open for
    `reset_seconds`, then lets a single probe through."""

    def __init__(self, threshold: int = 3, reset_seconds: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold = threshold
        self.reset_seconds = reset_seconds
        self._clock = clock
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self._clock() - self.opened_at >= self.reset_seconds:
            return "half-open"
        return "open"

    def call(self, fn: Callable, *args, **kwargs):
        if self.state == "open":
            raise CircuitOpen("circuit open")
        try:
            result = fn(*args, **kwargs)
        except Exception:
            self.failures += 1
            if self.failures >= self.threshold:
                self.opened_at = self._clock()
            raise
        else:
            self.failures = 0
            self.opened_at = None
            return result


@dataclass
class ModelReply:
    payload: dict
    latency_ms: float
    source: str = "model"


class ModelClient:
    """Wraps a chatty model behind structured JSON, with a circuit breaker and
    schema validation. Callers get either a validated dict or a CircuitOpen /
    ToolError / SchemaError they can fall back from."""

    def __init__(self, transport: Callable[[dict], str] | None = None,
                 breaker: CircuitBreaker | None = None) -> None:
        self.transport = transport or _default_transport
        self.breaker = breaker or CircuitBreaker()
        self.calls = 0
        self.fallbacks = 0

    def structured(self, prompt: dict, required: tuple[str, ...]) -> ModelReply:
        started = time.perf_counter()
        raw = self.breaker.call(self.transport, prompt)
        latency = (time.perf_counter() - started) * 1000
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SchemaError(f"model returned non-JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise SchemaError("model returned a non-object")
        require(payload, *required)
        self.calls += 1
        return ModelReply(payload=payload, latency_ms=latency)


def _default_transport(prompt: dict) -> str:
    """Deterministic stand-in for a hosted model, so the demo runs offline.

    It reads the same facts the real prompt would carry and returns the same
    JSON shape, which is what the schema validation is testing against.
    """
    stage = prompt.get("stage", Stage.FRIENDLY.value)
    customer = prompt.get("customer", "there")
    amount = prompt.get("amount_display", "the amount")
    invoice_id = prompt.get("invoice_id", "")
    days_late = int(prompt.get("days_late", 0))
    subject = {
        Stage.FRIENDLY.value: f"Quick check on invoice {invoice_id}",
        Stage.FIRM.value: f"Invoice {invoice_id} is now {days_late} days past due",
        Stage.FINAL.value: f"Final notice: invoice {invoice_id}",
    }.get(stage, f"Invoice {invoice_id}")
    opener = {
        Stage.FRIENDLY.value: f"Hi {customer}, just making sure invoice {invoice_id} reached the right inbox.",
        Stage.FIRM.value: f"Hi {customer}, invoice {invoice_id} for {amount} is {days_late} days past its due date.",
        Stage.FINAL.value: f"Hi {customer}, this is a final reminder that invoice {invoice_id} for {amount} remains unpaid.",
    }.get(stage, f"Hi {customer}, a note about invoice {invoice_id}.")
    body = (
        f"{opener}\n\n"
        f"If it is already scheduled, thank you, and please ignore this note. "
        f"If something about it needs fixing, reply and we will sort it out today.\n\n"
        f"Reference: {invoice_id}\n"
    )
    return json.dumps({"subject": subject, "body": body})


class Mailer:
    """An outbound channel. The demo writes to an in-memory outbox; a real
    deployment would swap in SMTP or an ESP here and nothing else would change."""

    def __init__(self) -> None:
        self.outbox: list[dict] = []

    def send(self, to: str, subject: str, body: str) -> None:
        if not to or "@" not in to:
            raise ToolError(f"bad recipient: {to!r}")
        self.outbox.append({"to": to, "subject": subject, "body": body})


class Ledger:
    """Read-only view of settled money. Kept behind a tool so the matcher never
    talks to the database directly."""

    def __init__(self, store) -> None:
        self.store = store

    def credits_for(self, invoice: Invoice) -> list:
        return [c for c in self.store.credits() if c.currency == invoice.currency]


def template_draft(invoice: Invoice, stage: Stage, today: date) -> Draft:
    """The floor the system never falls below: a correct, plain message that
    needs no model at all."""
    late = invoice.days_late(today)
    amount = money(invoice.outstanding_minor, invoice.currency)
    subject = {
        Stage.FRIENDLY: f"Invoice {invoice.invoice_id} - a quick check",
        Stage.FIRM: f"Invoice {invoice.invoice_id} is {late} days past due",
        Stage.FINAL: f"Final reminder: invoice {invoice.invoice_id}",
    }.get(stage, f"Invoice {invoice.invoice_id}")
    body = (
        f"Hello {invoice.customer},\n\n"
        f"Our records show invoice {invoice.invoice_id} for {amount} was due on "
        f"{invoice.due_on.isoformat()} and is still open.\n\n"
        f"If payment is already on its way, please ignore this message. "
        f"If there is a problem with the invoice, reply and we will fix it.\n\n"
        f"Reference: {invoice.invoice_id}\n"
    )
    return Draft(invoice_id=invoice.invoice_id, stage=stage, subject=subject, body=body,
                 source="template")


def money(minor: int, currency: str = "INR") -> str:
    symbol = {"INR": "Rs ", "USD": "$", "EUR": "EUR "}.get(currency, currency + " ")
    return f"{symbol}{minor / 100:,.2f}"
