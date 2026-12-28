"""Run a whole book through the pipeline, in memory, from what the caller posts.

Nothing here touches a file or a database that outlives the request: the book
arrives in the request, the run happens in an in-memory store, and the result
goes back in the response. That makes the demo honest on a serverless host,
where there is nowhere durable to keep state anyway.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from .agents import Composer, Matcher, Policy, Supervisor
from .models import Credit, Invoice, InvoiceState, SchemaError, Stage
from .store import Store
from .tools import CircuitBreaker, Mailer, ModelClient, ToolError, _default_transport
from .worker import Worker, invoice_handler

BOOK_PATH = Path(__file__).with_name("book.json")
MAX_INVOICES = 200
MAX_CREDITS = 500


def load_book(path: Path | str = BOOK_PATH) -> dict:
    return json.loads(Path(path).read_text())


def _invoice(row: dict) -> Invoice:
    try:
        issued = date.fromisoformat(str(row["issued_on"]))
        stage = Stage(row.get("stage", "none"))
        last = row.get("last_reminder_on")
        return Invoice(
            invoice_id=str(row["invoice_id"]),
            customer=str(row["customer"]),
            customer_email=str(row["customer_email"]),
            amount_minor=int(row["amount_minor"]),
            currency=str(row.get("currency", "INR")),
            issued_on=issued,
            terms_days=int(row["terms_days"]),
            reference=str(row.get("reference", "")),
            opted_out=bool(row.get("opted_out", False)),
            dispute_note=str(row.get("dispute_note", "")),
            reminders_sent=int(row.get("reminders_sent", 0)),
            stage=stage,
            last_reminder_on=date.fromisoformat(str(last)) if last else None,
        )
    except (KeyError, ValueError) as exc:
        raise SchemaError(f"invoice {row.get('invoice_id', '?')}: {exc}") from exc


def _credit(row: dict) -> Credit:
    try:
        return Credit(
            credit_id=str(row["credit_id"]),
            payer=str(row["payer"]),
            amount_minor=int(row["amount_minor"]),
            currency=str(row.get("currency", "INR")),
            value_date=date.fromisoformat(str(row["value_date"])),
            reference=str(row.get("reference", "")),
        )
    except (KeyError, ValueError) as exc:
        raise SchemaError(f"credit {row.get('credit_id', '?')}: {exc}") from exc


def validate_book(book: dict) -> tuple[list[dict], list[dict]]:
    if not isinstance(book, dict):
        raise SchemaError("the request body must be an object")
    invoices = book.get("invoices") or []
    credits = book.get("credits") or []
    if not isinstance(invoices, list) or not isinstance(credits, list):
        raise SchemaError("invoices and credits must be arrays")
    if not invoices:
        raise SchemaError("no invoices to run")
    if len(invoices) > MAX_INVOICES or len(credits) > MAX_CREDITS:
        raise SchemaError(f"too large: at most {MAX_INVOICES} invoices and {MAX_CREDITS} credits")
    return invoices, credits


def flaky_transport(flaky_ids: set[str]):
    """A model that is up for most calls and down for a few, so one run shows
    both the model-written and the template-written reminders."""

    def transport(prompt: dict) -> str:
        if prompt.get("invoice_id") in flaky_ids:
            raise ToolError("upstream 503")
        return _default_transport(prompt)

    return transport


def run_book(book: dict, today: date | None = None, hour: int = 11) -> dict:
    invoices_raw, credits_raw = validate_book(book)
    today = today or _as_of(book)
    store = Store(":memory:")
    for row in invoices_raw:
        store.add_invoice(_invoice(row))
    for row in credits_raw:
        store.add_credit(_credit(row))

    for inv in store.invoices():
        store.enqueue("process_invoice",
                      {"invoice_id": inv.invoice_id, "stage": _next_stage_value(inv.stage)})

    mailer = Mailer()
    model = ModelClient(transport=flaky_transport(set(book.get("flaky_invoices") or [])),
                        breaker=CircuitBreaker(threshold=2, reset_seconds=0))
    worker = Worker(store, owner="request", backoff_base=1.0, sleep=lambda s: None)
    worker.register("process_invoice",
                    invoice_handler(store, today, hour, Supervisor(Policy()),
                                    Composer(model=model), mailer))
    stats = worker.drain()

    audit = store.audit_rows()
    result = {
        "run": {
            "today": today.isoformat(),
            "hour": hour,
            "label": book.get("label", ""),
            "processed": stats.processed,
            "succeeded": stats.succeeded,
            "retried": stats.retried,
            "dead": stats.dead,
            "model_calls": model.calls,
            "template_fallbacks": model.fallbacks,
        },
        "invoices": [_invoice_view(store, inv, today) for inv in store.invoices()],
        "reminders": store.sends(),
        "outbox": mailer.outbox,
        "audit": audit,
        "metrics": {
            "reminders_sent": len(store.sends()),
            "settled": sum(1 for i in store.invoices() if i.state is InvoiceState.PAID),
            "partial": sum(1 for i in store.invoices() if i.state is InvoiceState.PARTIAL),
            "escalated": sum(1 for row in audit if row["action"] == "escalated"),
            "blocked": sum(1 for row in audit if row["action"] == "reminder.blocked"),
            "dead_tasks": len(store.dead_tasks()),
            "audit_rows": len(audit),
        },
    }
    store.close()
    return result


def _as_of(book: dict) -> date:
    stamp = book.get("as_of")
    if isinstance(stamp, str) and stamp:
        try:
            return datetime.fromisoformat(stamp).date()
        except ValueError:
            pass
    return date(2026, 12, 29)


def _next_stage_value(stage: Stage) -> str:
    from .models import next_stage

    return next_stage(stage).value


def _invoice_view(store: Store, invoice: Invoice, today: date) -> dict:
    events = [row for row in store.audit_rows(invoice.invoice_id)
              if row["action"] in {"reminder.sent", "reminder.blocked", "escalated",
                                   "send.duplicate_suppressed", "payment.matched",
                                   "payment.unmatched"}]
    return {
        "invoice_id": invoice.invoice_id,
        "customer": invoice.customer,
        "amount_minor": invoice.amount_minor,
        "outstanding_minor": invoice.outstanding_minor,
        "due_on": invoice.due_on.isoformat(),
        "days_late": invoice.days_late(today),
        "state": invoice.state.value,
        "stage": invoice.stage.value,
        "reminders_sent": invoice.reminders_sent,
        "events": [{"action": row["action"], "reason": row["reason"]} for row in events],
    }
