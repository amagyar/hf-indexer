"""Unit tests for the pipeline parsing and Parquet typing logic.

Runs with the standard library only (no pytest dependency):

    python3 -m unittest discover -s tests/unit -v

Requires the pipeline deps (requests/pandas/pyarrow) for imports and the
builder test - the same set CI installs for the fixture generator.
"""

import gzip
import json
import os
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import build_parquet as bp  # noqa: E402
import fetch_updates as fu  # noqa: E402


class ParseHasWeightsTest(unittest.TestCase):
    """The weight-presence rule: true iff any authoritative signal exists."""

    def test_readme_only_repo_is_false(self):
        m = {"id": "user/empty", "tags": ["transformers", "license:mit"],
             "downloads": 0, "likes": 0}
        self.assertIs(fu.model_to_record(m)["has_weights"], False)

    def test_safetensors_expansion_is_true(self):
        m = {"id": "org/real", "tags": ["safetensors"],
             "safetensors": {"total": 7_000_000_000}}
        self.assertIs(fu.model_to_record(m)["has_weights"], True)

    def test_gguf_expansion_is_true(self):
        m = {"id": "org/gguf", "tags": ["gguf"],
             "gguf": {"total": 8_000_000_000, "bits": 4}}
        self.assertIs(fu.model_to_record(m)["has_weights"], True)

    def test_format_tag_without_expansions_is_true(self):
        m = {"id": "org/onnx-export", "tags": ["onnx"]}
        self.assertIs(fu.model_to_record(m)["has_weights"], True)

    def test_size_tag_signal_is_true(self):
        m = {"id": "user/old-ckpt", "tags": ["pytorch", "size:3b"]}
        self.assertIs(fu.model_to_record(m)["has_weights"], True)

    def test_id_regex_signal_is_true(self):
        m = {"id": "user/thing-13b", "tags": []}
        self.assertIs(fu.model_to_record(m)["has_weights"], True)

    def test_record_schema_order_matches_record_keys(self):
        record = fu.model_to_record({"id": "org/x", "tags": ["gguf"],
                                     "gguf": {"total": 1}})
        self.assertEqual(list(record.keys()), list(fu.RECORD_KEYS))


