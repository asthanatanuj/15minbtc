from datetime import date, datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from btc15 import tardis_coinbase as module


class FakeResponse:
    def __init__(self, data, start, end, etag='"etag-v1"', status=206):
        self.data = data[start:min(end + 1, len(data))] if status == 206 else b""
        self.status_code = status
        self.headers = {
            "Content-Range": f"bytes {start}-{start + len(self.data) - 1}/{len(data)}",
            "Content-Length": str(len(self.data)),
            "ETag": etag,
        }

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def raise_for_status(self):
        if self.status_code >= 400:
            raise module.requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size):
        yield self.data


class FakeSession:
    def __init__(self, data, calls, etag='"etag-v1"'):
        self.data, self.calls, self.etag = data, calls, etag

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get(self, url, headers, **kwargs):
        start, end = map(int, headers["Range"][6:].split("-"))
        self.calls.append((start, end))
        etag = self.etag(start) if callable(self.etag) else self.etag
        return FakeResponse(self.data, start, end, etag=etag)


class TardisTests(unittest.TestCase):
    def test_exact_two_year_sample_window(self):
        days = module.sample_dates(date(2026, 12, 4))
        self.assertEqual(len(days), 24)
        self.assertEqual(days[0], date(2025, 1, 1))
        self.assertEqual(days[-1], date(2026, 12, 1))
        self.assertTrue(all(d.day == 1 for d in days))

    def test_resume_uses_correct_ranges_and_hash(self):
        data = gzip.compress(b"timestamp,price\n" + b"123456,98765\n" * 20)
        calls = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(module, "CACHE", Path(tmp)), patch.object(module, "RANGE_BYTES", 16):
            path = module.sample_path(date(2025, 1, 1), "trades")
            path.parent.mkdir()
            path.with_suffix(".gz.part").write_bytes(data[:9])
            with patch.object(module.requests, "Session", return_value=FakeSession(data, calls)):
                result = module.download_one(date(2025, 1, 1), "trades")
            self.assertEqual(calls[0][0], 9)
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
            self.assertTrue(all(end - start + 1 <= 16 for start, end in calls))

    def test_known_quota_blocks_requests_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(module, "CACHE", Path(tmp)):
            (Path(tmp) / "transfer_limit.json").write_text(json.dumps({"blocked_until": time.time() + 100}))
            with patch.object(module.requests, "Session") as session:
                with self.assertRaises(module.TransferQuotaReached):
                    module.download_one(date(2025, 1, 1), "trades")
                session.assert_not_called()

    def test_partial_gzip_recovery_keeps_complete_csv_rows(self):
        original = b"timestamp,price\n1,100\n2,101\n3,102\n"
        data = gzip.compress(original)
        with tempfile.TemporaryDirectory() as tmp, patch.object(module, "CACHE", Path(tmp)):
            path = module.sample_path(date(2025, 1, 1), "book_snapshot_25").with_suffix(".gz.part")
            path.parent.mkdir()
            path.write_bytes(data[:-10])
            target = module.complete_prefix(date(2025, 1, 1))
            recovered = gzip.decompress(target.read_bytes())
            self.assertTrue(recovered.endswith(b"\n"))
            self.assertTrue(original.startswith(recovered))
            self.assertTrue(target.with_suffix(".gz.json").exists())

    def test_future_book_states_cannot_change_earlier_micro_features(self):
        begin = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
        known = (begin * 1_000_000 + np.arange(1, 3001) * 50_000).astype(np.int64)
        n = len(known)
        book = dict(known=known, event=known - 1000, bid=np.full(n, 100.),
                    ask=np.full(n, 101.), bid_size=np.full(n, 2.), ask_size=np.full(n, 1.),
                    bid_depth=np.full(n, 2000.), ask_depth=np.full(n, 1000.))
        t = (begin * 1_000_000 + np.arange(1, 1501) * 100_000).astype(np.int64)
        trades = dict(known=t, event=t - 2000, since=np.full(len(t), t[0]),
                      buy_cum=np.r_[0., np.cumsum(np.ones(len(t)))],
                      sell_cum=np.r_[0., np.cumsum(np.full(len(t), 2.))])
        a = module.rebuild_micro(date(2025, 1, 1), trades, book).at(begin + 90)
        changed = {k: v.copy() for k, v in book.items()}
        future = known > (begin + 100) * 1_000_000
        changed["bid"][future] = 10000
        changed["ask"][future] = 10001
        b = module.rebuild_micro(date(2025, 1, 1), trades, changed).at(begin + 90)
        self.assertEqual(a, b)
        self.assertEqual(a["payload"]["mid"], 100.5)
        self.assertEqual(a["payload"]["coverage_60s"], 1)

    def test_shared_inputs_exclude_unavailable_quotes_and_native_update_counts(self):
        names = ["price_return", "terminal_flow", "pressure_book_imbalance",
                 "pressure_queue_ofi_10", "pressure_queue_updates_10",
                 "pressure_bitstamp_quote_basis", "quote_yes_bid", "context_strike_distance",
                 "context_time_sin"]
        self.assertEqual(module.shared_indices(names), [0, 1, 2, 3, 8])

    def test_complete_prefix_rebuilds_only_when_partial_grows(self):
        original = b"timestamp,price\n1,100\n2,101\n3,102\n4,103\n5,104\n"
        data = gzip.compress(original)
        day = date(2025, 1, 1)
        with tempfile.TemporaryDirectory() as tmp, patch.object(module, "CACHE", Path(tmp)):
            part = module.sample_path(day, "book_snapshot_25").with_suffix(".gz.part")
            part.parent.mkdir()
            part.write_bytes(data[:-18])
            t1 = module.complete_prefix(day)
            size1 = len(gzip.decompress(t1.read_bytes()))
            # Second call with unchanged .part reuses recovered prefix without touching it.
            t1.write_bytes(gzip.compress(b"sentinel\n"))
            t2 = module.complete_prefix(day)
            self.assertEqual(gzip.decompress(t2.read_bytes()), b"sentinel\n")
            # Growing .part invalidates cached prefix and recovers the longer prefix.
            part.write_bytes(data[:-4])
            t3 = module.complete_prefix(day)
            size3 = len(gzip.decompress(t3.read_bytes()))
            self.assertGreaterEqual(size3, size1)
            meta = json.loads(t3.with_suffix(".gz.json").read_text())
            self.assertEqual(meta["source_compressed_bytes"], len(data) - 4)

    def test_feature_cache_invalidation_for_partial_and_complete_books(self):
        day = date(2025, 1, 1)
        names = ["f1", "f2"]
        with tempfile.TemporaryDirectory() as tmp, patch.object(module, "CACHE", Path(tmp)):
            trades = module.sample_path(day, "trades")
            trades.parent.mkdir(parents=True)
            trades.write_bytes(b"t")
            book = module.sample_path(day, "book_snapshot_25")
            part = book.with_suffix(".gz.part")
            part.write_bytes(b"123456")
            prefix = book.parent / "book_snapshot_25.prefix.csv.gz"
            prefix.write_bytes(b"p")
            prefix.with_suffix(".gz.json").write_text(json.dumps({"source_compressed_bytes": 6}))

            v1_partial = {"feature_names": names, "partial_day": True, "book_file": str(prefix)}
            self.assertIsNone(module.cache_stale_reason(day, v1_partial, names))

            # Expanding partial .part invalidates cache.
            part.write_bytes(b"1234567890")
            self.assertEqual(module.cache_stale_reason(day, v1_partial, names), "partial_book_grew")

            # Arriving complete book_snapshot_25 invalidates v1 partial cache.
            book.write_bytes(b"complete")
            self.assertEqual(module.cache_stale_reason(day, v1_partial, names), "book_completeness_changed")

            # Complete v2 cache with matching fingerprints stays valid.
            v2_complete = {
                "feature_names": names,
                "feature_version": module.FEATURE_VERSION,
                "source_fingerprints": module.source_fingerprints(day, names),
            }
            self.assertIsNone(module.cache_stale_reason(day, v2_complete, names))
            trades.write_bytes(b"changed_trades")
            self.assertEqual(module.cache_stale_reason(day, v2_complete, names), "source_fingerprint_changed")

    def test_download_etag_change_resets_part_and_stop_event_aborts(self):
        data = gzip.compress(b"timestamp,price\n" + b"123456,98765\n" * 20)
        calls = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(module, "CACHE", Path(tmp)), patch.object(module, "RANGE_BYTES", 16):
            path = module.sample_path(date(2025, 2, 1), "trades")
            path.parent.mkdir()
            path.with_suffix(".gz.part").write_bytes(data[:9])
            path.with_suffix(".gz.part.json").write_text(json.dumps({"etag": '"old-etag"', "total": len(data)}))
            with patch.object(module.requests, "Session", return_value=FakeSession(data, calls, etag='"new-etag"')), patch.object(module.time, "sleep"):
                res = module.download_one(date(2025, 2, 1), "trades")
            self.assertEqual(calls[0], (9, 24))
            self.assertEqual(calls[1], (0, 15))
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(res["etag"], '"new-etag"')

            stop = threading.Event()
            stop.set()
            with self.assertRaises(module.TransferQuotaReached):
                module.download_one(date(2025, 3, 1), "trades", stop_event=stop)

    def test_resolve_run_dir_and_frozen_run_protection(self):
        self.assertEqual(module.resolve_run_dir(None), module.RUN)
        self.assertEqual(module.resolve_run_dir("20261204-tardis-v2"), module.DEFAULT_RUNS_ROOT / "20261204-tardis-v2")
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "scored"
            run_dir.mkdir()
            (run_dir / "report.json").write_text("{}")
            with self.assertRaises(RuntimeError):
                module.train_models(run_dir=run_dir)


if __name__ == "__main__":
    unittest.main()
