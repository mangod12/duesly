# Duesly

An autonomous receivables chaser for small suppliers. It watches a book of
invoices and a bank-credit feed, reconciles what has been paid, and sends the
next reminder only when a supervisor says it may, with the reason recorded.

Built for the Zyrelyx Global AI Hackathon (build window 1–31 December 2026).
Every line here was written inside that window; nothing was carried over from
an earlier project.

## The problem it is built around

A supplier with 200 open invoices does not lose money on the invoices nobody
wrote. It loses money on the ones nobody chased, and on the ones chased badly:
a second reminder for money that already arrived, a stern letter to a customer
who is disputing the delivery, a final notice on a Sunday morning.

The work is not writing the email. The work is deciding, for every invoice
every day, whether an email should exist at all, and being able to say why.

## What runs

```
python3 -m duesly.demo            # 12 synthetic invoices, end to end, with metrics
python3 -m duesly.server          # http://127.0.0.1:8770  dashboard + JSON API
python3 -m unittest discover -s tests -t .    # 37 tests
```

Standard library only. Python 3.10+. No keys, no network, no database server:
state lives in SQLite, and the demo runs on a synthetic book so it can be
checked by anyone in one command.

## How it is put together

```
invoice row ──▶ ingest ──▶ invoice
                            │
bank credits ──▶ match ─────┤   (paid / partial / unmatched, with confidence)
                            ▼
                      supervisor ──▶ allow? ──no──▶ audit + escalate or hold
                            │ yes
                            ▼
                        compose ──▶ draft (model, with a template floor)
                            │
                            ▼
                    idempotent send ──▶ mailer ──▶ audit
```

- **ingest** validates the row before anything else touches it. A bad amount or
  a 400-day term is rejected at the door, not carried into the book.
- **match** reconciles credits on reference, payer and amount, with a
  confidence floor. A wrong match is worse than no match, so anything under the
  floor is left for a human.
- **supervisor** is the only component that can authorise an outbound action.
  Its rules are short and readable: never chase a settled, disputed or
  opted-out invoice; stop at three reminders; keep three days between them;
  send only 09:00–18:00 on weekdays; ignore trivial balances; escalate
  anything large, disputed or exhausted to a person.
- **compose** writes the message. When the model is down, slow, or returns
  something that fails schema validation, it falls back to a plain template, so
  a reminder still goes out and still reads correctly.
- **send** is keyed on (invoice, stage, day). A task that runs twice cannot send
  twice.

## The reliability claims, and where each is proved

| Claim | Where |
| --- | --- |
| A killed worker does not lose the task: its lease expires and another worker takes it | `TestQueue.test_lease_expires_and_the_task_comes_back` |
| A task that runs twice does not send twice | `TestIdempotency.test_crashed_worker_replay_does_not_double_send` |
| Failures back off and then dead-letter instead of looping forever | `TestQueue.test_backoff_then_dead_letter` |
| One failing task never stops the worker | `TestQueue.test_worker_survives_a_failing_task` |
| A broken model degrades to a template, not to silence | `TestModelFallback` |
| A tripped circuit fails fast instead of queueing timeouts | `TestModelFallback.test_circuit_opens_after_repeated_failures` |
| Disputes, opt-outs, caps, quiet hours, weekends and small balances are all refused with a reason | `TestSupervisor` |
| A paid invoice is never chased | `TestPipeline.test_paid_invoice_is_skipped_and_marked` |
| Every decision lands in the audit trail | `TestPipeline.test_every_decision_is_audited` |

The demo exercises the fallback path on purpose: three of the twelve invoices
hit a transport that fails, so the run shows both the model-written and the
template-written reminders in one pass.

## What is honest about the demo

- The model transport is a deterministic stand-in, not a hosted model. It
  returns the same JSON shape a real one would, which is what the schema
  validation and the fallback path are testing. Swapping in a real endpoint is
  a one-function change (`ModelClient(transport=...)`).
- The mailer writes to an in-memory outbox. Nothing is sent to a real address.
- The invoice book is synthetic. Customer names, amounts and credits are
  invented.
- The queue is a single SQLite table with leases, which is the right size for
  this workload and honest about its ceiling: one writer at a time. A
  multi-writer deployment would move the same lease semantics to Postgres.

## The web demo is stateless on purpose

The page holds the example book (`duesly/book.json`, served at `/api/book`) and
posts it to `/api/run`. The API validates that book, runs it through the same
pipeline in an in-memory store, and answers with the invoices, the reminders,
the audit trail and the metrics for exactly that input. Nothing is written
anywhere: run it twice and the answers are identical apart from timestamps,
which is a test.

That is what makes it honest on a serverless host, where there is no durable
disk and a cold start would otherwise reset the world. The trade is that the
web demo is a demonstration of the pipeline, not a ledger service; the SQLite
store in `duesly/store.py` is what a real deployment would keep.

## What is not built yet

- A real outbound channel (SMTP or an ESP) behind `Mailer.send`.
- A hosted deployment. The server binds to localhost and serves the dashboard;
  a public demo needs a host with a writable disk for the SQLite file.
- A tracked evaluation over a labelled book of invoices; the synthetic demo is
  a demonstration, not a benchmark.
