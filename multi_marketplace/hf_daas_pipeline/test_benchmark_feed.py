"""Offline tests for the daily export of stored brand observations."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow.parquet as pq

import build_daily_feeds as feeds


def sample():
    rows = [
        dict(domain=f"s{i}.example", brand=f"Store {i}", sector="Retail", region="EU",
             score=35, has_ucp=False, ucp_version="", has_llms_txt=False, has_a2a=False,
             blocked_ai_bots=[], partial=False, unavailable=[])
        for i in range(100)
    ]
    return {"meta": {"measured_at_utc": "2026-12-01T01:02:03Z", "brands_audited": 100}, "rows": rows}


class BenchmarkFeed(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.source = self.base / "data" / "ucp_geo_benchmark_top100.json"
        self.source.parent.mkdir()
        self.output = self.base / "datasets" / feeds.BENCHMARK_SLUG

    def build(self, payload):
        self.source.write_text(json.dumps(payload), encoding="utf-8")
        result = feeds.build_benchmark(self.source, self.output)
        table = pq.read_table(self.output / "data" / "train-00000-of-00001.parquet")
        rows = [json.loads(line) for line in (self.output / "sample.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual(len(rows), table.num_rows)
        for row, parquet in zip(rows, table.to_pylist(), strict=True):
            for field in ("blocked_ai_bots", "unavailable"):
                if parquet[field] is not None:
                    parquet[field] = json.loads(parquet[field])
            self.assertEqual(parquet, row)
        return result, table, rows, (self.output / "README.md").read_text("utf-8")

    def test_partial_and_complete_rows_survive_both_formats(self):
        data = sample()
        data["meta"]["avg_score"] = 35.0
        data["rows"][0].update(
            partial=True, score=None, has_ucp=True, ucp_version="2026-01-23",
            has_llms_txt=None, blocked_ai_bots=None, unavailable=["llms.txt", "robots.txt"],
        )
        info, table, rows, card = self.build(data)
        self.assertEqual((info["complete_count"], info["partial_count"], info["avg_score"]), (99, 1, 35.0))
        self.assertEqual(info["coverage"], {"ucp": 100, "llms_txt": 99, "robots": 99, "a2a": 100})
        self.assertEqual(rows[-1], data["rows"][0])
        self.assertEqual(rows[0]["blocked_ai_bots"], [])
        self.assertEqual(table.column("score").null_count, 1)
        self.assertEqual(str(table.column("score").type), "int64")
        self.assertEqual(str(table.column("has_llms_txt").type), "bool")
        self.assertIn("| `ucp` | 100 | 1 | 1.0% |", card)
        self.assertIn("| `robots.txt` | 99 | 0 | 0.0% |", card)
        self.assertIn(data["meta"]["measured_at_utc"], card)

    def test_old_placeholders_do_not_count_as_scores_or_observations(self):
        data = sample()
        data["rows"][0].update(score=80, has_ucp=True, ucp_version="2026-01-23")
        for row in data["rows"][1:6]:
            row.update(partial=True, unavailable=["ucp", "llms.txt", "robots.txt", "a2a"])
        data["meta"]["avg_score"] = 35.0
        info, _, rows, card = self.build(data)
        self.assertEqual(info["complete_count"], 95)
        self.assertEqual(info["partial_count"], 5)
        self.assertTrue(info["partial"])
        self.assertEqual(info["avg_score"], round((94 * 35 + 80) / 95, 1))
        self.assertIn("| `ucp` | 95 | 1 | 1.0% |", card)
        for row in rows[-5:]:
            for field in ("score", "has_ucp", "ucp_version", "has_llms_txt", "has_a2a", "blocked_ai_bots"):
                self.assertIsNone(row[field])

    def test_arrow_types_stable_after_all_checks_recover(self):
        data = sample()
        _, before, _, _ = self.build(data)
        data["rows"][0].update(partial=True, unavailable=["ucp"], has_ucp=None, ucp_version=None, score=None)
        _, after, _, _ = self.build(data)
        self.assertEqual(before.schema, after.schema)
        self.assertEqual(after.column("has_ucp").null_count, 1)

    def test_invalid_coverage_or_measurements_fail_before_export(self):
        for changes in (
            {"score": None}, {"score": False}, {"score": 101}, {"partial": "false"},
            {"unavailable": ["ucp"]}, {"partial": True, "unavailable": ["unknown"]},
            {"partial": True, "unavailable": ["ucp", "ucp"]}, {"has_ucp": "false"},
            {"has_a2a": None}, {"blocked_ai_bots": "[]"}, {"domain": "s1.example"},
        ):
            with self.subTest(changes=changes):
                data = sample()
                data["rows"][0].update(changes)
                with self.assertRaises(ValueError):
                    feeds.benchmark_rows(data)
        data = sample()
        for row in data["rows"][:26]:
            row.update(partial=True, unavailable=["a2a"])
        with self.assertRaisesRegex(ValueError, "75 complete"):
            feeds.benchmark_rows(data)

    def test_allow_partial_records_a_failed_snapshot_and_excludes_it_from_uploads(self):
        data = sample()
        data["rows"].pop()
        self.source.write_text(json.dumps(data), encoding="utf-8")
        out = self.output.parent
        with patch.multiple(feeds, ROOT=self.base, OUT_DIR=out, FEEDS=[]), \
             patch.object(feeds, "load_actor_module", side_effect=AssertionError("offline")), \
             patch.object(sys, "argv", ["test", "--allow-partial"]), redirect_stdout(io.StringIO()), \
             redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            feeds.main()
        self.assertEqual(error.exception.code, 1)
        receipt = json.loads((out / "manifest.json").read_text("utf-8"))["feeds"]
        self.assertEqual(len(receipt), 1)
        self.assertEqual(receipt[0]["status"], "ERROR")
        self.assertEqual(receipt[0]["dataset_slug"], feeds.BENCHMARK_SLUG)
        self.assertEqual(receipt[0]["rows"], 0)

    def test_run_one_feed_catches_post_fetch_errors_and_uses_hf_namespace(self):
        feed = feeds.FEEDS[0]
        with patch.dict(os.environ, {"HF_NAMESPACE": "partner-org"}):
            card = feeds.render_dataset_card(feed, 1, [("id", "string")], "2026-12-19T00:00:00Z")
        self.assertIn(f'load_dataset("partner-org/{feed["dataset_slug"]}"', card)

        out = self.output.parent
        with patch.object(feeds, "OUT_DIR", out), \
             patch.object(feeds, "load_actor_module", return_value=SimpleNamespace(collect_records=lambda cfg: [{"id": float("nan")}])), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            receipt = feeds._run_one_feed(feed, "2026-12-19T00:00:00Z")
        self.assertEqual(receipt["status"], "ERROR")
        self.assertEqual(receipt["rows"], 0)
        self.assertIn("nan", receipt["error"].lower())
        self.assertFalse((out / feed["dataset_slug"] / "data" / "train-00000-of-00001.parquet").exists())

    def test_allow_partial_fails_when_all_live_feeds_fail_even_if_benchmark_passes(self):
        data = sample()
        self.source.write_text(json.dumps(data), encoding="utf-8")
        out = self.output.parent
        with patch.multiple(feeds, ROOT=self.base, OUT_DIR=out), \
             patch.object(feeds, "load_actor_module", side_effect=RuntimeError("live outage")), \
             patch.object(sys, "argv", ["test", "--allow-partial"]), redirect_stdout(io.StringIO()), \
             redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            feeds.main()
        self.assertEqual(error.exception.code, 1)
        manifest = json.loads((out / "manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["live_passed"], 0)
        self.assertEqual(manifest["live_total"], len(feeds.FEEDS))
        self.assertEqual(manifest["benchmark_status"], "PASS")

    def test_normalize_for_parquet_handles_mixed_scalar_types_without_arrow_type_error(self):
        rows = [
            {"id": 101, "flag": True, "mixed_bool_int": True, "num": 1, "clean_bool": True, "nested_or_scalar": {"a": 1}},
            {"id": "A-102", "flag": "yes", "mixed_bool_int": 2, "num": 2.5, "clean_bool": False, "nested_or_scalar": 42},
            {"id": None, "flag": None, "mixed_bool_int": None, "num": None, "clean_bool": None, "nested_or_scalar": None},
        ]
        df = feeds.normalize_for_parquet(rows)
        pq_path = self.base / "mixed.parquet"
        df.to_parquet(pq_path, index=False, engine="pyarrow", compression="snappy")
        table = pq.read_table(pq_path)
        self.assertEqual(table.num_rows, 3)
        self.assertEqual(table.column("id").to_pylist(), ["101", "A-102", None])
        self.assertEqual(table.column("flag").to_pylist(), ["True", "yes", None])
        self.assertEqual(table.column("mixed_bool_int").to_pylist(), ["True", "2", None])
        self.assertEqual(table.column("nested_or_scalar").to_pylist(), ['{"a": 1}', "42", None])
        # Homogeneous numeric (int+float) and boolean columns stay strongly typed.
        self.assertEqual(str(table.column("num").type), "double")
        self.assertEqual(str(table.column("clean_bool").type), "bool")

    def test_per_feed_timeout_does_not_block_healthy_feeds_or_manifest_emission(self):
        data = sample()
        self.source.write_text(json.dumps(data), encoding="utf-8")
        out = self.output.parent
        release_hung = threading.Event()
        hung_finished = threading.Event()
        self.addCleanup(release_hung.set)

        slow_feed = feeds.FEEDS[0]
        fast_feed = feeds.FEEDS[1]

        def fake_load(slug):
            if slug == slow_feed["actor_slug"]:
                def _hung(_cfg):
                    try:
                        release_hung.wait(timeout=5)
                        return []
                    finally:
                        hung_finished.set()
                return SimpleNamespace(collect_records=_hung)
            return SimpleNamespace(collect_records=lambda cfg: [{"id": "ok-1", "count": 7}])

        with patch.multiple(
            feeds,
            ROOT=self.base,
            OUT_DIR=out,
            FEEDS=[slow_feed, fast_feed],
            FEED_TIMEOUT_SECONDS=0.08,
        ), patch.object(feeds, "load_actor_module", side_effect=fake_load), \
           patch.object(sys, "argv", ["test", "--allow-partial", "--min-live-feeds", "1"]), \
           redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            feeds.main()
            self.assertFalse(hung_finished.is_set(), "main() must return before hung worker unblocks")
            release_hung.set()
            self.assertTrue(hung_finished.wait(timeout=2))

        manifest = json.loads((out / "manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["live_passed"], 1)
        self.assertEqual(manifest["live_total"], 2)
        self.assertEqual(manifest["benchmark_status"], "PASS")
        by_slug = {f["dataset_slug"]: f for f in manifest["feeds"]}
        self.assertEqual(by_slug[slow_feed["dataset_slug"]]["status"], "TIMEOUT")
        self.assertEqual(by_slug[fast_feed["dataset_slug"]]["status"], "PASS")
        self.assertTrue((out / fast_feed["dataset_slug"] / "data" / "train-00000-of-00001.parquet").exists())

    def test_dataset_card_mentions_tempo_mpp_and_x402(self):
        card = feeds.render_dataset_card(feeds.FEEDS[0], 5, [("id", "string")], "2026-12-26T00:00:00Z")
        self.assertIn("Tempo MPP", card)
        self.assertIn("Base/Solana USDC", card)

    def test_early_slow_feed_does_not_starve_queued_feeds(self):
        """Bug #14: With 2 workers and 4 feeds, slow feed 0 must NOT starve queued feeds 1-3."""
        out = self.output.parent
        release_slow = threading.Event()
        slow_done = threading.Event()
        self.addCleanup(release_slow.set)

        four_feeds = feeds.FEEDS[:4]
        slow_slug = four_feeds[0]["actor_slug"]

        def fake_load(slug):
            if slug == slow_slug:
                def _slow(_cfg):
                    try:
                        release_slow.wait(timeout=1.0)
                        return []
                    finally:
                        slow_done.set()
                return SimpleNamespace(collect_records=_slow)
            return SimpleNamespace(collect_records=lambda _cfg, s=slug: [{"id": f"ok-{s}"}])

        with patch.multiple(
            feeds,
            OUT_DIR=out,
            FEEDS=four_feeds,
            FEED_TIMEOUT_SECONDS=0.4,
            LIVE_FEED_MAX_WORKERS=2,
        ), patch.object(feeds, "load_actor_module", side_effect=fake_load), \
           redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            receipt, timed_out = feeds._run_live_feeds("2026-12-26T00:00:00Z")
            self.assertTrue(timed_out)
            self.assertFalse(slow_done.is_set(), "_run_live_feeds must not wait for hung worker 0")
            release_slow.set()
            self.assertTrue(slow_done.wait(timeout=2.0))

        self.assertEqual([r["dataset_slug"] for r in receipt], [f["dataset_slug"] for f in four_feeds])
        self.assertEqual(receipt[0]["status"], "TIMEOUT")
        for idx in (1, 2, 3):
            self.assertEqual(receipt[idx]["status"], "PASS", f"Queued feed {idx} was starved!")

    def test_queued_feeds_receive_full_per_feed_budget_after_earlier_timeout(self):
        """Bug #14: Queued feeds starting near/after feed 0 timeout still get their own per-feed deadline."""
        out = self.output.parent
        release_slow = threading.Event()
        slow_done = threading.Event()
        self.addCleanup(release_slow.set)

        four_feeds = feeds.FEEDS[:4]
        slow_slug = four_feeds[0]["actor_slug"]

        def fake_load(slug):
            if slug == slow_slug:
                def _slow(_cfg):
                    try:
                        release_slow.wait(timeout=1.5)
                        return []
                    finally:
                        slow_done.set()
                return SimpleNamespace(collect_records=_slow)
            def _steady(_cfg, s=slug):
                time.sleep(0.18)
                return [{"id": f"ok-{s}"}]
            return SimpleNamespace(collect_records=_steady)

        with patch.multiple(
            feeds,
            OUT_DIR=out,
            FEEDS=four_feeds,
            FEED_TIMEOUT_SECONDS=0.4,
            LIVE_FEED_MAX_WORKERS=2,
        ), patch.object(feeds, "load_actor_module", side_effect=fake_load), \
           redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            receipt, timed_out = feeds._run_live_feeds("2026-12-26T00:00:00Z")
            self.assertTrue(timed_out)
            release_slow.set()
            self.assertTrue(slow_done.wait(timeout=2.0))

        self.assertEqual(receipt[0]["status"], "TIMEOUT")
        for idx in (1, 2, 3):
            self.assertEqual(receipt[idx]["status"], "PASS", f"Queued feed {idx} failed per-feed deadline!")

    def test_all_workers_hung_cancels_unstarted_queued_feeds_without_hanging(self):
        """When every worker thread is hung, queued feeds fail closed promptly as TIMEOUT."""
        out = self.output.parent
        release = threading.Event()
        done_events = [threading.Event(), threading.Event()]
        self.addCleanup(release.set)

        three_feeds = feeds.FEEDS[:3]
        hung_map = {three_feeds[0]["actor_slug"]: done_events[0], three_feeds[1]["actor_slug"]: done_events[1]}

        def fake_load(slug):
            if slug in hung_map:
                ev = hung_map[slug]
                def _hung(_cfg):
                    try:
                        release.wait(timeout=2.0)
                        return []
                    finally:
                        ev.set()
                return SimpleNamespace(collect_records=_hung)
            return SimpleNamespace(collect_records=lambda _cfg: [{"id": "queued"}])

        t0 = time.monotonic()
        with patch.multiple(
            feeds,
            OUT_DIR=out,
            FEEDS=three_feeds,
            FEED_TIMEOUT_SECONDS=0.15,
            LIVE_FEED_MAX_WORKERS=2,
        ), patch.object(feeds, "load_actor_module", side_effect=fake_load), \
           redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            receipt, timed_out = feeds._run_live_feeds("2026-12-26T00:00:00Z")
            elapsed = time.monotonic() - t0
            release.set()
            for ev in done_events:
                self.assertTrue(ev.wait(timeout=2.0))

        self.assertTrue(timed_out)
        self.assertLess(elapsed, 0.8, "Must not stall waiting for all-hung workers")
        self.assertEqual([r["status"] for r in receipt], ["TIMEOUT", "TIMEOUT", "TIMEOUT"])


if __name__ == "__main__":
    unittest.main()
