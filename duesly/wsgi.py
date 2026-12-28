"""A WSGI front end for the same app, so it can run on a serverless host.

Nothing about the workflow changes: the same App, the same store, the same
worker. What changes is where the database lives. Serverless filesystems are
read-only except /tmp, and /tmp is per instance, so the book is seeded on the
first request of each cold start and then kept for the life of that instance.
That is the honest trade: a demo that resets, not a ledger that survives.
"""

from __future__ import annotations

import json
import os
from urllib.parse import unquote

from .server import PAGE, App

_app: App | None = None


def get_app() -> App:
    global _app
    if _app is None:
        _app = App(os.environ.get("DUESLY_DB", "/tmp/duesly.db"))
    return _app


def _json(payload: object) -> bytes:
    return json.dumps(payload, default=str).encode()


def application(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = unquote(environ.get("PATH_INFO", "/") or "/")
    app = get_app()

    def respond(status: str, body: bytes, ctype: str = "application/json"):
        start_response(status, [("Content-Type", ctype), ("Content-Length", str(len(body)))])
        return [body]

    if method == "GET" and path in ("/", "/index.html"):
        return respond("200 OK", PAGE.encode(), "text/html; charset=utf-8")
    if method == "GET" and path == "/api/state":
        return respond("200 OK", _json(app.state()))
    if method == "POST" and path == "/api/run":
        return respond("200 OK", _json(app.run_queue()))
    if method == "GET" and path.startswith("/api/invoice/"):
        invoice_id = path.rsplit("/", 1)[-1]
        invoice = app.store.get_invoice(invoice_id)
        if invoice is None:
            return respond("404 Not Found", b'{"error":"unknown invoice"}')
        payload = {
            "invoice": invoice.__dict__ | {"issued_on": invoice.issued_on.isoformat(),
                                           "due_on": invoice.due_on.isoformat()},
            "audit": app.store.audit_rows(invoice_id),
        }
        return respond("200 OK", _json(payload))
    if method == "GET" and path == "/api/health":
        return respond("200 OK", b'{"ok":true}')
    return respond("404 Not Found", b'{"error":"not found"}')


if __name__ == "__main__":  # local check without a serverless host
    from wsgiref.simple_server import make_server

    port = int(os.environ.get("PORT", "8771"))
    with make_server("127.0.0.1", port, application) as httpd:
        print(f"wsgi app on http://127.0.0.1:{port}")
        httpd.serve_forever()
