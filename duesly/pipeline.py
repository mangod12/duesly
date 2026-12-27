"""One invoice, end to end: reconcile, decide, write, send, record.

The pipeline is deliberately boring and linear. All the intelligence sits in
the agents, and all the judgement about whether an action is allowed sits in
the supervisor, so the control flow can be read in one screen.
"""

from __future__ import annotations

from datetime import date

from .agents import Composer, Matcher, Supervisor
from .models import STAGE_ORDER, Decision, Invoice, InvoiceState, Stage, idempotency_key
from .store import Store
from .tools import Ledger, Mailer


def process_invoice(store: Store, invoice_id: str, today: date, hour: int,
                    supervisor: Supervisor, composer: Composer, mailer: Mailer,
                    matcher: Matcher | None = None, ledger: Ledger | None = None,
                    intended_stage: Stage | None = None) -> dict:
    """`intended_stage` is the stage this task was created to send. It has to
    come from the task, not from the invoice, because a task that runs twice
    would otherwise see the stage its own first run already advanced and send
    the next, firmer reminder by mistake."""
    invoice = store.get_invoice(invoice_id)
    if invoice is None:
        raise KeyError(invoice_id)
    matcher = matcher or Matcher()
    ledger = ledger or Ledger(store)
    store.audit("pipeline", "invoice.loaded", invoice_id,
                detail={"outstanding": invoice.outstanding_minor, "stage": invoice.stage.value})

    # 1. Has it already been paid? Reconcile first: a reminder for settled money
    #    is the single most embarrassing failure this system can have.
    result = matcher.run(invoice, ledger.credits_for(invoice))
    if result.match:
        _apply_payment(store, invoice, result)
        store.audit("matcher", "payment.matched", invoice_id, result.reason,
                    {"credit": result.match.credit_id, "confidence": result.match.confidence})
        if invoice.state is InvoiceState.PAID:
            return {"invoice_id": invoice_id, "action": "settled", "reason": "paid in full"}
    elif result.considered:
        store.audit("matcher", "payment.unmatched", invoice_id, result.reason)

    # 2. May a reminder leave at all?
    decision: Decision = supervisor.decide(invoice, today, hour)
    store.audit("supervisor", "reminder.allowed" if decision.allow else "reminder.blocked",
                invoice_id, decision.reason, {"stage": decision.stage.value, "findings": decision.findings})
    if not decision.allow:
        if decision.stage is Stage.ESCALATED:
            store.audit("supervisor", "escalated", invoice_id, decision.reason)
            return {"invoice_id": invoice_id, "action": "escalated", "reason": decision.reason}
        return {"invoice_id": invoice_id, "action": "blocked", "reason": decision.reason}

    # 3. Write it, with the template floor under the model.
    target = intended_stage or decision.stage
    if intended_stage is not None and STAGE_ORDER.index(invoice.stage) >= STAGE_ORDER.index(intended_stage):
        store.audit("pipeline", "send.duplicate_suppressed", invoice_id,
                    f"invoice already at {invoice.stage.value}, task wanted {intended_stage.value}")
        return {"invoice_id": invoice_id, "action": "duplicate_suppressed",
                "reason": "stage already sent"}
    draft = composer.run(invoice, target, today)

    # 4. Send exactly once. The key is (invoice, stage, day): a retry after a
    #    crash replays the task and finds the key already spent.
    key = idempotency_key(invoice.invoice_id, target, today)
    first = store.record_send(key, invoice.invoice_id, target, today, draft.subject, draft.body)
    if not first:
        store.audit("pipeline", "send.duplicate_suppressed", invoice_id, "idempotency key already spent",
                    {"key": key})
        return {"invoice_id": invoice_id, "action": "duplicate_suppressed", "reason": "already sent today"}

    mailer.send(invoice.customer_email, draft.subject, draft.body)
    invoice.stage = target
    invoice.reminders_sent += 1
    invoice.last_reminder_on = today
    store.update_invoice(invoice)
    store.audit("mailer", "reminder.sent", invoice_id, f"stage {target.value}",
                {"source": draft.source, "subject": draft.subject, "key": key})
    return {"invoice_id": invoice_id, "action": "sent", "stage": target.value,
            "source": draft.source, "subject": draft.subject}


def _apply_payment(store: Store, invoice: Invoice, result) -> None:
    match = result.match
    invoice.paid_minor = min(invoice.paid_minor + match.amount_minor, invoice.amount_minor)
    if invoice.paid_minor >= invoice.amount_minor:
        invoice.state = InvoiceState.PAID
    elif invoice.paid_minor > 0:
        invoice.state = InvoiceState.PARTIAL
    store.update_invoice(invoice)