class BuildParquetHasWeightsTest(unittest.TestCase):
    """The published column is a nullable boolean: null for un-swept records,
    never false (D2: unknown != confirmed-empty)."""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="hfidx-unit-")
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)

    def _state(self, path):
        records = [
            {"id": "org/swept-true", "author": "org", "url": "u",
             "size_b": 7.0, "format": "gguf", "license": "mit",
             "has_weights": True, "tags": [], "downloads": 1, "likes": 0,
             "created_at": "2026-01-01T00:00:00Z",
             "modified_at": "2026-01-02T00:00:00Z",
             "metrics_refreshed_at": "2026-01-03T00:00:00Z"},
            {"id": "org/swept-false", "author": "org", "url": "u",
             "size_b": None, "format": "unknown", "license": None,
             "has_weights": False, "tags": [], "downloads": 0, "likes": 0,
             "created_at": "2026-01-01T00:00:00Z",
             "modified_at": "2026-01-02T00:00:00Z",
             "metrics_refreshed_at": "2026-01-03T00:00:00Z"},
            # Legacy record: no has_weights key at all (not yet re-swept).
            {"id": "org/legacy-null", "author": "org", "url": "u",
             "size_b": 3.0, "format": "unknown", "license": "mit",
             "tags": [], "downloads": 5, "likes": 0,
             "created_at": "2026-01-01T00:00:00Z",
             "modified_at": "2026-01-02T00:00:00Z",
             "metrics_refreshed_at": "2026-01-03T00:00:00Z"},
        ]
        with gzip.open(path, "wt") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")

    def test_column_is_nullable_bool(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        jsonl = os.path.join(self.work, "models.jsonl.gz")
        self._state(jsonl)
        written = bp.build_parquet(jsonl, os.path.join(self.work, "models.parquet"))
        table = pa.concat_tables([pq.read_table(p) for p in written])

        self.assertEqual(table.schema.field("has_weights").type, "bool")
        values = dict(zip(table.column("id").to_pylist(),
                          table.column("has_weights").to_pylist()))
        self.assertIs(values["org/swept-true"], True)
        self.assertIs(values["org/swept-false"], False)
        self.assertIsNone(values["org/legacy-null"], "un-swept must be null, not false")



class PagesDownloadCredentialsTest(unittest.TestCase):
    """HF_TOKEN must only go to the HF API, never to the public Pages site."""

    def test_pages_download_sends_no_authorization(self):
        seen = {}

        def fake_get(url, **kwargs):
            seen.update(kwargs)
            return object()

        orig_get, orig_env = fu.requests.get, os.environ.get("HF_TOKEN")
        fu.requests.get = fake_get
        os.environ["HF_TOKEN"] = "hf_secret_for_test"
        try:
            fu._http_get("https://example.github.io/repo/models-000.jsonl.gz")
        finally:
            fu.requests.get = orig_get
            if orig_env is None:
                os.environ.pop("HF_TOKEN", None)
            else:
                os.environ["HF_TOKEN"] = orig_env
        self.assertNotIn("Authorization", seen.get("headers") or {})
        self.assertNotIn("hf_secret_for_test", repr(seen))

if __name__ == "__main__":
    unittest.main()


class ComputeRunLimitTest(unittest.TestCase):
    """Scheduled runs scale the sweep by time since the last run."""

    from datetime import datetime as _dt, timezone as _tz
    NOW = _dt(2026, 12, 16, 12, 0, tzinfo=_tz.utc)

    def limit(self, last_run_at, per_hour=83334):
        return fu.compute_run_limit(250_000, per_hour, 1_000_000, last_run_at, self.NOW)

    def test_normal_three_hour_gap_uses_base(self):
        self.assertEqual(self.limit("2026-12-16T09:00:00Z"), 250_002)

    def test_twelve_hour_gap_catches_up(self):
        self.assertEqual(self.limit("2026-12-16T00:00:00Z"), 1_000_000)

    def test_huge_gap_is_capped(self):
        self.assertEqual(self.limit("2026-12-01T00:00:00Z"), 1_000_000)

    def test_short_gap_never_goes_below_base(self):
        self.assertEqual(self.limit("2026-12-16T11:30:00Z"), 250_000)

    def test_unknown_or_future_last_run_uses_base(self):
        self.assertEqual(self.limit(None), 250_000)
        self.assertEqual(self.limit("garbage"), 250_000)
        self.assertEqual(self.limit("2026-12-17T00:00:00Z"), 250_000)

    def test_scaling_off_uses_base(self):
        self.assertEqual(self.limit("2026-12-16T00:00:00Z", per_hour=0), 250_000)


class SweepRateLimitTest(unittest.TestCase):
    """Rate-limit exhaustion mid-pass keeps progress instead of failing the run."""

    def setUp(self):
        self._orig = fu.fetch_hf_page

    def tearDown(self):
        fu.fetch_hf_page = self._orig

    def test_partial_progress_is_kept(self):
        calls = []

        def fake(cursor=None):
            calls.append(cursor)
            if len(calls) == 1:
                return [{"id": "a/1"}, {"id": "a/2"}], "c1"
            raise fu.RateLimitExhausted("429")

        fu.fetch_hf_page = fake
        models, cursor, exhausted = fu.backfill_or_sweep_pass("c0", 10_000, sweeping=True)
        self.assertEqual(len(models), 2)
        self.assertEqual(cursor, "c1")  # resume where the failed page would start
        self.assertFalse(exhausted)

    def test_failure_with_no_progress_still_raises(self):
        def fake(cursor=None):
            raise fu.RateLimitExhausted("429")

        fu.fetch_hf_page = fake
        with self.assertRaises(fu.RateLimitExhausted):
            fu.backfill_or_sweep_pass("c0", 10_000)

    def test_streaming_on_page_does_not_buffer_and_keeps_partial_progress(self):
        calls = []
        seen = []

        def fake(cursor=None):
            calls.append(cursor)
            if len(calls) == 1:
                return [{"id": "a/1"}, {"id": "a/2"}], "c1"
            raise fu.RateLimitExhausted("429")

        fu.fetch_hf_page = fake
        models, cursor, exhausted = fu.backfill_or_sweep_pass(
            "c0", 10_000, sweeping=True, on_page=lambda page: seen.extend(page)
        )
        self.assertEqual(models, [])
        self.assertEqual([m["id"] for m in seen], ["a/1", "a/2"])
        self.assertEqual(cursor, "c1")
        self.assertFalse(exhausted)

    def test_streaming_incremental_pass_stops_at_watermark(self):
        from datetime import datetime, timezone

        pages = [
            ([{"id": "a/new", "lastModified": "2026-12-17T12:00:00Z"},
              {"id": "a/old", "lastModified": "2026-12-17T10:00:00Z"}], "c1"),
        ]
        seen = []

        def fake(cursor=None):
            return pages.pop(0)

        fu.fetch_hf_page = fake
        wm = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
        returned = fu.incremental_pass(wm, on_page=lambda page: seen.extend(page))
        self.assertEqual(returned, [])
        self.assertEqual([m["id"] for m in seen], ["a/new"])
