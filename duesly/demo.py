"""Offline end-to-end run on a synthetic book of invoices.

`python3 -m duesly.demo` prints what the system did to every invoice and the
metrics that matter: reminders sent, reminders correctly withheld (and why),
money matched, and tasks that had to be retried or dead-lettered.
"""

from __future__ import annotations

import json
from datetime import date

from .agents import Composer, Matcher, Policy, Supervisor
from .models import Credit, Invoice, InvoiceState, Stage
from .store import Store
from .tools import CircuitBreaker, Mailer, ModelClient, ToolError
from .worker import Worker, invoice_handler

TODAY = date(2026, 12, 29)   # a Tuesday, inside the sending window
HOUR = 11


def build_book(store: Store) -> None:
    rows = [
        # invoice_id, customer, email, amount(minor), terms, issued, state, extras
        ("INV-1001", "Ravi Traders", "accounts@ravitraders.example", 4_50_000, 15, date(2026, 12, 1), {}),
        ("INV-1002", "Sunrise Interiors", "billing@sunriseinteriors.example", 1_20_000, 30, date(2026, 11, 20), {}),
        ("INV-1003", "Kaveri Textiles", "pay@kaveritextiles.example", 9_90_000, 15, date(2026, 12, 5), {}),
        ("INV-1004", "Blue Pine Cafe", "owner@bluepine.example", 65_000, 15, date(2026, 11, 10), {"dispute_note": "claims two crates were short"}),
        ("INV-1005", "Metro Hardware", "metro.hardware@example.com", 2_10_000, 30, date(2026, 11, 1), {"opted_out": True}),
        ("INV-1006", "Anand & Sons", "anand.sons@example.com", 8_000, 15, date(2026, 12, 1), {}),
        ("INV-1007", "Silverline Optics", "ap@silverline.example", 60_00_000, 30, date(2026, 11, 15), {}),
        ("INV-1008", "Green Field Seeds", "greenfield@example.com", 3_40_000, 15, date(2026, 12, 2), {"reminders_sent": 3, "stage": Stage.FINAL, "last_reminder_on": date(2026, 12, 20)}),
        ("INV-1009", "Prakash Electricals", "prakash.elec@example.com", 1_75_000, 15, date(2026, 12, 10), {}),
        ("INV-1010", "Nila Garments", "nila@example.com", 2_80_000, 30, date(2026, 11, 25), {}),
        ("INV-1011", "Coastal Freight", "billing@coastalfreight.example", 5_60_000, 15, date(2026, 12, 3), {}),
        ("INV-1012", "Orbit Stationers", "orbit@example.com", 95_000, 15, date(2026, 12, 12), {}),
    ]
    for invoice_id, customer, email, amount, terms, issued, extras in rows:
        inv = Invoice(
            invoice_id=invoice_id, customer=customer, customer_email=email,
            amount_minor=amount, currency="INR", issued_on=issued, terms_days=terms,
            reference=extras.get("reference", invoice_id.replace("INV-", "REF")),
            dispute_note=extras.get("dispute_note", ""),
            opted_out=extras.get("opted_out", False),
            reminders_sent=extras.get("reminders_sent", 0),
            stage=extras.get("stage", Stage.NONE),
            last_reminder_on=extras.get("last_reminder_on"),
        )
        store.add_invoice(inv)

    credits = [
        Credit("CR-1", "Ravi Traders", 4_50_000, "INR", date(2026, 12, 18), "REF1001"),
        Credit("CR-2", "Sunrise Interiors", 60_000, "INR", date(2026, 12, 22), "REF1002"),
        Credit("CR-3", "Nila Garments", 2_80_000, "INR", date(2026, 12, 24), ""),
        Credit("CR-4", "Coastal Freight", 5_60_000, "INR", date(2026, 12, 26), "REF1011"),
        Credit("CR-5", "Unknown Payer", 1_00_000, "INR", date(2026, 12, 27), ""),
    ]
    for c in credits:
        store.add_credit(c)


def flaky_transport(prompt: dict) -> str:
    """Stands in for a model that is up for most calls and down for some, so the
    demo exercises the fallback path without needing the network."""
    from .tools import _default_transport

    if prompt.get("invoice_id", "") in {"INV-1003", "INV-1009", "INV-1012"}:
        raise ToolError("upstream 503")
    return _default_transport(prompt)


def run(verbose: bool = True) -> dict:
    store = Store(":memory:")
    build_book(store)

    from .models import next_stage

    for inv in store.invoices():
        store.enqueue("process_invoice",
                      {"invoice_id": inv.invoice_id, "stage": next_stage(inv.stage).value})

    mailer = Mailer()
    model = ModelClient(transport=flaky_transport, breaker=CircuitBreaker(threshold=2, reset_seconds=0))
    composer = Composer(model=model)
    supervisor = Supervisor(Policy())

    worker = Worker(store, owner="demo-worker", backoff_base=1.0, sleep=lambda s: None)
    worker.register("process_invoice", invoice_handler(store, TODAY, HOUR, supervisor, composer, mailer))
    stats = worker.drain()

    outcomes = {}
    for row in store.audit_rows():
        if row["action"] in {"reminder.sent", "reminder.blocked", "escalated", "send.duplicate_suppressed", "payment.matched"}:
            outcomes.setdefault(row["invoice_id"], []).append((row["action"], row["reason"]))

    summary = {
        "invoices": len(store.invoices()),
        "reminders_sent": len(store.sends()),
        "tasks": store.task_counts(),
        "dead": len(store.dead_tasks()),
        "model_calls": model.calls,
        "template_fallbacks": model.fallbacks,
        "worker": {"processed": stats.processed, "succeeded": stats.succeeded,
                   "retried": stats.retried, "dead": stats.dead, "errors": stats.errors},
        "settled": [i.invoice_id for i in store.invoices() if i.state is InvoiceState.PAID],
        "partial": [i.invoice_id for i in store.invoices() if i.state is InvoiceState.PARTIAL],
        "outcomes": outcomes,
        "audit_rows": len(store.audit_rows()),
    }

    if verbose:
        print(f"Duesly demo - {TODAY.isoformat()} {HOUR:02d}:00, {summary['invoices']} invoices\n")
        for invoice_id, events in outcomes.items():
            inv = store.get_invoice(invoice_id)
            print(f"{invoice_id}  {inv.customer:<20} {inv.state.value:<8} stage={inv.stage.value}")
            for action, reason in events:
                print(f"    {action:<26} {reason}")
        print("\nmetrics")
        print(json.dumps({k: summary[k] for k in
                          ("reminders_sent", "tasks", "dead", "model_calls", "template_fallbacks", "worker",
                           "settled", "partial", "audit_rows")}, indent=2))
    store.close()
    return summary


if __name__ == "__main__":
    run()
