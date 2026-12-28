"""A WSGI front end for the same pipeline, shaped for a serverless host.

Two routes and one health check. The book arrives in the request body, the run
happens in memory, and the answer goes back in the response, so there is
nothing to persist and nothing to seed on a cold start.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote

from .models import SchemaError
from .simulate import run_book

MAX_BODY_BYTES = 1_000_000
ROOT = Path(__file__).resolve().parent.parent
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "application/javascript; charset=utf-8")}


def request_path(environ) -> str:
    """The host rewrites every request to the function, so the real path can
    arrive as a query parameter. PATH_INFO is the fallback for local runs."""
    params = parse_qs(environ.get("QUERY_STRING") or "")
    if params.get("__path"):
        path = params["__path"][0]
    else:
        path = environ.get("PATH_INFO", "/") or "/"
    return unquote(path) or "/"


def _json(payload: object, status: str = "200 OK"):
    body = json.dumps(payload, default=str).encode()
    return status, body, "application/json"


def application(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = request_path(environ)

    def respond(status: str, body: bytes, ctype: str):
        start_response(status, [("Content-Type", ctype),
                                ("Content-Length", str(len(body))),
                                ("Cache-Control", "no-store")])
        return [body]

    if method == "GET" and path in STATIC:
        name, ctype = STATIC[path]
        try:
            body = (ROOT / name).read_bytes()
        except FileNotFoundError:
            status, body, ctype2 = _json({"error": "static file missing"}, "500 Internal Server Error")
            return respond(status, body, ctype2)
        return respond("200 OK", body, ctype)

    if method == "GET" and path == "/api/health":
        status, body, ctype = _json({"ok": True})
        return respond(status, body, ctype)

    if method == "GET" and path == "/api/book":
        from .simulate import load_book

        status, body, ctype = _json(load_book())
        return respond(status, body, ctype)

    if method == "POST" and path == "/api/run":
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            status, body, ctype = _json({"error": "request body too large"}, "413 Payload Too Large")
            return respond(status, body, ctype)
        raw = environ["wsgi.input"].read(length) if length else b""
        try:
            book = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            status, body, ctype = _json({"error": f"invalid JSON: {exc}"}, "400 Bad Request")
            return respond(status, body, ctype)
        try:
            result = run_book(book)
        except SchemaError as exc:
            status, body, ctype = _json({"error": str(exc)}, "422 Unprocessable Entity")
            return respond(status, body, ctype)
        status, body, ctype = _json(result)
        return respond(status, body, ctype)

    status, body, ctype = _json({"error": "not found"}, "404 Not Found")
    return respond(status, body, ctype)


if __name__ == "__main__":  # local check without a serverless host
    from wsgiref.simple_server import make_server

    port = int(os.environ.get("PORT", "8771"))
    with make_server("127.0.0.1", port, application) as httpd:
        print(f"wsgi app on http://127.0.0.1:{port}")
        httpd.serve_forever()
