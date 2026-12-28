"""Local development server: the same WSGI app, plus the two static files.

On Vercel the static files are served by the platform and only /api/* reaches
Python; here one process does both so `python3 -m duesly.server` is all you
need to click through the demo.
"""

from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .wsgi import application

ROOT = Path(__file__).resolve().parent.parent
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "application/javascript; charset=utf-8")}


class Handler(BaseHTTPRequestHandler):
    server_version = "duesly-dev/0.2"

    def _static(self, path: str) -> bool:
        entry = STATIC.get(path)
        if not entry:
            return False
        name, ctype = entry
        body = (ROOT / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def _wsgi(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        environ = {
            "REQUEST_METHOD": self.command,
            "PATH_INFO": unquote(urlparse(self.path).path),
            "CONTENT_LENGTH": str(length),
            "wsgi.input": self.rfile,
        }
        captured = {}

        def start_response(status, headers):
            captured["status"] = int(status.split()[0])
            captured["headers"] = headers

        body = b"".join(application(environ, start_response))
        self.send_response(captured.get("status", 500))
        for key, value in captured.get("headers", []):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        if path.startswith("/api/"):
            self._wsgi()
        elif not self._static(path):
            self.send_error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        self._wsgi()

    def log_message(self, fmt: str, *args) -> None:
        return


def serve(port: int = 8770, host: str = "127.0.0.1") -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"Duesly on http://{host}:{port}  (static files + /api/*, nothing persisted)")
    httpd.serve_forever()


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "8770")), os.environ.get("DUESLY_HOST", "127.0.0.1"))
