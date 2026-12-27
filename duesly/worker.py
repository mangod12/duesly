"""A lease-based worker. One loop, no broker, crash-safe by construction.

The contract: `handle` may run more than once for the same task (that is what
at-least-once means), so everything it does has to be idempotent. The pipeline
gets that from the send key; the queue gets its half from the lease table.
"""

from __future__ import annotations

import socket
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from .agents import Composer, Supervisor
from .pipeline import process_invoice
from .store import Store
from .tools import Mailer


@dataclass
class WorkerStats:
    processed: int = 0
    succeeded: int = 0
    retried: int = 0
    dead: int = 0
    errors: list[str] = field(default_factory=list)


class Worker:
    def __init__(self, store: Store, owner: str | None = None, lease_seconds: int = 30,
                 backoff_base: float = 2.0, sleep: Callable[[float], None] = time.sleep) -> None:
        self.store = store
        self.owner = owner or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self.lease_seconds = lease_seconds
        self.backoff_base = backoff_base
        self.sleep = sleep
        self.handlers: dict[str, Callable[[dict], object]] = {}

    def register(self, kind: str, handler: Callable[[dict], object]) -> None:
        self.handlers[kind] = handler

    def run_once(self, stats: WorkerStats) -> bool:
        """Lease one task and run it. Returns False when the queue is empty."""
        task = self.store.lease(self.owner, self.lease_seconds)
        if task is None:
            return False
        kind = task["kind"]
        handler = self.handlers.get(kind)
        stats.processed += 1
        if handler is None:
            self.store.fail(task["task_id"], f"no handler for {kind}")
            stats.retried += 1
            return True
        try:
            handler(task)
        except Exception as exc:  # a failed task must never kill the loop
            outcome = self.store.fail(task["task_id"], f"{type(exc).__name__}: {exc}",
                                      backoff_base=self.backoff_base)
            if outcome == "dead":
                stats.dead += 1
            else:
                stats.retried += 1
            stats.errors.append(f"{kind}:{type(exc).__name__}")
            return True
        self.store.complete(task["task_id"])
        stats.succeeded += 1
        return True

    def drain(self, max_tasks: int = 10_000, stop_when_empty: bool = True) -> WorkerStats:
        stats = WorkerStats()
        while stats.processed < max_tasks:
            if not self.run_once(stats):
                if stop_when_empty:
                    break
                self.sleep(0.05)
        return stats


def invoice_handler(store: Store, today: date, hour: int, supervisor: Supervisor | None = None,
                    composer: Composer | None = None, mailer: Mailer | None = None):
    """Builds the handler the worker calls for kind='process_invoice'."""
    import json

    supervisor = supervisor or Supervisor()
    composer = composer or Composer()
    mailer = mailer or Mailer()

    def handle(task: dict) -> dict:
        payload = json.loads(task["payload"])
        from .models import Stage

        return process_invoice(
            store=store,
            invoice_id=payload["invoice_id"],
            today=today,
            hour=hour,
            supervisor=supervisor,
            composer=composer,
            mailer=mailer,
            intended_stage=Stage(payload["stage"]) if payload.get("stage") else None,
        )

    return handle
