"""Offline contract checks for the weekly discovery panel (stdlib only)."""
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import benchmark_top100_ucp_geo as bench

ITEM = ("example.invalid", "Fixture", "Retail", "US")
URL = "https://example.invalid/robots.txt"
UCP = {"ucp": {"version": "2026-08-25", "services": {
    "dev.ucp.shopping": [{"version": "2026-08-25", "transport": "rest"}]}}}
CARD = {"name": "Fixture", "version": "1", "skills": [{"id": "a", "name": "Search"}]}
FILES = {
    "ucp": (200, "application/json", json.dumps(UCP)),
    "llms.txt": (200, "text/plain; charset=UTF-8", "# Store\n\n> A short guide to our store."),
    "robots.txt": (200, "text/plain", "User-agent: *\nAllow: /\n"),
    "agent-card.json": (200, "application/json", json.dumps(CARD)),
}
MISSING = (404, "", "")
DENIED = (403, "", "")


def audit(files, item=ITEM):
    def fetch(url, *args, **kwargs):
        return files.get(url.rsplit("/", 1)[1], MISSING)

    with patch.object(bench, "fetch_text", side_effect=fetch) as reader:
        row = bench.audit_brand(item)
        return row, reader.call_count


def response(body=b"User-agent: *\nAllow: /", status=200, **headers):
    out = MagicMock()
    out.__enter__.return_value = out
    out.status, out.headers = status, Message()
    for key, value in headers.items():
        out.headers[key] = value
    out.read.side_effect = io.BytesIO(body).read
    return out


