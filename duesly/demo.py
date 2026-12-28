"""Command-line run of the same book the web demo posts.

`python3 -m duesly.demo` prints what the pipeline did to every invoice and the
metrics that matter. It uses the identical code path the API uses, so the
numbers on the page and the numbers in the terminal are the same numbers.
"""

from __future__ import annotations

import json

from .simulate import load_book, run_book


def run(verbose: bool = True) -> dict:
    result = run_book(load_book())
    if verbose:
        print(f"Duesly demo - {result['run']['today']} {result['run']['hour']:02d}:00, "
              f"{len(result['invoices'])} invoices\n")
        for invoice in result["invoices"]:
            print(f"{invoice['invoice_id']}  {invoice['customer']:<20} "
                  f"{invoice['state']:<8} stage={invoice['stage']}")
            for event in invoice["events"]:
                print(f"    {event['action']:<26} {event['reason']}")
        print("\nmetrics")
        print(json.dumps({"run": result["run"], "metrics": result["metrics"]}, indent=2))
    return result


if __name__ == "__main__":
    run()
