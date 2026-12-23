"""Tests for cockpit.py: only the cockpit's own page may start a job.

No server, database or job: the check is called with fake requests.
Run with: python3 -m unittest test_cockpit_app
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import HTTPException  # noqa: E402

import cockpit  # noqa: E402


class FakeRequest:
    def __init__(self, **headers):
        self.headers = {k.replace("_", "-").lower(): v for k, v in headers.items()}


class SameOriginTest(unittest.TestCase):
    def check(self, **headers):
        cockpit.check_same_origin(FakeRequest(**headers))

    def test_own_page_may_start(self):
        self.check(x_cockpit="1", host="127.0.0.1:8010")
        self.check(x_cockpit="1", host="127.0.0.1:8010", origin="http://127.0.0.1:8010")
        self.check(x_cockpit="1", host="127.0.0.1:8010", x_forwarded_host="<pi-name>.example.ts.net",
                   origin="https://<pi-name>.example.ts.net")

    def test_foreign_requests_are_refused(self):
        cases = [
            {"host": "127.0.0.1:8010"},  # e.g. a plain form post from another site
            {"x_cockpit": "0", "host": "127.0.0.1:8010"},
            {"x_cockpit": "1", "host": "<pi-name>.example.ts.net", "origin": "https://evil.example"},
            {"x_cockpit": "1", "host": "127.0.0.1:8010", "x_forwarded_host": "<pi-name>.example.ts.net",
             "origin": "https://<pi-name>.example.ts.net.evil.example"},
        ]
        for headers in cases:
            with self.subTest(headers=headers), self.assertRaises(HTTPException) as ctx:
                self.check(**headers)
            self.assertEqual(ctx.exception.status_code, 403)

    def test_ticker_symbols_are_checked(self):
        self.assertEqual(cockpit.clean_ticker(" brk.b "), "BRK.B")
        for bad in ("", "   ", "ABCDEFGHIJK"):
            with self.subTest(bad=bad), self.assertRaises(HTTPException):
                cockpit.clean_ticker(bad)


if __name__ == "__main__":
    unittest.main()