def failure(code, **headers):
    return urllib.error.HTTPError(URL, code, "error", response(**headers).headers, io.BytesIO())


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("no DNS")))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("offline")))

    def test_discovery_and_confirmed_absence_are_measured(self):
        row, count = audit(FILES)
        self.assertEqual((row["partial"], row["score"], row["has_a2a"], count), (False, 100, True, 4))
        row, count = audit({})
        self.assertEqual((row["score"], row["unavailable"], row["ucp_version"], count), (35, [], "", 5))
        row, _ = audit({"agent-card.json": (410, "", ""), "agent.json": FILES["agent-card.json"]})
        self.assertIs(row["has_a2a"], True)
        row, _ = audit({"agent.json": DENIED})
        self.assertIsNone(row["has_a2a"])
        self.assertEqual(row["unavailable"], ["a2a"])

    def test_denials_are_unknown_no_alternate_probes(self):
        for code in (0, 206, 301, 401, 403, 408, 429, 451, 503):
            with self.subTest(code=code):
                row, count = audit({k: (code, "", "") for k in FILES})
                self.assertEqual(count, 4)
                self.assertTrue(row["partial"])
                self.assertEqual(row["unavailable"], ["ucp", "llms.txt", "robots.txt", "a2a"])
                for field in ("score", "ucp_version", *bench.SIGNALS.values()):
                    self.assertIsNone(row[field])

    def test_only_unavailable_fields_are_null(self):
        for filename, label, field in (("ucp", "ucp", "has_ucp"), ("llms.txt", "llms.txt", "has_llms_txt"),
                                      ("robots.txt", "robots.txt", "blocked_ai_bots"),
                                      ("agent-card.json", "a2a", "has_a2a")):
            row, _ = audit({**FILES, filename: DENIED})
            self.assertEqual(row["unavailable"], [label])
            self.assertIsNone(row["score"])
            self.assertEqual([k for k in bench.SIGNALS.values() if row[k] is None], [field])

    def test_html_and_error_objects_cannot_score(self):
        for name, body in (
            ("ucp", '{"ucp":{"version":true,"services":"error"}}'),
            ("ucp", '{"ucp":{"version":"2026-02-31","services":{"x":{"test":true}}}}'),
            ("ucp", '{"ucp":{"version":"2026-08-25","services":[null]}}'),
            ("ucp", '{"ucp":{},' + json.dumps(UCP)[1:]),
            ("ucp", json.dumps({**UCP, "success": False})),
            ("ucp", json.dumps({**UCP, "partial": True})),
            ("ucp", json.dumps({"ucp": {**UCP["ucp"], "capabilities": {"x": {"error": "bad"}}}})),
            ("ucp", json.dumps({"ucp": {**UCP["ucp"], "services": {"x": {"test": True}}}})),
            ("agent-card.json", '{"name":'),
            ("agent-card.json", '{"name":"Error"}'),
            ("agent-card.json", json.dumps({**CARD, "error": "no"})),
            ("agent-card.json", json.dumps({**CARD, "status": "error"})),
            ("agent-card.json", json.dumps({**CARD, "complete": False})),
            ("llms.txt", '{"error":"upstream not available"}'),
            ("llms.txt", "# Access denied\nRetry later"),
            ("llms.txt", "# Guide\n" + " " * 250 + "<html>denied"),
            ("robots.txt", "<head>denied</head>"),
            ("robots.txt", "User-agent: GPTBot\nDisallow"),
        ):
            with self.subTest(name=name, body=body[:40]):
                row, _ = audit({**FILES, name: (200, "text/plain", body)})
                self.assertIsNone(row["score"])
        for name, (_, _, text) in FILES.items():
            row, _ = audit({**FILES, name: (200, "text/html", text)})
            self.assertIsNone(row["score"])

    def test_older_capability_lists(self):
        profile = {"ucp": {"version": "2026-01-23",
                           "capabilities": [{"name": "dev.ucp.shopping.checkout", "version": "2026-01-23"}]}}
        row, _ = audit({"ucp": (200, "application/ucp+json", json.dumps(profile))})
        self.assertEqual((row["score"], row["ucp_version"]), (80, "2026-01-23"))

    def test_crawler_group_precedence_and_penalties(self):
        rules = "User-agent: *\nDisallow: /\nUser-agent: GPTBot\nAllow: /\n"
        self.assertEqual(bench.parse_blocked_bots(rules), sorted(set(bench.AI_BOTS) - {"gptbot"}))
        rules = "User-agent: GPTBot\nUser-agent: ClaudeBot\nDisallow: /* # comment\n"
        row, _ = audit({"robots.txt": (200, "text/plain", rules)})
        self.assertEqual((row["blocked_ai_bots"], row["score"]), (["claudebot", "gptbot"], 11))
        self.assertEqual(bench.parse_blocked_bots(rules + "Allow: /\n"), [])
        self.assertEqual(bench.parse_blocked_bots("User-agent: *\nDisallow: /private"), [])
        row, _ = audit({"robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /")})
        self.assertEqual(row["score"], 5)

    def test_redirect_policy(self):
        for target in ("http://example.invalid/robots.txt", "https://evil.invalid/robots.txt",
                       "https://user@example.invalid/robots.txt", "https://example.invalid:8443/robots.txt",
                       URL + "?target=other", "https://example.invalid/admin", "https://127.0.0.1/robots.txt"):
            self.assertFalse(bench._www_alias(URL, target))
        allowed = "https://www.example.invalid/robots.txt"
        self.assertTrue(bench._www_alias(URL, allowed))
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [failure(301, Location=allowed), response()]
            self.assertEqual(bench.fetch_text(URL)[0], 200)
            self.assertEqual(build.return_value.open.call_args.args[0].full_url, allowed)
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [failure(302, Location=allowed), failure(302, Location=URL)]
            self.assertEqual(bench.fetch_text(URL)[0], 0)
            self.assertEqual(build.return_value.open.call_count, 2)

    def test_fetch_bounds_and_status(self):
        for sample in (response(status=206), response(**{"Content-Range": "bytes 0-21/200"}),
                       response(**{"cf-mitigated": "challenge"}), response(**{"Content-Length": "900"}),
                       response(b"x" * (bench.MAX_BYTES + 1)), response(b"\xff"),
                       failure(404, **{"cf-mitigated": "challenge"})):
            with patch("urllib.request.build_opener") as build:
                build.return_value.open.side_effect = [sample]
                self.assertEqual(bench.fetch_text(URL), (0, "", ""))
                self.assertEqual(build.return_value.open.call_count, 1)

    def test_denials_and_retry_after_are_not_retried(self):
        for status in [401, 403, 404, 410, 429, 451, 503]:
            headers = {"Retry-After": "60"} if status == 503 else {}
            with patch("urllib.request.build_opener") as build, patch("time.sleep") as wait:
                build.return_value.open.side_effect = [failure(status, **headers)]
                self.assertEqual(bench.fetch_text(URL)[0], 0 if headers else status)
                self.assertEqual(build.return_value.open.call_count, 1)
                wait.assert_not_called()
        with patch("urllib.request.build_opener") as build, patch("time.sleep") as wait:
            build.return_value.open.side_effect = [failure(503), response()]
            self.assertEqual(bench.fetch_text(URL)[0], 200)
            self.assertEqual(build.return_value.open.call_count, 2)
            wait.assert_called_once()

    def test_complete_only_average_and_per_signal_coverage(self):
        rows = [audit({**FILES, "ucp": DENIED} if i < 5 else FILES, b)[0]
                for i, b in enumerate(bench.BRANDS)]
        out = bench.benchmark(rows)
        m = out["meta"]
        self.assertIs(m["partial"], True)
        self.assertEqual((m["complete_count"], m["partial_count"], m["avg_score"]), (95, 5, 100))
        self.assertEqual((m["ucp_adopted_count"], m["ucp_adopted_pct"], m["llms_txt_pct"]), (95, 95, 100))
        self.assertEqual(m["coverage"], {"ucp": 95, "robots": 100, "llms_txt": 100, "a2a": 100})
        self.assertEqual([r["score"] for r in out["rows"]], [100] * 95 + [None] * 5)
        with self.assertRaises(RuntimeError):
            bench.benchmark(rows[1:])

    def test_guard_preserves_previous_file_and_allows_exactly_one_quarter(self):
        denied = {k: DENIED for k in FILES}
        rows = [audit(denied if i < 25 else FILES, b)[0] for i, b in enumerate(bench.BRANDS)]
        self.assertEqual(bench.benchmark(rows)["meta"]["partial_count"], 25)
        rows[25] = audit(denied, bench.BRANDS[25])[0]
        by_domain = {r["domain"]: r for r in rows}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "data" / "ucp_geo_benchmark_top100.json"
            path.parent.mkdir()
            path.write_text("existing", encoding="utf-8")
            with patch.object(bench, "__file__", str(Path(root) / "scripts" / "worker.py")), \
                    patch.object(bench, "audit_brand", side_effect=lambda item: by_domain[item[0]]):
                with self.assertRaisesRegex(RuntimeError, "26/100"):
                    bench.main()
            self.assertEqual(path.read_text(encoding="utf-8"), "existing")


if __name__ == "__main__":
    unittest.main()
