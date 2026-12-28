"""The serverless front end has to behave like the local one, including the
cold-start seed, so these tests drive the WSGI callable directly."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest

from duesly import wsgi


def call(method: str, path: str, db_path: str):
    """Call the WSGI app the way a host would, against a given database file."""
    os.environ["DUESLY_DB"] = db_path
    os.environ.setdefault("DUESLY_TODAY", "2026-12-28")
    wsgi._app = None  # force a cold start against this file
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "wsgi.input": io.BytesIO(b""),
        "CONTENT_LENGTH": "0",
    }
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    body = b"".join(wsgi.application(environ, start_response))
    return captured["status"], body


class TestWsgi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.unlink(self.tmp.name)  # a fresh instance: no database yet
        self.db = self.tmp.name

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db + suffix)
            except FileNotFoundError:
                pass
        wsgi._app = None

    def test_cold_start_serves_the_page(self):
        status, body = call("GET", "/", self.db)
        self.assertTrue(status.startswith("200"))
        self.assertIn(b"Duesly", body)

    def test_cold_start_seeds_the_book(self):
        status, body = call("GET", "/api/state", self.db)
        self.assertTrue(status.startswith("200"))
        state = json.loads(body)
        self.assertEqual(len(state["invoices"]), 12)
        self.assertEqual(state["reminders_sent"], 0)

    def test_run_works_on_the_serverless_path(self):
        status, body = call("POST", "/api/run", self.db)
        self.assertTrue(status.startswith("200"))
        result = json.loads(body)
        self.assertEqual(result["processed"], 12)
        self.assertEqual(result["dead"], 0)
        self.assertEqual(result["outbox"], 4)

    def test_state_keeps_what_the_run_did(self):
        call("POST", "/api/run", self.db)
        _, body = call("GET", "/api/state", self.db)
        state = json.loads(body)
        self.assertEqual(state["reminders_sent"], 4)
        self.assertTrue(any(i["state"] == "paid" for i in state["invoices"]))

    def test_invoice_detail_carries_the_audit(self):
        call("POST", "/api/run", self.db)
        status, body = call("GET", "/api/invoice/INV-1004", self.db)
        self.assertTrue(status.startswith("200"))
        payload = json.loads(body)
        self.assertEqual(payload["invoice"]["invoice_id"], "INV-1004")
        actions = [row["action"] for row in payload["audit"]]
        self.assertIn("reminder.blocked", actions)

    def test_unknown_paths_and_invoices(self):
        status, _ = call("GET", "/nope", self.db)
        self.assertTrue(status.startswith("404"))
        status, _ = call("GET", "/api/invoice/NOPE-1", self.db)
        self.assertTrue(status.startswith("404"))


if __name__ == "__main__":
    unittest.main()
