"""Four agents, each with one job and a structured contract.

ingest  -> turns a raw invoice row into a validated Invoice
match   -> reconciles bank credits against one invoice
compose -> writes the reminder, with a template floor when the model fails
supervisor -> decides whether the reminder may leave at all, and why
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .models import (
    Credit, Decision, Draft, Invoice, InvoiceState, Match, SchemaError, Stage,
    next_stage, require,
)
from .store import Store
from .tools import CircuitOpen, ModelClient, SchemaError as _SchemaError, ToolError, money, template_draft


class Ingest:
    name = "ingest"

    def run(self, row: dict) -> Invoice:
        require(row, "invoice_id", "customer", "customer_email", "amount_minor", "currency", "issued_on", "terms_days")
        amount = int(row["amount_minor"])
        if amount <= 0:
            raise SchemaError("amount_minor must be positive")
        terms = int(row["terms_days"])
        if terms < 0 or terms > 180:
            raise SchemaError("terms_days out of range")
        return Invoice(
            invoice_id=str(row["invoice_id"]),
            customer=str(row["customer"]),
            customer_email=str(row["customer_email"]),
            amount_minor=amount,
            currency=str(row["currency"]),
            issued_on=row["issued_on"] if isinstance(row["issued_on"], date) else date.fromisoformat(str(row["issued_on"])),
            terms_days=terms,
            reference=str(row.get("reference", "")),
        )


@dataclass
class MatchResult:
    match: Match | None
    considered: int
    reason: str


class Matcher:
    """Deterministic reconciliation. A wrong match is worse than no match, so
    anything under the confidence floor is handed to a human instead."""

    name = "match"
    floor = 0.6

    def run(self, invoice: Invoice, credits: list[Credit]) -> MatchResult:
        outstanding = invoice.outstanding_minor
        if outstanding <= 0:
            return MatchResult(None, 0, "nothing outstanding")
        candidates = [c for c in credits if c.currency == invoice.currency]
        best: Match | None = None
        for c in candidates:
            ref_hit = bool(invoice.reference) and c.reference.upper() == invoice.reference.upper()
            payer_hit = _similar(c.payer, invoice.customer)
            if ref_hit and c.amount_minor >= outstanding:
                conf, why = 0.99, "reference and full amount"
            elif payer_hit and c.amount_minor == outstanding:
                conf, why = 0.92, "payer and exact amount"
            elif ref_hit:
                conf, why = 0.85, "reference match, amount differs"
            elif payer_hit and 0 < c.amount_minor < outstanding:
                conf, why = 0.7, "payer match, part payment"
            else:
                continue
            if best is None or conf > best.confidence:
                best = Match(credit_id=c.credit_id, invoice_id=invoice.invoice_id,
                             amount_minor=c.amount_minor, confidence=conf, reason=why)
        if best is None:
            return MatchResult(None, len(candidates), "no credit matched payer or reference")
        if best.confidence < self.floor:
            return MatchResult(None, len(candidates), f"best match below floor ({best.confidence:.2f})")
        return MatchResult(best, len(candidates), best.reason)


class Composer:
    name = "compose"

    def __init__(self, model: ModelClient | None = None) -> None:
        self.model = model or ModelClient()

    def run(self, invoice: Invoice, stage: Stage, today: date) -> Draft:
        prompt = {
            "task": "write a payment reminder",
            "invoice_id": invoice.invoice_id,
            "customer": invoice.customer,
            "stage": stage.value,
            "amount_display": money(invoice.outstanding_minor, invoice.currency),
            "days_late": invoice.days_late(today),
            "rules": ["no threats", "no legal language", "one clear ask", "under 120 words"],
        }
        try:
            reply = self.model.structured(prompt, required=("subject", "body"))
        except (CircuitOpen, ToolError, _SchemaError):
            self.model.fallbacks += 1
            return template_draft(invoice, stage, today)
        subject = str(reply.payload["subject"]).strip()
        body = str(reply.payload["body"]).strip()
        if not subject or len(body) < 40:
            self.model.fallbacks += 1
            return template_draft(invoice, stage, today)
        return Draft(invoice_id=invoice.invoice_id, stage=stage, subject=subject, body=body, source="model")


@dataclass
class Policy:
    max_reminders: int = 3
    min_gap_days: int = 3
    quiet_hours: tuple[int, int] = (9, 18)   # local sending window, inclusive start
    weekdays_only: bool = True
    amount_floor_minor: int = 10_000          # don't chase trivial balances
    escalate_above_minor: int = 50_000_00     # large balances get a human


class Supervisor:
    """The only place that decides whether an action leaves the system. Every
    refusal carries a reason, and the reason is what the audit trail shows."""

    name = "supervisor"

    def __init__(self, policy: Policy | None = None) -> None:
        self.policy = policy or Policy()

    def decide(self, invoice: Invoice, today: date, hour: int) -> Decision:
        p = self.policy
        findings: list[str] = []
        if invoice.state is InvoiceState.PAID:
            return Decision(invoice.invoice_id, False, invoice.stage, "invoice already settled")
        if invoice.state is InvoiceState.DISPUTED or invoice.dispute_note:
            findings.append(f"dispute: {invoice.dispute_note or 'flagged'}")
            return Decision(invoice.invoice_id, False, Stage.ESCALATED,
                            "disputed invoice goes to a human, never a robot", findings)
        if invoice.opted_out:
            return Decision(invoice.invoice_id, False, invoice.stage, "customer asked not to be contacted")
        if invoice.outstanding_minor <= 0:
            return Decision(invoice.invoice_id, False, invoice.stage, "nothing outstanding")
        if invoice.days_late(today) <= 0:
            return Decision(invoice.invoice_id, False, invoice.stage, "not due yet")
        if invoice.reminders_sent >= p.max_reminders:
            return Decision(invoice.invoice_id, False, Stage.ESCALATED,
                            f"reminder cap reached ({p.max_reminders})", ["cap"])
        if invoice.outstanding_minor < p.amount_floor_minor:
            return Decision(invoice.invoice_id, False, invoice.stage,
                            "below the amount floor, not worth a chase")
        if invoice.last_reminder_on and (today - invoice.last_reminder_on).days < p.min_gap_days:
            return Decision(invoice.invoice_id, False, invoice.stage,
                            f"last reminder {invoice.last_reminder_on.isoformat()} is inside the {p.min_gap_days}-day gap")
        if p.weekdays_only and today.weekday() > 5:
            return Decision(invoice.invoice_id, False, invoice.stage, "weekend, holds until Monday")
        start, end = p.quiet_hours
        if not (start <= hour < end):
            return Decision(invoice.invoice_id, False, invoice.stage,
                            f"outside the {start:02d}:00-{end:02d}:00 sending window")
        stage = next_stage(invoice.stage)
        if invoice.outstanding_minor >= p.escalate_above_minor:
            findings.append("large balance")
            return Decision(invoice.invoice_id, False, Stage.ESCALATED,
                            "balance above the human-review threshold", findings)
        return Decision(invoice.invoice_id, True, stage, "eligible for the next reminder", findings)


def _similar(a: str, b: str) -> bool:
    a2 = "".join(ch for ch in a.lower() if ch.isalnum())
    b2 = "".join(ch for ch in b.lower() if ch.isalnum())
    if not a2 or not b2:
        return False
    return a2 == b2 or a2 in b2 or b2 in a2
