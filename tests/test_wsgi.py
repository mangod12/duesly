"""The serverless path has to behave exactly like the CLI, and it must not keep
anything between requests: the same posted book gives the same answer twice."""

from __future__ import annotations

import io
import json
import unittest

from duesly import wsgi
from duesly.simulate import load_book


def call(method: str, path: str, body: dict | bytes | None = None):
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": io.BytesIO(raw),
    }
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    payload = b"".join(wsgi.application(environ, start_response))
    return captured["status"], payload


class TestStatelessApi(unittest.TestCase):
    def setUp(self):
        self.book = load_book()

    def test_health(self):
        status, body = call("GET", "/api/health")
        self.assertTrue(status.startswith("200"))
        self.assertEqual(json.loads(body), {"ok": True})

    def test_book_is_served(self):
        status, body = call("GET", "/api/book")
        self.assertTrue(status.startswith("200"))
        book = json.loads(body)
        self.assertEqual(len(book["invoices"]), 12)
        self.assertEqual(len(book["credits"]), 5)

    def test_run_computes_from_the_posted_book(self):
        status, body = call("POST", "/api/run", self.book)
        self.assertTrue(status.startswith("200"))
        result = json.loads(body)
        self.assertEqual(result["run"]["processed"], 12)
        self.assertEqual(result["metrics"]["reminders_sent"], 4)
        self.assertEqual(result["metrics"]["settled"], 3)
        self.assertEqual(result["metrics"]["dead_tasks"], 0)
        self.assertEqual(len(result["invoices"]), 12)
        self.assertTrue(result["audit"])

    def test_two_identical_runs_give_identical_answers(self):
        _, first = call("POST", "/api/run", self.book)
        _, second = call("POST", "/api/run", self.book)
        strip = lambda payload: {**json.loads(payload),
                                 "audit": [{k: v for k, v in row.items() if k != "ts"}
                                           for row in json.loads(payload)["audit"]]}
        self.assertEqual(strip(first), strip(second),
                         "a stateless endpoint must not drift between requests")

    def test_a_smaller_book_is_computed_on_its_own(self):
        book = {"as_of": "2026-12-29T11:00:00",
                "invoices": [{"invoice_id": "INV-X", "customer": "Only Customer",
                              "customer_email": "a@b.example", "amount_minor": 50000,
                              "currency": "INR", "issued_on": "2026-11-20", "terms_days": 15,
                              "reference": "REFX"}],
                "credits": []}
        status, body = call("POST", "/api/run", book)
        self.assertTrue(status.startswith("200"))
        result = json.loads(body)
        self.assertEqual(len(result["invoices"]), 1)
        self.assertEqual(result["metrics"]["reminders_sent"], 1)

    def test_bad_json_is_a_400(self):
        status, _ = call("POST", "/api/run", b"{not json")
        self.assertTrue(status.startswith("400"))

    def test_empty_book_is_a_422(self):
        status, body = call("POST", "/api/run", {"invoices": [], "credits": []})
        self.assertTrue(status.startswith("422"))
        self.assertIn("error", json.loads(body))

    def test_oversized_book_is_refused(self):
        invoices = [{"invoice_id": f"INV-{i}", "customer": "C", "customer_email": "c@d.e",
                     "amount_minor": 1000, "currency": "INR", "issued_on": "2026-12-01",
                     "terms_days": 15} for i in range(201)]
        status, _ = call("POST", "/api/run", {"invoices": invoices, "credits": []})
        self.assertTrue(status.startswith("422"))

    def test_unknown_paths_are_404(self):
        status, _ = call("GET", "/nope")
        self.assertTrue(status.startswith("404"))


if __name__ == "__main__":
    unittest.main()
