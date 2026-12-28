"""The tests exist to hold up the claims the submission makes: idempotent
sends, crash-safe leases, backoff and dead-lettering, a template floor under a
broken model, and a supervisor that refuses for a stated reason.
"""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from duesly.agents import Composer, Ingest, Matcher, Policy, Supervisor
from duesly.models import (
    Credit, Invoice, InvoiceState, SchemaError, Stage, idempotency_key,
)
from duesly.pipeline import process_invoice
from duesly.store import Store
from duesly.tools import CircuitBreaker, CircuitOpen, Mailer, ModelClient, ToolError, template_draft
from duesly.worker import Worker, invoice_handler

TODAY = date(2026, 12, 29)   # Tuesday
HOUR = 11


def make_invoice(**over) -> Invoice:
    base = dict(
        invoice_id="INV-1", customer="Ravi Traders", customer_email="a@b.example",
        amount_minor=1_00_000, currency="INR", issued_on=date(2026, 11, 20),
        terms_days=15, reference="REF1",
    )
    base.update(over)
    return Invoice(**base)


def fresh_store(*invoices: Invoice) -> Store:
    store = Store(":memory:")
    for inv in invoices or (make_invoice(),):
        store.add_invoice(inv)
    return store


class TestIngest(unittest.TestCase):
    def test_rejects_zero_amount(self):
        with self.assertRaises(SchemaError):
            Ingest().run({"invoice_id": "X", "customer": "C", "customer_email": "c@d.e",
                          "amount_minor": 0, "currency": "INR", "issued_on": "2026-12-01", "terms_days": 15})

    def test_rejects_missing_field(self):
        with self.assertRaises(SchemaError):
            Ingest().run({"invoice_id": "X"})

    def test_accepts_a_good_row(self):
        inv = Ingest().run({"invoice_id": "X", "customer": "C", "customer_email": "c@d.e",
                            "amount_minor": 5000, "currency": "INR", "issued_on": "2026-12-01", "terms_days": 15})
        self.assertEqual(inv.due_on, date(2026, 12, 16))


class TestMatcher(unittest.TestCase):
    def test_reference_and_full_amount(self):
        inv = make_invoice()
        res = Matcher().run(inv, [Credit("c1", "someone else", 1_00_000, "INR", TODAY, "REF1")])
        self.assertIsNotNone(res.match)
        self.assertGreater(res.match.confidence, 0.95)

    def test_payer_and_exact_amount(self):
        inv = make_invoice(reference="")
        res = Matcher().run(inv, [Credit("c1", "Ravi Traders", 1_00_000, "INR", TODAY, "")])
        self.assertIsNotNone(res.match)
        self.assertEqual(res.match.reason, "payer and exact amount")

    def test_part_payment(self):
        inv = make_invoice(reference="")
        res = Matcher().run(inv, [Credit("c1", "Ravi Traders", 40_000, "INR", TODAY, "")])
        self.assertIsNotNone(res.match)
        self.assertLess(res.match.amount_minor, inv.outstanding_minor)

    def test_stranger_credit_is_not_matched(self):
        inv = make_invoice()
        res = Matcher().run(inv, [Credit("c1", "Totally Different Co", 1_00_000, "INR", TODAY, "")])
        self.assertIsNone(res.match)

    def test_wrong_currency_is_ignored(self):
        inv = make_invoice()
        res = Matcher().run(inv, [Credit("c1", "Ravi Traders", 1_00_000, "USD", TODAY, "")])
        self.assertIsNone(res.match)


