"""A small HTTP surface so the system can be inspected without reading code.

GET  /                 dashboard: invoices, states, stages, metrics
GET  /api/state        the same thing as JSON
POST /api/run          drain the queue once and return what happened
GET  /api/invoice/<id> one invoice with its full audit trail
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .agents import Composer, Policy, Supervisor
from .demo import build_book
from .models import Stage, next_stage
from .store import Store
from .tools import Mailer, ModelClient
from .worker import Worker, invoice_handler

DB_PATH = os.environ.get("DUESLY_DB", "/tmp/duesly.db")
HOUR = int(os.environ.get("DUESLY_HOUR", "11"))


def today() -> date:
    override = os.environ.get("DUESLY_TODAY")
    return date.fromisoformat(override) if override else date.today()


class App:
    def __init__(self, db_path: str = DB_PATH) -> None:
        fresh = not os.path.exists(db_path)
        self.store = Store(db_path)
        if fresh:
            build_book(self.store)
        self.mailer = Mailer()
        self.model = ModelClient()
        self.supervisor = Supervisor(Policy())
        self.composer = Composer(model=self.model)

    def run_queue(self) -> dict:
        for inv in self.store.invoices():
            if inv.state.value in {"paid", "disputed", "written_off"}:
                continue
            self.store.enqueue("process_invoice",
                               {"invoice_id": inv.invoice_id, "stage": next_stage(inv.stage).value})
        worker = Worker(self.store, owner="http", backoff_base=1.0, sleep=lambda s: None)
        worker.register("process_invoice",
                        invoice_handler(self.store, today(), HOUR, self.supervisor,
                                        self.composer, self.mailer))
        stats = worker.drain()
        return {"processed": stats.processed, "succeeded": stats.succeeded,
                "retried": stats.retried, "dead": stats.dead, "errors": stats.errors,
                "outbox": len(self.mailer.outbox)}

    def state(self) -> dict:
        invoices = []
        for inv in self.store.invoices():
            invoices.append({
                "invoice_id": inv.invoice_id,
                "customer": inv.customer,
                "amount": inv.amount_minor / 100,
                "outstanding": inv.outstanding_minor / 100,
                "due_on": inv.due_on.isoformat(),
                "days_late": inv.days_late(today()),
                "state": inv.state.value,
                "stage": inv.stage.value,
                "reminders": inv.reminders_sent,
            })
        return {
            "today": today().isoformat(),
            "invoices": invoices,
            "tasks": self.store.task_counts(),
            "dead_tasks": len(self.store.dead_tasks()),
            "reminders_sent": len(self.store.sends()),
            "audit_rows": len(self.store.audit_rows()),
            "outbox": self.mailer.outbox[-10:],
            "audit_tail": self.store.audit_rows()[-12:],
        }


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Duesly</title>
<style>
 body{font:15px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0f1115;color:#e7e9ee}
 header{padding:20px 28px;border-bottom:1px solid #23262e;display:flex;gap:16px;align-items:baseline}
 h1{font-size:19px;margin:0;font-weight:600}
 .sub{color:#8b93a3;font-size:13px}
 main{padding:20px 28px;display:grid;grid-template-columns:1fr 380px;gap:28px}
 table{border-collapse:collapse;width:100%;font-size:13px}
 th,td{text-align:left;padding:7px 9px;border-bottom:1px solid #1d2027}
 th{color:#8b93a3;font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 .pill{padding:1px 7px;border-radius:9px;font-size:11px;border:1px solid #2c3040}
 .open{color:#e8b45a}.paid{color:#5fbf7f}.partial{color:#6aa7e0}.escalated{color:#e07a7a}
 pre{white-space:pre-wrap;font-size:12px;color:#aab1c0;margin:0}
 button{background:#2b6cb0;color:#fff;border:0;padding:7px 13px;border-radius:6px;cursor:pointer}
 #out{color:#8b93a3;font-size:12px;margin-left:10px}
</style></head>
<body>
<header><h1>Duesly</h1><span class="sub">autonomous receivables chaser &middot; supervisor-gated</span>
<button onclick="run()">Run queue</button><span id="out"></span></header>
<main>
 <section><table id="inv"><thead><tr><th>Invoice</th><th>Customer</th><th>Outstanding</th>
 <th>Due</th><th>Late</th><th>State</th><th>Stage</th><th>Sent</th></tr></thead><tbody></tbody></table></section>
 <aside><h1 style="font-size:14px">Audit tail</h1><pre id="audit"></pre></aside>
</main>
<script>
async function load(){
  const s = await (await fetch('/api/state')).json();
  const tb = document.querySelector('#inv tbody');
  tb.innerHTML = s.invoices.map(i => `<tr><td>${i.invoice_id}</td><td>${i.customer}</td>
    <td>${i.outstanding.toFixed(2)}</td><td>${i.due_on}</td><td>${i.days_late}</td>
    <td class="pill ${i.state}">${i.state}</td><td>${i.stage}</td><td>${i.reminders}</td></tr>`).join('');
  document.querySelector('#audit').textContent = s.audit_tail.map(a =>
    `${a.ts.slice(11,19)}  ${a.actor.padEnd(10)} ${a.action.padEnd(24)} ${a.reason}`).join('\\n');
}
async function run(){
  document.querySelector('#out').textContent = 'running...';
  const r = await (await fetch('/api/run', {method:'POST'})).json();
  document.querySelector('#out').textContent = `processed ${r.processed}, sent ${r.outbox}, dead ${r.dead}`;
  load();
}
load();
</script></body></html>
"""


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "duesly/0.1"

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._send(200, json.dumps(app.state()).encode(), "application/json")
            elif path.startswith("/api/invoice/"):
                invoice_id = path.rsplit("/", 1)[-1]
                inv = app.store.get_invoice(invoice_id)
                if inv is None:
                    self._send(404, b'{"error":"unknown invoice"}', "application/json")
                    return
                payload = {
                    "invoice": inv.__dict__ | {"issued_on": inv.issued_on.isoformat(),
                                               "due_on": inv.due_on.isoformat()},
                    "audit": app.store.audit_rows(invoice_id),
                }
                self._send(200, json.dumps(payload, default=str).encode(), "application/json")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        def do_POST(self) -> None:  # noqa: N802
            if urlparse(self.path).path == "/api/run":
                self._send(200, json.dumps(app.run_queue()).encode(), "application/json")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        def log_message(self, fmt: str, *args) -> None:  # keep the demo quiet
            return

    return Handler


def serve(port: int = 8770, db_path: str = DB_PATH, host: str = "127.0.0.1") -> None:
    app = App(db_path)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"Duesly on http://{host}:{port}  (db {db_path}, today {today().isoformat()})")
    httpd.serve_forever()


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "8770")),
          os.environ.get("DUESLY_DB", DB_PATH),
          os.environ.get("DUESLY_HOST", "127.0.0.1"))
