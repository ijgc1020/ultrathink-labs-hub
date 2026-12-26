"""Offline contract checks for the weekly discovery panel (stdlib only)."""
import http.client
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
VALID_KEY = {
    "kid": "k-ed25519-1",
    "kty": "OKP",
    "crv": "Ed25519",
    "x": "A" * 42 + "A",
    "use": "sig",
}
UCP_WITH_KEYS = {**UCP, "keys": [VALID_KEY]}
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
        # Without signing keys, valid UCP earns 40 (not 45) -> max 95; with valid keys -> 100.
        row, count = audit(FILES)
        self.assertEqual((row["partial"], row["score"], row["has_a2a"], count), (False, 95, True, 4))
        row_keys, count_keys = audit({**FILES, "ucp": (200, "application/json", json.dumps(UCP_WITH_KEYS))})
        self.assertEqual((row_keys["partial"], row_keys["score"], row_keys["has_a2a"], count_keys), (False, 100, True, 4))
        row, count = audit({})
        self.assertEqual((row["score"], row["unavailable"], row["ucp_version"], count), (35, [], "", 5))
        row, _ = audit({"agent-card.json": (410, "", ""), "agent.json": FILES["agent-card.json"]})
        self.assertIs(row["has_a2a"], True)
        row, _ = audit({"agent.json": DENIED})
        self.assertIsNone(row["has_a2a"])
        self.assertEqual(row["unavailable"], ["a2a"])

    def test_ucp_signing_key_bonus_matches_gateway_parity(self):
        # Empty keys array does not earn +5 bonus.
        row_empty, _ = audit({**FILES, "ucp": (200, "application/json", json.dumps({**UCP, "keys": []}))})
        self.assertEqual(row_empty["score"], 95)
        # Private key material ('d') or duplicate kid forfeits +5 bonus.
        leaked_priv = {**VALID_KEY, "d": "B" * 42 + "A"}
        row_priv, _ = audit({**FILES, "ucp": (200, "application/json", json.dumps({**UCP, "keys": [leaked_priv]}))})
        self.assertEqual(row_priv["score"], 95)
        row_dup, _ = audit({**FILES, "ucp": (200, "application/json", json.dumps({**UCP, "keys": [VALID_KEY, VALID_KEY]}))})
        self.assertEqual(row_dup["score"], 95)
        # Modern (>=2026-08-25) ignores legacy signing_keys; older (<2026-08-25) honors signing_keys.
        row_mod_legacy, _ = audit({**FILES, "ucp": (200, "application/json", json.dumps({**UCP, "signing_keys": [VALID_KEY]}))})
        self.assertEqual(row_mod_legacy["score"], 95)
        old_ucp = {"ucp": {"version": "2026-01-23", "capabilities": [{"name": "dev.ucp.shopping.checkout"}]}, "signing_keys": [VALID_KEY]}
        row_old_keys, _ = audit({**FILES, "ucp": (200, "application/json", json.dumps(old_ucp))})
        self.assertEqual(row_old_keys["score"], 100)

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
        self.assertEqual((row["score"], row["ucp_version"]), (75, "2026-01-23"))
        row_with_keys, _ = audit({"ucp": (200, "application/ucp+json", json.dumps({**profile, "signing_keys": [VALID_KEY]}))})
        self.assertEqual((row_with_keys["score"], row_with_keys["ucp_version"]), (80, "2026-01-23"))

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

    def test_content_length_rejects_non_ascii_and_conflicting_duplicates(self):
        body = b"User-agent: *\nAllow: /"
        self.assertEqual(len(body), 22)
        arabic_22 = "\u0662\u0662"
        self.assertTrue(arabic_22.isdecimal())
        self.assertEqual(int(arabic_22), len(body))

        # Non-ASCII decimal Content-Length must be rejected BEFORE reading body.
        non_ascii_resp = response(body)
        non_ascii_resp.headers.add_header("Content-Length", arabic_22)
        non_ascii_resp.read.side_effect = AssertionError("must not read body on non-ASCII Content-Length")
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [non_ascii_resp]
            self.assertEqual(bench.fetch_text(URL), (0, "", ""))
            non_ascii_resp.read.assert_not_called()

        # Conflicting duplicate Content-Length headers (first matches body, second differs) must fail closed.
        dup_conflict = response(body)
        dup_conflict.headers.add_header("Content-Length", str(len(body)))
        dup_conflict.headers.add_header("Content-Length", "999")
        dup_conflict.read.side_effect = AssertionError("must not read body on conflicting duplicate Content-Length")
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [dup_conflict]
            self.assertEqual(bench.fetch_text(URL), (0, "", ""))
            dup_conflict.read.assert_not_called()

        # Positive control: identical duplicate Content-Length headers with ASCII digits succeed.
        dup_same = response(body)
        dup_same.headers.add_header("Content-Length", str(len(body)))
        dup_same.headers.add_header("Content-Length", str(len(body)))
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [dup_same]
            status, _, text = bench.fetch_text(URL)
            self.assertEqual(status, 200)
            self.assertEqual(text, body.decode("utf-8"))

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
        self.assertEqual((m["complete_count"], m["partial_count"], m["avg_score"]), (95, 5, 95))
        self.assertEqual((m["ucp_adopted_count"], m["ucp_adopted_pct"], m["llms_txt_pct"]), (95, 95, 100))
        self.assertEqual(m["coverage"], {"ucp": 95, "robots": 100, "llms_txt": 100, "a2a": 100})
        self.assertEqual([r["score"] for r in out["rows"]], [95] * 95 + [None] * 5)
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

    def test_keepalive_handler_and_pooled_stream_200_301_404_and_close(self):
        """Exercise _KeepAliveHTTPSHandler + _PooledResponseStream directly without mocking build_opener."""
        self.addCleanup(bench._close_thread_connections)
        bench._close_thread_connections()

        class FakeHTTPResponse:
            def __init__(self, status, reason, body, headers=None, will_close=False, length=None):
                self.status = status
                self.reason = reason
                self._buf = io.BytesIO(body)
                self._closed = False
                self.will_close = will_close
                self.length = len(body) if length is None else length
                self.msg = Message()
                for k, v in (headers or {}).items():
                    self.msg[k] = v

            def read(self, amt=None):
                chunk = self._buf.read(amt)
                if self.length is not None:
                    self.length = max(0, self.length - len(chunk))
                return chunk

            def readline(self, limit=-1):
                chunk = self._buf.readline(limit)
                if self.length is not None:
                    self.length = max(0, self.length - len(chunk))
                return chunk

            def isclosed(self):
                return self._closed or (self.length == 0)

            def close(self):
                self._closed = True

        created = []
        plan = {}

        class FakeHTTPSConnection(http.client.HTTPSConnection):
            def __init__(self, host, port, timeout=None, context=None):
                self.host = host
                self.port = port
                self.timeout = timeout
                self.sock = None
                self.closed = False
                self.requests = []
                created.append(self)

            def request(self, method, target, body=None, headers=None):
                self.requests.append((method, target, dict(headers or {})))

            def getresponse(self):
                return plan[(self.host, self.port)].pop(0)

            def close(self):
                self.closed = True

        # 1. 200 OK via real build_opener + _KeepAliveHTTPSHandler + _PooledResponseStream
        plan[("example.invalid", 443)] = [
            FakeHTTPResponse(200, "OK", b"User-agent: *\nAllow: /\n", {"Content-Type": "text/plain", "Content-Length": "23"}),
            FakeHTTPResponse(404, "Not Found", b"missing", {"Content-Length": "7"}),
            FakeHTTPResponse(200, "OK", b"# Store\n", {"Content-Type": "text/plain", "Content-Length": "8"}),
        ]
        with patch.object(http.client, "HTTPSConnection", FakeHTTPSConnection):
            status, ctype, text = bench.fetch_text(URL)
            self.assertEqual((status, ctype, text), (200, "text/plain", "User-agent: *\nAllow: /\n"))
            # 2. 404 followed by 200 reuses the exact same pooled keep-alive connection
            s404 = bench.fetch_text("https://example.invalid/.well-known/ucp")
            self.assertEqual(s404, (404, "", ""))
            s200 = bench.fetch_text("https://example.invalid/llms.txt")
            self.assertEqual(s200, (200, "text/plain", "# Store\n"))
            self.assertEqual(len(created), 1, "Expected single keep-alive HTTPSConnection reused across 200 -> 404 -> 200")
            self.assertEqual(len(created[0].requests), 3)
            self.assertFalse(created[0].closed)

        # 3. 301 apex -> www redirect exercises HTTPError close + .closed property on _PooledResponseStream
        bench._close_thread_connections()
        created.clear()
        plan[("example.invalid", 443)] = [
            FakeHTTPResponse(301, "Moved Permanently", b"moved", {"Location": "https://www.example.invalid/robots.txt", "Content-Length": "5"}),
        ]
        plan[("www.example.invalid", 443)] = [
            FakeHTTPResponse(200, "OK", b"User-agent: *\nAllow: /\n", {"Content-Type": "text/plain", "Content-Length": "23"}),
        ]
        with patch.object(http.client, "HTTPSConnection", FakeHTTPSConnection):
            status, ctype, text = bench.fetch_text(URL)
            self.assertEqual((status, ctype, text), (200, "text/plain", "User-agent: *\nAllow: /\n"))
            self.assertEqual([c.host for c in created], ["example.invalid", "www.example.invalid"])

        # 4. Direct _PooledResponseStream.closed lifecycle (normal drain, will_close drop, idempotent close)
        pool = {}
        conn1 = FakeHTTPSConnection("a.invalid", 443)
        pool[("a.invalid", 443)] = conn1
        raw1 = FakeHTTPResponse(200, "OK", b"abcd")
        stream1 = bench._PooledResponseStream(conn1, raw1, pool, ("a.invalid", 443))
        self.assertFalse(stream1.closed)
        self.assertEqual(stream1.read(2), b"ab")
        stream1.close()
        self.assertTrue(stream1.closed)
        self.assertIn(("a.invalid", 443), pool)
        self.assertFalse(conn1.closed)
        stream1.close()  # idempotent
        self.assertTrue(stream1.closed)

        conn2 = FakeHTTPSConnection("b.invalid", 443)
        pool[("b.invalid", 443)] = conn2
        raw2 = FakeHTTPResponse(200, "OK", b"abcd", will_close=True)
        stream2 = bench._PooledResponseStream(conn2, raw2, pool, ("b.invalid", 443))
        stream2.close()
        self.assertTrue(stream2.closed)
        self.assertTrue(conn2.closed)
        self.assertNotIn(("b.invalid", 443), pool)


if __name__ == "__main__":
    unittest.main()