class TestSupervisor(unittest.TestCase):
    def setUp(self):
        self.sup = Supervisor(Policy())

    def test_allows_a_normal_late_invoice(self):
        d = self.sup.decide(make_invoice(), TODAY, HOUR)
        self.assertTrue(d.allow)
        self.assertEqual(d.stage, Stage.FRIENDLY)

    def test_paid_is_never_chased(self):
        d = self.sup.decide(make_invoice(state=InvoiceState.PAID), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertIn("settled", d.reason)

    def test_dispute_escalates_instead_of_sending(self):
        d = self.sup.decide(make_invoice(dispute_note="short delivery"), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertEqual(d.stage, Stage.ESCALATED)

    def test_opt_out_is_respected(self):
        d = self.sup.decide(make_invoice(opted_out=True), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertIn("not to be contacted", d.reason)

    def test_cap_escalates(self):
        d = self.sup.decide(make_invoice(reminders_sent=3), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertEqual(d.stage, Stage.ESCALATED)

    def test_min_gap_blocks_a_second_nudge(self):
        d = self.sup.decide(make_invoice(reminders_sent=1, stage=Stage.FRIENDLY,
                                         last_reminder_on=TODAY - timedelta(days=1)), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertIn("gap", d.reason)

    def test_quiet_hours(self):
        d = self.sup.decide(make_invoice(), TODAY, 22)
        self.assertFalse(d.allow)
        self.assertIn("window", d.reason)

    def test_weekend_holds(self):
        sunday = date(2026, 12, 27)
        d = self.sup.decide(make_invoice(issued_on=date(2026, 11, 1)), sunday, HOUR)
        self.assertFalse(d.allow)
        self.assertIn("weekend", d.reason)

    def test_small_balance_is_left_alone(self):
        d = self.sup.decide(make_invoice(amount_minor=5_000), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertIn("floor", d.reason)

    def test_large_balance_goes_to_a_human(self):
        d = self.sup.decide(make_invoice(amount_minor=60_00_000), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertEqual(d.stage, Stage.ESCALATED)

    def test_not_due_yet(self):
        d = self.sup.decide(make_invoice(issued_on=TODAY, terms_days=30), TODAY, HOUR)
        self.assertFalse(d.allow)
        self.assertIn("not due", d.reason)


class TestIdempotency(unittest.TestCase):
    def test_replay_sends_once(self):
        """The gap rule alone would hide a duplicate; this uses a policy with no
        gap so the replay actually reaches the send path and the key stops it."""
        store = fresh_store()
        mailer = Mailer()
        sup, comp = Supervisor(Policy(min_gap_days=0)), Composer()
        first = process_invoice(store, "INV-1", TODAY, HOUR, sup, comp, mailer,
                                intended_stage=Stage.FRIENDLY)
        second = process_invoice(store, "INV-1", TODAY, HOUR, sup, comp, mailer,
                                 intended_stage=Stage.FRIENDLY)
        self.assertEqual(first["action"], "sent")
        self.assertEqual(second["action"], "duplicate_suppressed")
        self.assertEqual(len(mailer.outbox), 1)
        self.assertEqual(len(store.sends()), 1)

    def test_crashed_worker_replay_does_not_double_send(self):
        """A lease that expires mid-task means the task runs twice. The second
        run must not send a second email."""
        from datetime import datetime, timedelta as td

        store = fresh_store()
        mailer = Mailer()
        store.enqueue("process_invoice", {"invoice_id": "INV-1", "stage": "friendly"})
        sup, comp = Supervisor(Policy(min_gap_days=0)), Composer()

        first = store.lease("worker-a", lease_seconds=1)
        process_invoice(store, "INV-1", TODAY, HOUR, sup, comp, mailer,
                        intended_stage=Stage.FRIENDLY)                     # sends, then dies
        later = datetime.fromisoformat(first["created_at"]) + td(seconds=10)
        second = store.lease("worker-b", lease_seconds=1, now=later)
        self.assertIsNotNone(second, "expired lease must be reclaimable")
        out = process_invoice(store, "INV-1", TODAY, HOUR, sup, comp, mailer,
                              intended_stage=Stage.FRIENDLY)
        self.assertEqual(out["action"], "duplicate_suppressed")
        self.assertEqual(len(mailer.outbox), 1)

    def test_key_is_per_stage_and_day(self):
        a = idempotency_key("INV-1", Stage.FRIENDLY, TODAY)
        b = idempotency_key("INV-1", Stage.FIRM, TODAY)
        c = idempotency_key("INV-1", Stage.FRIENDLY, TODAY + timedelta(days=1))
        self.assertEqual(len({a, b, c}), 3)

    def test_next_stage_never_goes_backwards(self):
        from duesly.models import next_stage
        self.assertEqual(next_stage(Stage.NONE), Stage.FRIENDLY)
        self.assertEqual(next_stage(Stage.FRIENDLY), Stage.FIRM)
        self.assertEqual(next_stage(Stage.FINAL), Stage.ESCALATED)


class TestModelFallback(unittest.TestCase):
    def test_broken_model_still_produces_a_draft(self):
        def boom(_prompt):
            raise ToolError("upstream down")

        composer = Composer(model=ModelClient(transport=boom, breaker=CircuitBreaker(threshold=99)))
        draft = composer.run(make_invoice(), Stage.FRIENDLY, TODAY)
        self.assertEqual(draft.source, "template")
        self.assertIn("INV-1", draft.subject)

    def test_junk_json_is_rejected_then_falls_back(self):
        composer = Composer(model=ModelClient(transport=lambda p: "not json at all"))
        draft = composer.run(make_invoice(), Stage.FIRM, TODAY)
        self.assertEqual(draft.source, "template")

    def test_missing_field_is_a_schema_error(self):
        composer = Composer(model=ModelClient(transport=lambda p: '{"subject": "x"}'))
        draft = composer.run(make_invoice(), Stage.FIRM, TODAY)
        self.assertEqual(draft.source, "template")

    def test_circuit_opens_after_repeated_failures(self):
        def boom(_prompt):
            raise ToolError("down")

        breaker = CircuitBreaker(threshold=2, reset_seconds=60)
        model = ModelClient(transport=boom, breaker=breaker)
        for _ in range(2):
            with self.assertRaises(ToolError):
                model.structured({"task": "x"}, required=("subject", "body"))
        self.assertEqual(breaker.state, "open")
        with self.assertRaises(CircuitOpen):
            model.structured({"task": "x"}, required=("subject", "body"))

    def test_template_is_a_real_message(self):
        draft = template_draft(make_invoice(), Stage.FINAL, TODAY)
        self.assertGreater(len(draft.body), 80)
        self.assertIn("INV-1", draft.body)


class TestQueue(unittest.TestCase):
    def test_lease_expires_and_the_task_comes_back(self):
        store = fresh_store()
        store.enqueue("process_invoice", {"invoice_id": "INV-1"})
        first = store.lease("worker-a", lease_seconds=1)
        self.assertIsNotNone(first)
        self.assertIsNone(store.lease("worker-b", lease_seconds=1))       # still leased
        later = first["created_at"]
        from datetime import datetime, timedelta as td, timezone
        now = datetime.fromisoformat(later) + td(seconds=5)
        second = store.lease("worker-b", lease_seconds=1, now=now)
        self.assertIsNotNone(second, "an expired lease must be reclaimable")
        self.assertEqual(second["task_id"], first["task_id"])

    def test_backoff_then_dead_letter(self):
        from datetime import datetime, timedelta as td

        store = fresh_store()
        task_id = store.enqueue("process_invoice", {"invoice_id": "INV-1"}, max_attempts=2)
        first = store.lease("w", 1)
        self.assertEqual(store.fail(task_id, "boom"), "retry")
        self.assertIsNone(store.lease("w", 1))
        later = datetime.fromisoformat(first["created_at"]) + td(hours=1)
        self.assertIsNotNone(store.lease("w", 1, now=later))
        self.assertEqual(store.fail(task_id, "boom"), "dead")
        self.assertEqual(len(store.dead_tasks()), 1)
        self.assertEqual(store.task_counts().get("dead"), 1)

    def test_worker_survives_a_failing_task(self):
        store = fresh_store(make_invoice(invoice_id="INV-1"), make_invoice(invoice_id="INV-2"))
        store.enqueue("process_invoice", {"invoice_id": "INV-1"})
        store.enqueue("process_invoice", {"invoice_id": "MISSING"})
        worker = Worker(store, owner="w", backoff_base=1.0, sleep=lambda s: None)
        worker.register("process_invoice", invoice_handler(store, TODAY, HOUR, Supervisor(),
                                                           Composer(), Mailer()))
        stats = worker.drain()
        self.assertEqual(stats.processed, 2)
        self.assertEqual(stats.succeeded, 1)
        self.assertEqual(stats.retried, 1)

    def test_empty_queue_stops_the_loop(self):
        store = fresh_store()
        worker = Worker(store, owner="w", sleep=lambda s: None)
        stats = worker.drain()
        self.assertEqual(stats.processed, 0)


class TestPipeline(unittest.TestCase):
    def test_paid_invoice_is_skipped_and_marked(self):
        store = fresh_store()
        store.add_credit(Credit("c1", "Ravi Traders", 1_00_000, "INR", TODAY, "REF1"))
        mailer = Mailer()
        out = process_invoice(store, "INV-1", TODAY, HOUR, Supervisor(), Composer(), mailer)
        self.assertEqual(out["action"], "settled")
        self.assertEqual(store.get_invoice("INV-1").state, InvoiceState.PAID)
        self.assertEqual(mailer.outbox, [])

    def test_partial_payment_then_reminder(self):
        store = fresh_store()
        store.add_credit(Credit("c1", "Ravi Traders", 40_000, "INR", TODAY, ""))
        out = process_invoice(store, "INV-1", TODAY, HOUR, Supervisor(), Composer(), Mailer())
        self.assertEqual(store.get_invoice("INV-1").state, InvoiceState.PARTIAL)
        self.assertEqual(out["action"], "sent")

    def test_every_decision_is_audited(self):
        store = fresh_store()
        process_invoice(store, "INV-1", TODAY, HOUR, Supervisor(), Composer(), Mailer())
        actions = [r["action"] for r in store.audit_rows("INV-1")]
        self.assertIn("invoice.loaded", actions)
        self.assertIn("reminder.allowed", actions)
        self.assertIn("reminder.sent", actions)

    def test_blocked_invoice_sends_nothing(self):
        store = fresh_store(make_invoice(opted_out=True))
        mailer = Mailer()
        out = process_invoice(store, "INV-1", TODAY, HOUR, Supervisor(), Composer(), mailer)
        self.assertEqual(out["action"], "blocked")
        self.assertEqual(mailer.outbox, [])


class TestDemo(unittest.TestCase):
    def test_the_example_book_withholds_the_right_things(self):
        from duesly.demo import run

        result = run(verbose=False)
        metrics = result["metrics"]
        self.assertEqual(len(result["invoices"]), 12)
        self.assertEqual(metrics["dead_tasks"], 0)
        self.assertEqual(metrics["reminders_sent"], 4)
        self.assertEqual(metrics["settled"], 3)
        self.assertEqual(metrics["partial"], 1)
        self.assertEqual(metrics["escalated"], 3)
        self.assertGreater(result["run"]["template_fallbacks"], 0)
        # a disputed, an opted-out, a trivial and a capped invoice never get chased
        by_id = {i["invoice_id"]: i for i in result["invoices"]}
        for invoice_id in ("INV-1004", "INV-1005", "INV-1006", "INV-1008"):
            actions = [e["action"] for e in by_id[invoice_id]["events"]]
            self.assertNotIn("reminder.sent", actions, invoice_id)
            self.assertIn("reminder.blocked", actions, invoice_id)


if __name__ == "__main__":
    unittest.main()
