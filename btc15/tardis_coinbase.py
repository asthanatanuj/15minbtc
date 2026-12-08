"""Cached free Coinbase sample downloads and isolated pressure-model research.

Only the first UTC day of each month is requested. No credentials, paid API,
live database writes, model pointer updates, or collector restarts.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data/external_tardis_coinbase"
BASELINE = ROOT / "artifacts/terminal_pressure_runs/20261204-pressure-v1"
DEFAULT_RUNS_ROOT = ROOT / "artifacts/terminal_pressure_runs"
RUN = DEFAULT_RUNS_ROOT / "20261204-tardis-v1"
DATA_TYPES = ("trades", "book_snapshot_25")
RANGE_BYTES = 8 * 1024 * 1024
FEATURE_VERSION = 2


class TransferQuotaReached(RuntimeError):
    pass


def save_json(path, payload):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def sample_dates(today=date(2026, 12, 4)):
    start = date(today.year - 2, today.month, today.day)
    return [date(y, m, 1) for y in range(start.year, today.year + 1)
            for m in range(1, 13) if start <= date(y, m, 1) <= today]


def sample_path(day, kind):
    return CACHE / day.isoformat() / (kind + ".csv.gz")


def sample_url(day, kind):
    assert day.day == 1 and kind in DATA_TYPES
    return f"https://datasets.tardis.dev/v1/coinbase/{kind}/{day:%Y/%m/%d}/BTC-USD.csv.gz"


def resolve_run_dir(run_dir: Path | str | None = None) -> Path:
    if run_dir is None:
        return RUN
    candidate = Path(run_dir)
    if candidate.is_absolute() or len(candidate.parts) > 1:
        return candidate if candidate.is_absolute() else ROOT / candidate
    return DEFAULT_RUNS_ROOT / candidate


def _file_sha256(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(4 * 1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _quota_status() -> dict:
    quota_path = CACHE / "transfer_limit.json"
    if not quota_path.exists():
        return {"blocked": False}
    record = json.loads(quota_path.read_text(encoding="utf-8"))
    blocked_until = float(record.get("blocked_until", 0) or 0)
    now = time.time()
    blocked = blocked_until > now
    out = dict(record, blocked=blocked)
    if record.get("observed_at"):
        out["observed_at_utc"] = datetime.fromtimestamp(float(record["observed_at"]), tz=timezone.utc).isoformat()
    if blocked_until > 0:
        out["blocked_until_utc"] = datetime.fromtimestamp(blocked_until, tz=timezone.utc).isoformat()
        out["remaining_seconds"] = max(0.0, round(blocked_until - now, 1))
    return out


def download_one(day, kind, stop_event: threading.Event | None = None):
    quota = _quota_status()
    if quota.get("blocked"):
        raise TransferQuotaReached("Provider transfer quota is still blocked; no request sent")
    if stop_event is not None and stop_event.is_set():
        raise TransferQuotaReached("Provider transfer quota reached by sibling worker; no request sent")
    path = sample_path(day, kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = path.with_suffix(path.suffix + ".json")
    if path.exists() and metadata_path.exists():
        metadata = json.loads(metadata_path.read_text())
        if path.stat().st_size == metadata["bytes"]:
            return dict(metadata, cache_hit=True)
    url = sample_url(day, kind)
    part = path.with_suffix(".gz.part")
    part_meta_path = path.with_suffix(".gz.part.json")
    for attempt in range(3):
        if stop_event is not None and stop_event.is_set():
            raise TransferQuotaReached("Download aborted after provider quota stop signal")
        try:
            offset = part.stat().st_size if part.exists() else 0
            part_meta = json.loads(part_meta_path.read_text()) if part_meta_path.exists() else {}
            total, etag = part_meta.get("total"), part_meta.get("etag")
            with requests.Session() as session:
                while total is None or offset < total:
                    if stop_event is not None and stop_event.is_set():
                        raise TransferQuotaReached("Download aborted after provider quota stop signal")
                    end = offset + RANGE_BYTES - 1
                    headers = {"Range": f"bytes={offset}-{end}"}
                    with session.get(url, stream=True, headers=headers, timeout=(15, 30)) as response:
                        if response.status_code == 429:
                            try:
                                error = response.json()
                            except ValueError:
                                error = {}
                            if error.get("code") == 277:
                                delay = float(error.get("retryAfterSeconds", 86400))
                                record = dict(code=277, message=error.get("message"), observed_at=time.time(),
                                              retry_after_seconds=delay, blocked_until=time.time() + delay)
                                save_json(CACHE / "transfer_limit.json", record)
                                if stop_event is not None:
                                    stop_event.set()
                                raise TransferQuotaReached("Tardis transfer quota reached; stop requests until valid access is available")
                        if response.status_code == 416 and offset > 0:
                            part.unlink(missing_ok=True)
                            part_meta_path.unlink(missing_ok=True)
                            raise ValueError("Partial file exceeded server range; reset partial buffer for retry")
                        response.raise_for_status()
                        resp_etag = response.headers.get("ETag")
                        if offset > 0 and etag and resp_etag and resp_etag != etag:
                            part.unlink(missing_ok=True)
                            part_meta_path.unlink(missing_ok=True)
                            raise ValueError("Remote ETag changed while resuming partial download; reset partial buffer")
                        content_range = response.headers.get("Content-Range", "")
                        if response.status_code == 206:
                            if not content_range.startswith(f"bytes {offset}-"):
                                raise ValueError("Server returned an unexpected byte range")
                            total = int(content_range.rsplit("/", 1)[1])
                        elif offset == 0:
                            total = int(response.headers["Content-Length"])
                            if total > RANGE_BYTES:
                                raise ValueError("Large response did not honor bounded Range request")
                        else:
                            raise ValueError("Server did not honor download resume")
                        if resp_etag:
                            etag = resp_etag
                        save_json(part_meta_path, dict(url=url, etag=etag, total=total, updated_at=time.time()))
                        expected = int(response.headers.get("Content-Length", "0"))
                        received = 0
                        with part.open("ab" if offset else "wb") as output:
                            for chunk in response.iter_content(chunk_size=65536):
                                if chunk:
                                    output.write(chunk)
                                    received += len(chunk)
                        if expected and received != expected:
                            raise ValueError(f"Incomplete byte range: {received} of {expected}")
                        offset += received
            actual = part.stat().st_size
            if actual != total:
                raise ValueError(f"Incomplete file: {actual} of {total}")
            with part.open("rb") as source:
                if source.read(2) != b"\x1f\x8b":
                    raise ValueError("Response is not a gzip dataset")
            digest = _file_sha256(part)
            part.replace(path)
            part_meta_path.unlink(missing_ok=True)
            metadata = dict(date=day.isoformat(), data_type=kind, url=url,
                            bytes=actual, sha256=digest, downloaded_at=time.time(), etag=etag)
            save_json(metadata_path, metadata)
            return dict(metadata, cache_hit=False)
        except TransferQuotaReached:
            raise
        except (requests.RequestException, OSError, ValueError) as exc:
            if attempt == 2:
                return dict(date=day.isoformat(), data_type=kind, url=url, error=str(exc)[:300])
            time.sleep(2 * (attempt + 1))


def inventory_snapshot(*, verify_sha256: bool = False) -> dict:
    """Inspect on-disk raw files, partial buffers, feature caches, and quota state offline."""
    import joblib

    dates = sample_dates()
    completed, partials, missing = [], [], []
    sha_failures = []
    for day in dates:
        for kind in DATA_TYPES:
            path = sample_path(day, kind)
            meta_path = path.with_suffix(path.suffix + ".json")
            part_path = path.with_suffix(".gz.part")
            if path.exists():
                actual_bytes = path.stat().st_size
                meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
                item = {
                    "date": day.isoformat(),
                    "kind": kind,
                    "bytes": actual_bytes,
                    "has_metadata": meta_path.exists(),
                    "size_matches_metadata": (meta.get("bytes") == actual_bytes) if meta else False,
                }
                if verify_sha256 and meta.get("sha256"):
                    actual_sha = _file_sha256(path)
                    sha_ok = actual_sha == meta["sha256"]
                    item["sha256_ok"] = sha_ok
                    if not sha_ok:
                        sha_failures.append(f"{day.isoformat()}/{kind}")
                completed.append(item)
            elif part_path.exists() and part_path.stat().st_size > 0:
                prefix_path = part_path.parent / f"{kind}.prefix.csv.gz"
                prefix_meta_path = prefix_path.with_suffix(".gz.json")
                prefix_meta = json.loads(prefix_meta_path.read_text(encoding="utf-8")) if prefix_meta_path.exists() else {}
                partials.append({
                    "date": day.isoformat(),
                    "kind": kind,
                    "part_bytes": part_path.stat().st_size,
                    "prefix_exists": prefix_path.exists(),
                    "prefix_source_bytes": prefix_meta.get("source_compressed_bytes"),
                })
            else:
                missing.append({"date": day.isoformat(), "kind": kind})

    names = None
    baseline_dataset = BASELINE / "dataset.joblib"
    if baseline_dataset.exists():
        names = joblib.load(baseline_dataset)["feature_names"]
    features_summary = []
    feat_dir = CACHE / "features"
    if feat_dir.exists():
        for p in sorted(feat_dir.glob("20*.joblib")):
            cached = joblib.load(p)
            day = date.fromisoformat(p.stem)
            stale_reason = cache_stale_reason(day, cached, names) if names is not None else None
            features_summary.append({
                "date": p.stem,
                "decisions": len(cached["rows"]),
                "queue_hours": round(cached["queue_valid_seconds"] / 3600.0, 4),
                "partial_day": bool(cached.get("partial_day", False)),
                "stale_reason": stale_reason,
            })

    feature_dates = {f["date"] for f in features_summary}
    return {
        "requested_dates": [d.isoformat() for d in dates],
        "requested_files": len(dates) * len(DATA_TYPES),
        "completed_files": len(completed),
        "completed_bytes": sum(c["bytes"] for c in completed),
        "partial_files": partials,
        "missing_files_count": len(missing),
        "missing_dates_summary": sorted({m["date"] for m in missing}),
        "sha256_failures": sha_failures,
        "quota": _quota_status(),
        "feature_days": features_summary,
        "total_feature_decisions": sum(f["decisions"] for f in features_summary),
        "total_feature_queue_hours": round(sum(f["queue_hours"] for f in features_summary), 4),
        "stale_feature_days": [f["date"] for f in features_summary if f["stale_reason"]],
        "partition_readiness": {
            "external_train_days": [d for d in sorted(feature_dates) if d < "2026-10-01"],
            "external_validation_oct_2026": "2026-10-01" in feature_dates,
            "external_test_nov_2026": "2026-11-01" in feature_dates,
            "excluded_dec_2026_raw_present": any(sample_path(date(2026, 12, 1), k).exists() for k in DATA_TYPES),
        },
    }


def download_all():
    CACHE.mkdir(parents=True, exist_ok=True)
    if _quota_status().get("blocked"):
        raise TransferQuotaReached("Recorded provider transfer quota has not reset; no new requests sent")
    dates = sample_dates()
    plan = dict(created_at=time.time(), dates=[d.isoformat() for d in dates],
                data_types=list(DATA_TYPES), symbol="BTC-USD", exchange="coinbase",
                paid_access=False, download_workers=2,
                december_2026_use="Downloaded but excluded from training; overlaps local validation.",
                files=[])
    save_json(CACHE / "manifest.json", plan)
    tasks = [(d, kind) for d in dates for kind in DATA_TYPES]
    stop_event = threading.Event()
    print(f"Downloading {len(tasks)} free daily files across {len(dates)} months; 2 workers; resumable cache.", flush=True)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(download_one, day, kind, stop_event) for day, kind in tasks]
            for i, future in enumerate(futures, 1):
                item = future.result()
                plan["files"].append(item)
                save_json(CACHE / "manifest.json", plan)
                if "error" in item:
                    print(f"{i}/{len(tasks)} FAILED {item['date']} {item['data_type']}: {item['error']}", flush=True)
                else:
                    mb = item["bytes"] / 1e6
                    state = "cached" if item["cache_hit"] else "downloaded"
                    print(f"{i}/{len(tasks)} {state} {item['date']} {item['data_type']} {mb:.1f} MB", flush=True)
    finally:
        errors = [f for f in plan["files"] if "error" in f]
        snap = inventory_snapshot()
        plan.update(
            completed_at=time.time(),
            total_bytes=snap["completed_bytes"],
            completed_files=snap["completed_files"],
            partial_files=snap["partial_files"],
            quota=snap["quota"],
            failures=len(errors),
        )
        save_json(CACHE / "manifest.json", plan)
    print(json.dumps({k: plan[k] for k in ("total_bytes", "failures")}), flush=True)
    if errors:
        raise RuntimeError("Some files were unavailable; successes remain cached for a bounded retry.")


def numerical_runtime():
    os.environ.setdefault("POLARS_MAX_THREADS", "2")
    import sys
    runtime = ROOT / "data/research_tools/tardis_runtime"
    if not runtime.is_dir():
        from btcdesk.paths import recording_root
        runtime = recording_root(ROOT) / "data/research_tools/tardis_runtime"
    if runtime.is_dir() and str(runtime) not in sys.path:
        sys.path.insert(0, str(runtime))
    import polars as pl
    return pl


def read_trades(path):
    import numpy as np
    pl = numerical_runtime()
    df = (pl.scan_csv(path, schema_overrides={"timestamp": pl.Int64, "local_timestamp": pl.Int64,
              "id": pl.Int64, "price": pl.Float64, "amount": pl.Float64})
          .select("timestamp", "local_timestamp", "id", "side", "price", "amount")
          .collect(engine="streaming"))
    event = df["timestamp"].to_numpy()
    known = np.maximum.accumulate(np.maximum(event, df["local_timestamp"].to_numpy()))
    price, size = df["price"].to_numpy(), df["amount"].to_numpy()
    buy = df["side"].to_numpy() == "buy"
    if not np.isin(df["side"].to_numpy(), ["buy", "sell"]).all():
        raise ValueError("Archive includes unknown aggressor sides")
    if not np.all(np.isfinite(price) & np.isfinite(size) & (price > 0) & (size > 0)):
        raise ValueError("Invalid historical trade values")
    ids = df["id"].to_numpy()
    reset = np.ones(len(known), dtype=bool)
    reset[1:] = (np.diff(known) > 5_000_000) | (np.diff(ids) != 1) | (np.diff(event) < 0)
    since = np.maximum.accumulate(np.where(reset, known, known[0]))
    bucket = known // 5_000_000 * 5
    start = np.r_[0, np.flatnonzero(np.diff(bucket)) + 1]
    end = np.r_[start[1:], len(bucket)]
    usd = price * size
    buy_usd, sell_usd = np.where(buy, usd, 0), np.where(buy, 0, usd)
    highs, lows = np.maximum.reduceat(price, start), np.minimum.reduceat(price, start)
    buy_sum, sell_sum = np.add.reduceat(buy_usd, start), np.add.reduceat(sell_usd, start)
    buckets = {int(bucket[a]): [float(price[a]), float(h), float(l), float(price[b - 1]),
                               float(bu), float(se), int(b - a)]
               for a, b, h, l, bu, se in zip(start, end, highs, lows, buy_sum, sell_sum)}
    return dict(event=np.maximum.accumulate(event), known=known, since=since,
                buy_cum=np.r_[0., np.cumsum(np.where(buy, size, 0))],
                sell_cum=np.r_[0., np.cumsum(np.where(buy, 0, size))],
                buckets=buckets, count=len(known), resets=int(reset.sum()))


def read_book(path):
    """Project the top ten levels and reduce captures to causal 50ms endpoints."""
    import numpy as np
    pl = numerical_runtime()
    fields = ["timestamp", "local_timestamp"] + [
        f"{side}[{i}].{field}" for i in range(10) for side in ("asks", "bids") for field in ("price", "amount")]
    overrides = {f: pl.Int64 if f.endswith("timestamp") else pl.Float64 for f in fields}
    frame = pl.scan_csv(path, schema_overrides=overrides)
    frame = frame.select(
        pl.max_horizontal("timestamp", "local_timestamp").cum_max().alias("known"),
        pl.col("timestamp").alias("event"),
        pl.col("bids[0].price").alias("bid"), pl.col("bids[0].amount").alias("bid_size"),
        pl.col("asks[0].price").alias("ask"), pl.col("asks[0].amount").alias("ask_size"),
        pl.sum_horizontal([pl.col(f"bids[{i}].price") * pl.col(f"bids[{i}].amount") for i in range(10)]).alias("bid_depth"),
        pl.sum_horizontal([pl.col(f"asks[{i}].price") * pl.col(f"asks[{i}].amount") for i in range(10)]).alias("ask_depth"),
    ).filter((pl.col("bid") > 0) & (pl.col("ask") > pl.col("bid")) &
             (pl.col("bid_size") > 0) & (pl.col("ask_size") > 0))
    frame = (frame.with_columns((pl.col("known") // 50_000).alias("batch"))
             .group_by("batch").agg(pl.all().last()).sort("batch").collect(engine="streaming"))
    result = {n: frame[n].to_numpy() for n in
              ("event", "bid", "bid_size", "ask", "ask_size", "bid_depth", "ask_depth")}
    result["known"] = (frame["batch"].to_numpy() + 1) * 50_000
    result["count"] = len(frame)
    return result


def rebuild_micro(day, trades, book):
    """Recreate shared microstructure fields; no historical broker data invented."""
    import numpy as np
    from .terminal_pressure import NumericSeries
    begin = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    sec = np.arange(begin, begin + 86400, dtype=np.float64)
    now = (sec * 1e6).astype(np.int64)
    known = book["known"]
    bpos = np.searchsorted(known, now, side="right") - 1
    valid_pos = bpos >= 0
    idx = np.maximum(bpos, 0)
    bid, ask = book["bid"], book["ask"]
    bq, aq = book["bid_size"], book["ask_size"]
    gap = np.r_[True, np.diff(known) > 5_000_000]
    since = np.maximum.accumulate(np.where(gap, known, known[0]))
    ofi = np.zeros(len(known))
    ofi[1:] = (np.where(bid[1:] >= bid[:-1], bq[1:], 0) -
               np.where(bid[1:] <= bid[:-1], bq[:-1], 0) -
               np.where(ask[1:] <= ask[:-1], aq[1:], 0) +
               np.where(ask[1:] >= ask[:-1], aq[:-1], 0))
    ofi[gap] = 0.
    depth = np.r_[(bq[0] + aq[0]) / 2, (bq[:-1] + aq[:-1] + bq[1:] + aq[1:]) / 4]
    cumulative_ofi = np.r_[0., np.cumsum(ofi)]
    cumulative_depth = np.r_[0., np.cumsum(depth)]
    mid = (bid[idx] + ask[idx]) / 2
    fresh = valid_pos & (now - known[idx] <= 5_000_000) & (now - book["event"][idx] <= 5_000_000)
    fresh &= now >= book["event"][idx]
    tpos = np.searchsorted(trades["known"], now, side="right")
    tidx = np.maximum(tpos - 1, 0)
    tvalid = (tpos > 0) & (now - trades["known"][tidx] <= 5_000_000)
    out = dict(mid=mid, spread_bps=(ask[idx] - bid[idx]) / mid * 10000,
               bid_depth_10_usd=book["bid_depth"][idx], ask_depth_10_usd=book["ask_depth"][idx],
               book_imbalance_10=(book["bid_depth"][idx] - book["ask_depth"][idx]) /
                                 (book["bid_depth"][idx] + book["ask_depth"][idx]),
               microprice_offset_bps=((ask[idx] * bq[idx] + bid[idx] * aq[idx]) /
                                      (bq[idx] + aq[idx]) / mid - 1) * 10000,
               best_bid_size_btc=bq[idx], best_ask_size_btc=aq[idx],
               bbo_ofi_schema=np.ones(len(sec)))
    for n in (10, 30, 60):
        lower = np.minimum(np.searchsorted(trades["event"], now - n * 1_000_000, side="left"), tpos)
        buy = trades["buy_cum"][tpos] - trades["buy_cum"][lower]
        sell = trades["sell_cum"][tpos] - trades["sell_cum"][lower]
        coverage = fresh & tvalid & (now - trades["since"][tidx] >= n * 1_000_000)
        coverage &= now - since[idx] >= n * 1_000_000
        earlier = np.maximum(np.arange(len(sec)) - n, 0)
        out[f"coverage_{n}s"] = coverage.astype(float)
        out[f"trade_count_{n}s"] = tpos - lower
        out[f"flow_imbalance_{n}s"] = np.divide(buy - sell, buy + sell, out=np.zeros(len(sec)), where=buy + sell > 0)
        out[f"return_{n}s_bps"] = np.log(mid / mid[earlier]) * 10000
        lo = np.searchsorted(known, now - n * 1_000_000, side="right")
        hi = bpos + 1
        lo = np.minimum(lo, hi)
        count = hi - lo
        flow = cumulative_ofi[hi] - cumulative_ofi[lo]
        mean_depth = np.divide(cumulative_depth[hi] - cumulative_depth[lo], count,
                               out=np.zeros(len(sec)), where=count > 0)
        out[f"bbo_ofi_coverage_{n}s"] = (fresh & (now - since[idx] >= n * 1_000_000)).astype(float)
        out[f"bbo_ofi_{n}s_depth_units"] = np.divide(flow, mean_depth, out=np.zeros(len(sec)), where=mean_depth > 0)
        out[f"bbo_update_count_{n}s"] = count
    fields = list(out)
    values = np.column_stack([out[f] for f in fields]).astype(float)
    keep = fresh & np.isfinite(mid)
    return NumericSeries(sec[keep].copy(), book["event"][idx[keep]].astype(float) / 1e6,
                         values[keep].copy(), fields)


def _feature_names_digest(feature_names) -> str:
    return hashlib.sha256("\n".join(feature_names).encode("utf-8")).hexdigest()


def source_fingerprints(day, feature_names) -> dict:
    """Compute source file fingerprints so partial-to-complete updates invalidate stale caches."""
    trades_path = sample_path(day, "trades")
    trades_meta_path = trades_path.with_suffix(".gz.json")
    trades_meta = json.loads(trades_meta_path.read_text(encoding="utf-8")) if trades_meta_path.exists() else {}
    trades_info = {
        "bytes": trades_path.stat().st_size if trades_path.exists() else None,
        "sha256": trades_meta.get("sha256"),
    }

    book_complete = sample_path(day, "book_snapshot_25")
    book_part = book_complete.with_suffix(".gz.part")
    if book_complete.exists():
        bmeta_path = book_complete.with_suffix(".gz.json")
        bmeta = json.loads(bmeta_path.read_text(encoding="utf-8")) if bmeta_path.exists() else {}
        book_info = {
            "partial_day": False,
            "bytes": book_complete.stat().st_size,
            "sha256": bmeta.get("sha256"),
        }
    else:
        book_info = {
            "partial_day": True,
            "part_bytes": book_part.stat().st_size if book_part.exists() else None,
        }

    return {
        "feature_version": FEATURE_VERSION,
        "feature_names_sha256": _feature_names_digest(feature_names),
        "trades": trades_info,
        "book": book_info,
    }


def cache_stale_reason(day, cached: dict, feature_names) -> str | None:
    """Return None when cached feature table matches current raw inputs, else a reason string."""
    if cached.get("feature_names") != feature_names:
        return "feature_names_changed"

    trades_path = sample_path(day, "trades")
    book_complete = sample_path(day, "book_snapshot_25")
    book_part = book_complete.with_suffix(".gz.part")
    book_prefix = book_complete.parent / "book_snapshot_25.prefix.csv.gz"
    book_prefix_meta_path = book_prefix.with_suffix(".gz.json")

    if not trades_path.exists():
        return "missing_trades_source"
    if not book_complete.exists() and not (book_part.exists() and book_part.stat().st_size > 0):
        return "missing_book_source"

    if "source_fingerprints" in cached:
        if cached.get("feature_version") != FEATURE_VERSION:
            return "feature_version_changed"
        expected = source_fingerprints(day, feature_names)
        if cached["source_fingerprints"] != expected:
            return "source_fingerprint_changed"
        return None

    # Compatibility with v1 caches created before source_fingerprints were recorded:
    # invalidate whenever completeness changes, partial .part grew, or book_file mismatched.
    current_partial = not book_complete.exists()
    cached_partial = bool(cached.get("partial_day", False))
    if cached_partial != current_partial:
        return "book_completeness_changed"
    if current_partial:
        if not book_prefix.exists() or not book_prefix_meta_path.exists():
            return "missing_recovered_prefix_metadata"
        prefix_meta = json.loads(book_prefix_meta_path.read_text(encoding="utf-8"))
        if prefix_meta.get("source_compressed_bytes") != book_part.stat().st_size:
            return "partial_book_grew"
    elif "book_file" in cached and cached["book_file"] != str(book_complete):
        return "book_source_path_changed"
    return None


def complete_prefix(day):
    """Recover complete CSV rows from an already downloaded gzip prefix."""
    import gzip
    import zlib
    partial = sample_path(day, "book_snapshot_25").with_suffix(".gz.part")
    target = partial.parent / "book_snapshot_25.prefix.csv.gz"
    meta_path = target.with_suffix(".gz.json")
    part_bytes = partial.stat().st_size
    if target.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("source_compressed_bytes") == part_bytes:
            return target
    decoder, carry = zlib.decompressobj(16 + zlib.MAX_WBITS), b""
    temporary = target.with_suffix(".gz.tmp")
    with partial.open("rb") as source, gzip.open(temporary, "wb", compresslevel=1) as output:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            decoded = carry + decoder.decompress(chunk)
            end = decoded.rfind(b"\n")
            if end >= 0:
                output.write(decoded[:end + 1])
                carry = decoded[end + 1:]
            else:
                carry = decoded
    temporary.replace(target)
    save_json(meta_path, dict(source_partial=str(partial),
              source_compressed_bytes=part_bytes, partial_day=True,
              method="Recompressed complete decoded CSV lines only; no missing rows interpolated"))
    return target


def day_features(day, feature_names):
    import numpy as np
    from .terminal_pressure import NumericSeries, Series, TerminalState, context_features, make_bars
    started = time.time()
    trades = read_trades(sample_path(day, "trades"))
    book_path = sample_path(day, "book_snapshot_25")
    partial_day = not book_path.exists()
    if partial_day:
        book_path = complete_prefix(day)
    book = read_book(book_path)
    micro = rebuild_micro(day, trades, book)
    bars = make_bars(trades["buckets"])
    fifteen_times = [b["close_ts"] for b in bars[15]]
    states = {tf: TerminalState(tf) for tf in (5, 10, 15)}
    positions = {tf: 0 for tf in states}
    series = {s: Series([]) for s in ("brti", "bitstamp_quote", "bitfinex_quote", "kraken_quote")}
    series["coinbase_micro"] = micro
    good = micro.column("coverage_60s") == 1
    gaps = np.r_[False, (np.diff(micro.times) > 5) | (~good[:-1]) | (~good[1:])].cumsum()
    begin = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    rows, features = [], []
    for at in range(begin + 900, begin + 86400 - 65, 30):
        for tf in states:
            while positions[tf] < len(bars[tf]) and bars[tf][positions[tf]]["close_ts"] <= at:
                states[tf].push(bars[tf][positions[tf]], bars[15], fifteen_times)
                positions[tf] += 1
        current = micro.at(at)
        if not current or current["payload"].get("coverage_60s") != 1:
            continue
        vector = context_features(at, states, current, series, None, None)
        if vector is None:
            continue
        future = micro.first_after(at + 60)
        if future is None:
            continue
        lo = int(np.searchsorted(micro.times, at - 2))
        hi = int(np.searchsorted(micro.times, future["available_at"], side="right")) - 1
        if hi < lo or gaps[hi] != gaps[lo] or not good[hi]:
            continue
        threshold = max(2., .5 * vector["price_5_volatility_60"])
        change = float(np.log(future["payload"]["mid"] / current["payload"]["mid"]) * 10000)
        label = 2 if change > threshold else 0 if change < -threshold else 1
        start = int(np.searchsorted(micro.times, at, side="right"))
        end = int(np.searchsorted(micro.times, at + 60, side="right"))
        changes = np.log(micro.column("mid")[start:end] / current["payload"]["mid"]) * 10000
        hits = np.flatnonzero(np.abs(changes) >= threshold)
        hit = int(hits[0]) if len(hits) else None
        features.append([vector[n] for n in feature_names])
        rows.append(dict(decision_at=at, close_time=(at // 900 + 1) * 900,
                         spot_class=label, spot_return_bps=change, threshold_bps=threshold,
                         spot_label_at=future["available_at"], queue_available=True,
                         quiet_before=abs(current["payload"]["return_30s_bps"]) < threshold / 2,
                         crossing_side=(1 if changes[hit] > 0 else -1) if hit is not None else None,
                         crossing_seconds=float(micro.times[start + hit] - at) if hit is not None else None,
                         source="tardis_coinbase", date=day.isoformat()))
    return dict(X=np.asarray(features, dtype=float), rows=rows, feature_names=feature_names,
                feature_version=FEATURE_VERSION,
                source_fingerprints=source_fingerprints(day, feature_names),
                date=day.isoformat(), raw_trades=trades["count"], trade_resets=trades["resets"],
                book_50ms_states=book["count"], valid_micro_seconds=len(micro.times),
                queue_valid_seconds=int(good.sum()), elapsed_seconds=round(time.time() - started, 2),
                partial_day=partial_day, book_file=str(book_path), decisions=len(rows))


def _feature_summary(item: dict) -> dict:
    skip = ("X", "rows", "feature_names")
    summary = {k: v for k, v in item.items() if k not in skip}
    summary.setdefault("decisions", len(item["rows"]))
    summary.setdefault("partial_day", False)
    return summary


def build_features(*, force: bool = False):
    import joblib
    baseline = joblib.load(BASELINE / "dataset.joblib")
    names = baseline["feature_names"]
    directory = CACHE / "features"
    directory.mkdir(parents=True, exist_ok=True)
    report = []
    for day in sample_dates():
        output = directory / (day.isoformat() + ".joblib")
        if not sample_path(day, "trades").exists():
            continue
        book = sample_path(day, "book_snapshot_25")
        if not book.exists() and not (book.with_suffix(".gz.part").exists() and book.with_suffix(".gz.part").stat().st_size):
            continue
        if output.exists() and not force:
            cached = joblib.load(output)
            stale_reason = cache_stale_reason(day, cached, names)
            if stale_reason is None:
                report.append(_feature_summary(cached))
                print(f"Features cached {day}: {len(cached['rows']):,} decisions", flush=True)
                continue
            print(f"Rebuilding stale feature cache for {day} ({stale_reason})", flush=True)
        data = day_features(day, names)
        if len(data["rows"]) < 100:
            raise ValueError(f"Insufficient clean historical data on {day}: {len(data['rows'])} decisions")
        temp_out = output.with_suffix(".joblib.tmp")
        joblib.dump(data, temp_out, compress=3)
        temp_out.replace(output)
        report.append(_feature_summary(data))
        save_json(CACHE / "feature_manifest.json", report)
        print(f"Features {day}: {len(data['rows']):,} decisions, {data['queue_valid_seconds']/3600:.1f} "
              f"queue hours, {data['elapsed_seconds']:.1f}s", flush=True)
    save_json(CACHE / "feature_manifest.json", report)


def shared_indices(names):
    """Exclude broker/index fields absent from archive and unmatched event counts."""
    return [i for i, name in enumerate(names)
            if name.startswith(("price_", "terminal_", "context_time_", "context_session_")) or (
                name.startswith("pressure_") and not any(s in name for s in
                    ("_quote_basis", "venue_count", "venue_dispersion", "queue_updates")))]


def train_models(run_dir: Path | str | None = None):
    import joblib
    import numpy as np
    from scipy.optimize import minimize_scalar
    from scipy.special import softmax
    from sklearn.metrics import log_loss
    from threadpoolctl import threadpool_limits
    from .terminal_pressure import (class_metrics, class_probabilities, classifier, early_alarms,
                                fit_estimator, group_weights, hashes, regression_metrics,
                                regressor, trade_simulation)
    from .terminal_pressure_audit import paired_day_interval
    target_run = resolve_run_dir(run_dir)
    if (target_run / "report.json").exists():
        raise RuntimeError(f"Frozen run already scored at {target_run}; pass a new --run directory rather than refitting")
    target_run.mkdir(parents=True, exist_ok=True)
    local = joblib.load(BASELINE / "dataset.joblib")
    names, local_x, local_rows = local["feature_names"], local["X"], local["rows"]
    selected = shared_indices(names)
    before = hashes(ROOT)
    archived = {p.stem: joblib.load(p) for p in sorted((CACHE / "features").glob("20*.joblib"))}
    train_days = [d for d in sorted(archived) if d < "2026-10-01"]
    if not train_days:
        raise RuntimeError("No usable external samples are cached")
    ext_val = archived.get("2026-10-01")
    ext_test = archived.get("2026-11-01")
    used_days = train_days + ([d for d in ("2026-10-01", "2026-11-01") if d in archived])
    for d in used_days:
        reason = cache_stale_reason(date.fromisoformat(d), archived[d], names)
        if reason is not None:
            raise RuntimeError(f"Stale feature cache for {d} ({reason}); run features stage before training")
    snap = inventory_snapshot()
    downloads = dict(requested_files=snap["requested_files"], completed_files=snap["completed_files"],
                     files=[dict(date=d.isoformat(), kind=k, bytes=sample_path(d, k).stat().st_size)
                            for d in sample_dates() for k in DATA_TYPES
                            if sample_path(d, k).exists() and sample_path(d, k).with_suffix(".gz.json").exists()],
                     total_bytes=snap["completed_bytes"],
                     partial_files=[dict(date=p["date"], kind=p["kind"], bytes=p["part_bytes"])
                                    for p in snap["partial_files"]],
                     complete=snap["completed_files"] == snap["requested_files"],
                     quota=snap["quota"])
    protocol = dict(created_at=time.time(), research_only=True, automatic_promotion=False,
        output_dir=str(target_run),
        requested_sample_dates=[d.isoformat() for d in sample_dates()], source="Tardis free Coinbase BTC-USD monthly sample days",
        external_train=train_days,
        external_validation="2026-10-01" if ext_val else "Unavailable due transfer quota; reuse original local validation",
        external_test="2026-11-01" if ext_test else "Unavailable due transfer quota",
        excluded_overlap="Any 2026-12-01 archive sample is excluded from all fitting because it overlaps local validation",
        local_baseline=str(BASELINE), local_partitions="Reuse original local train/validation/test and 3-hour embargo",
        classifiers="Three fixed shallow-boosting fits: local shared-feature control, external only, external plus local training",
        hyperparameters="Reuse max_iter=100, max_depth=3, min_samples_leaf=100, l2_regularization=10; no parameter search",
        calibration="Temperature [1,5] only on each declared validation period",
        targets="Unchanged next-60-second DOWN/FLAT/UP movement threshold; unchanged 120-second contract bid targets",
        contract_training="Original local quote labels only; add three uncalibrated probabilities from external-only model trained before local collection. "
                          "Using raw probabilities prevents local validation labels from affecting earlier contract-training inputs.",
        pressure_features=[names[i] for i in selected], cpu_threads=2, protected_hashes=before,
        unavailable_inputs="No historical broker quotes, BRTI, or other exchanges fabricated from Coinbase samples",
        measurement_limits="Top-25 snapshots aggregated to closed 50ms bins then 1-second snapshots; "
                           "native update-count features excluded because notification coverage differs from local full L2 batching",
        limitations=["Sparse monthly sample dates, not two continuous years.",
                     "Prior local test dates have already been inspected; local results remain development evidence.",
                     "Vendor receipt latency differs from the local collector.",
                     "Public contract quotes do not verify depth or real fills."])
    save_json(target_run / "protocol.json", protocol)
    external_x = np.concatenate([archived[d]["X"][:, selected] for d in train_days])
    external_rows = [r for d in train_days for r in archived[d]["rows"]]
    assert max(r["spot_label_at"] for r in external_rows) < datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp()
    if ext_val:
        assert max(r["spot_label_at"] for r in ext_val["rows"]) < datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
    ids = {phase: np.array([i for i, r in enumerate(local_rows) if r["phase"] == phase and r["spot_class"] is not None])
           for phase in ("train", "validation", "historical_test")}
    rows = {phase: [local_rows[i] for i in indices] for phase, indices in ids.items()}
    data_sets = {
        "local_shared": (local_x[ids["train"]][:, selected], rows["train"],
                         local_x[ids["validation"]][:, selected], rows["validation"]),
        "external_only": (external_x, external_rows,
                          ext_val["X"][:, selected] if ext_val else local_x[ids["validation"]][:, selected],
                          ext_val["rows"] if ext_val else rows["validation"]),
        "pooled": (np.concatenate([external_x, local_x[ids["train"]][:, selected]]), external_rows + rows["train"],
                   local_x[ids["validation"]][:, selected], rows["validation"]),
    }
    fitted, candidate_reports = {}, {}
    with threadpool_limits(limits=2):
        for name, (train_x, train_rows, val_x, val_rows) in data_sets.items():
            y = np.array([r["spot_class"] for r in train_rows])
            val_y = np.array([r["spot_class"] for r in val_rows])
            model = fit_estimator(classifier("shallow_boosting"), train_x, y, group_weights(train_rows))
            raw = class_probabilities(model, val_x)
            objective = lambda t: log_loss(val_y, softmax(np.log(np.maximum(raw, 1e-12)) / t, axis=1),
                                           labels=[0, 1, 2], sample_weight=group_weights(val_rows))
            temperature = float(minimize_scalar(objective, bounds=(1, 5), method="bounded").x)
            fitted[name] = dict(model=model, temperature=temperature, indices=selected)
            candidate_reports[name] = dict(training_rows=len(train_rows), training_market_windows=len({r["close_time"] for r in train_rows}),
                temperature=temperature, validation=class_metrics(val_rows, class_probabilities(model, val_x, temperature)))
            print(f"Fitted {name}: {len(train_rows):,} examples, fixed model; validation only for calibration", flush=True)
        external = fitted["external_only"]
        external_prob = class_probabilities(external["model"], local_x[:, selected], 1.)
        augmented_x = np.column_stack([local_x, external_prob])
        contract_ids = {phase: np.array([i for i, r in enumerate(local_rows) if r["phase"] == phase and r["contract_delta"] is not None])
                        for phase in ("train", "validation", "historical_test")}
        reg_train_rows = [local_rows[i] for i in contract_ids["train"]]
        truth = np.array([r["contract_delta"] for r in reg_train_rows])
        contract_models = [fit_estimator(regressor("shallow_boosting"), augmented_x[contract_ids["train"]],
                                        truth[:, side], group_weights(reg_train_rows)) for side in (0, 1)]
        bundle = dict(schema="btc15-tardis-pressure-v1", feature_names=names,
                      pressure_feature_indices=selected, pressure_models=fitted,
                      contract_models=contract_models, contract_extra_features=["external_p_down", "external_p_flat", "external_p_up"],
                      contract_external_temperature=1.,
                      protocol=protocol)
        # Save all estimators before exposing any new test scores.
        joblib.dump(bundle, target_run / "models.joblib", compress=3)
        report = dict(protocol=protocol, candidates=candidate_reports, local_test={}, external_test={},
                      external_training_days=train_days, external_training_rows=len(external_rows),
                      external_queue_hours=sum(archived[d]["queue_valid_seconds"] for d in train_days) / 3600,
                      external_source_coverage=[dict(date=d,
                          partial_day=archived[d].get("partial_day", False),
                          decisions=len(archived[d]["rows"]),
                          queue_hours=archived[d]["queue_valid_seconds"] / 3600,
                          first_decision=archived[d]["rows"][0]["decision_at"],
                          last_decision=archived[d]["rows"][-1]["decision_at"]) for d in train_days],
                      shared_features=len(selected), contract={}, comparisons={})
        predictions = {}
        for name, spec in fitted.items():
            p = class_probabilities(spec["model"], local_x[ids["historical_test"]][:, selected], spec["temperature"])
            predictions[name] = p
            m = class_metrics(rows["historical_test"], p)
            alarm = early_alarms(rows["historical_test"], p)
            m["early_alarms"] = {k: v for k, v in alarm.items() if k != "rows"}
            report["local_test"][name] = m
            if name in ("pooled", "external_only"):
                report["comparisons"][name + "_vs_local_shared"] = paired_day_interval(
                    rows["historical_test"], predictions["local_shared"], p)
        if ext_test:
            ep = class_probabilities(external["model"], ext_test["X"][:, selected], external["temperature"])
            report["external_test"]["november_2026"] = class_metrics(ext_test["rows"], ep)
            report["external_test"]["november_2026"]["early_alarms"] = {
                k: v for k, v in early_alarms(ext_test["rows"], ep).items() if k != "rows"}
            ytrain = np.array([r["spot_class"] for r in external_rows])
            majority = int(np.argmax(np.bincount(ytrain, minlength=3)))
            report["external_test"]["training_majority_class"] = majority
            report["external_test"]["majority_accuracy"] = float(np.average(
                np.array([r["spot_class"] for r in ext_test["rows"]]) == majority, weights=group_weights(ext_test["rows"])))
        else:
            report["external_test"]["status"] = "Not performed: intended held-out files blocked by provider transfer quota"
        for phase in ("validation", "historical_test"):
            known_ids = contract_ids[phase]
            known_rows = [local_rows[i] for i in known_ids]
            delta = np.column_stack([m.predict(augmented_x[known_ids]) for m in contract_models])
            m = regression_metrics(known_rows, delta)
            eligible_ids = np.array([i for i, r in enumerate(local_rows) if r["phase"] == phase and r["contract_eligible"]])
            eligible = [local_rows[i] for i in eligible_ids]
            all_delta = np.column_stack([model.predict(augmented_x[eligible_ids]) for model in contract_models])
            for delay in (5, 15):
                sim = trade_simulation(eligible, all_delta, delay)
                trades = sim.pop("trades")
                economical = [t for t in trades if t["state"] == "closed"]
                uneconomical = [t for t in trades if t["state"] == "uneconomical_exit_zero_recovery"]
                sim.update(economical_sales=len(economical),
                           economical_net=round(sum(t["net"] for t in economical), 4),
                           economical_wins=sum(t["net"] > 0 for t in economical),
                           uneconomical_exits=len(uneconomical),
                           zero_recovery_assumed_loss=round(sum(t["lower_net"] for t in uneconomical), 4))
                m[f"simulation_delay_{delay}"] = sim
                save_json(target_run / f"{phase}_trades_delay{delay}.json", trades)
            report["contract"][phase] = m
        old_report = json.loads((BASELINE / "report.json").read_text())
        report["original_local_bot"] = dict(spot=old_report["spot"]["terminal_pressure"]["historical_test"],
                                            contract=old_report["contract"]["terminal_pressure"]["historical_test"])
        # Reproduction check after saving/reloading the exact estimators.
        loaded = joblib.load(target_run / "models.joblib")
        check = class_probabilities(loaded["pressure_models"]["pooled"]["model"],
                                   local_x[ids["historical_test"]][:10, selected],
                                   loaded["pressure_models"]["pooled"]["temperature"])
        np.testing.assert_allclose(check, predictions["pooled"][:10], rtol=0, atol=1e-12)
    report["protected_files_unchanged"] = hashes(ROOT) == before
    if not report["protected_files_unchanged"]:
        raise RuntimeError("Protected live files changed during research")
    report["model_reload_verified"] = True
    report["downloads"] = downloads
    save_json(target_run / "report.json", report)
    export = [dict(decision_at=r["decision_at"], actual=r["spot_class"],
                   probabilities={name: [float(v) for v in p[i]] for name, p in predictions.items()})
              for i, r in enumerate(rows["historical_test"])]
    save_json(target_run / "local_test_predictions.json", export)
    download_note = (
        "All requested archive files verified on disk; partial/complete status recorded cleanly."
        if downloads["complete"]
        else "Provider error 277: account data-transfer quota reached; downloads stopped without rotating accounts."
    )
    val_note = (
        "Calibration for external_only uses held-out 2026-10-01 external validation."
        if ext_val
        else "Calibration uses the original local validation period when the planned October sample is unavailable."
    )
    summary = [
        "TARDIS COINBASE PRESSURE RETRAINING RESULTS", "",
        f"Requested 24 monthly sample days, Jan 2025 through Dec 2026; completed {downloads['completed_files']} of 48 files "
        f"({downloads['total_bytes']/1e9:.2f} GB compressed).",
        download_note,
        "Downloaded data and partial files are preserved for later resumption.",
        f"Training archive: {len(train_days)} usable sample dates; {len(external_rows):,} examples; "
        f"{report['external_queue_hours']:.1f} usable queue hours.",
        val_note,
        "No December archive sample is used for fitting; it would overlap local validation.",
        "Three fixed small classifier fits and two contract regressors. No parameter or threshold search.",
        "", "LOCAL HISTORICAL TEST (same previously examined dates as original bot):",
    ]
    for name, m in report["local_test"].items():
        summary.append(f"{name}: DOWN/FLAT/UP accuracy {100*m['accuracy']:.2f}%; "
                       f"nonflat direction {100*m['direction_accuracy_on_nonflat']:.2f}%; "
                       f"log loss {m['log_loss']:.5f}; early alarms {m['early_alarms']['alarms']}.")
    if ext_test:
        m = report["external_test"]["november_2026"]
        summary += ["", f"NOVEMBER EXTERNAL TEST: accuracy {100*m['accuracy']:.2f}%, "
                    f"majority baseline {100*report['external_test']['majority_accuracy']:.2f}%, log loss {m['log_loss']:.5f}."]
    else:
        summary += ["", "Independent November archive test was blocked by missing downloads."]
    summary += ["", "CONTRACT BOT WITH FROZEN EXTERNAL PRESSURE PROBABILITIES:"]
    for delay in (5, 15):
        s = report["contract"]["historical_test"][f"simulation_delay_{delay}"]
        summary += [f"{delay}s entry delay: {s['entries']} entries; {s['economical_sales']} economical simulated sales "
                    f"net {s['economical_net']:.2f} USD; {s['uneconomical_exits']} uneconomical exits "
                    f"assigned {s['zero_recovery_assumed_loss']:.2f} USD; {s['missing_exits']} missing exits.",
                    f"All-entry zero-recovery bound {s['net_zero_recovery_bound']:.2f} USD; "
                    f"missing-exit upper bound {s['net_upper_missing_pay_one']:.2f} USD "
                    "(retains zero recovery for uneconomical exits)."]
    summary += ["", "Raw downloads and per-day compressed feature tables are cached.",
                "No historical broker quotes or settlements were fabricated from Coinbase data.",
                "Vendor snapshot cadence differs; unmatched native update-count fields were excluded.",
                "Monthly sample selection and old market regimes limit generalization.",
                "Local test results remain historical development evidence; quotes do not establish actual fills.",
                "Model reload verified; protected live models/configuration unchanged."]
    (target_run / "results.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print("\n".join(summary), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("status", "download", "features", "train"))
    parser.add_argument("--run", default=None, help="Output directory name or path for train stage (never overwrites existing scored runs)")
    parser.add_argument("--force", action="store_true", help="Force rebuild of cached feature tables")
    parser.add_argument("--verify-sha256", action="store_true", help="Re-hash completed .csv.gz files during status check")
    args = parser.parse_args()
    if args.stage == "status":
        print(json.dumps(inventory_snapshot(verify_sha256=args.verify_sha256), indent=2), flush=True)
    elif args.stage == "download":
        download_all()
    elif args.stage == "features":
        build_features(force=args.force)
    else:
        train_models(run_dir=args.run)


if __name__ == "__main__":
    main()
