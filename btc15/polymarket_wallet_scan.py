"""Public, GET-only Polymarket.com BTC15 wallet profitability screen.

No credentials, trades, brokerage connections, model changes or extra packages.
Run: python -B -m btc15.polymarket_wallet_scan --output data/reports/poly-wallets
The default is all API-returned history in the canonical btc-updown-15m-* series.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from html import escape
import json
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://data-api.polymarket.com/v2"
ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
BTC15 = re.compile(r"^btc-updown-15m-(\d{10})$")
OTHER_INTERVAL = re.compile(r"^btc-updown-(?:5m|1h|4h|1d)-\d{10}$")
ZERO = Decimal("0")
DOCS = ["https://docs.polymarket.com/market-data/public-analytics",
        "https://docs.polymarket.com/trading/wallet-activity"]


def decimal(value):
    if value is None or isinstance(value, bool):
        raise ValueError("Missing numeric accounting field")
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid numeric accounting field") from exc
    if not n.is_finite():
        raise ValueError("Non-finite accounting field")
    return n


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, default=str, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def classify(row):
    # A title containing Bitcoin is insufficient: exclude 5m/hourly/daily markets.
    slug = row.get("slug") or row.get("event_slug") or ""
    m = BTC15.fullmatch(slug)
    if m:
        at = int(m.group(1))
        if at % 900:
            return "unclassified"
        title = row.get("title") or ""
        if title and "bitcoin" not in title.lower() and "btc" not in title.lower():
            return "unclassified"
        return "btc15"
    if OTHER_INTERVAL.fullmatch(slug):
        return "other"
    return "unclassified"


def position_key(row):
    token = row.get("token_id") or row.get("asset_id")
    condition = row.get("condition_id")
    if not token or not condition:
        raise ValueError("Position lacks token/condition identity")
    return str(condition), str(token)


def deduplicate(rows):
    positions = {}
    numeric = ("realized_pnl", "unrealized_pnl", "total_pnl", "current_size")
    for row in rows:
        key = position_key(row)
        if key not in positions:
            positions[key] = row
            continue
        old = positions[key]
        def equal_number(field):
            x,y=old.get(field),row.get(field)
            return x is None and y is None or x is not None and y is not None and decimal(x)==decimal(y)
        if all(equal_number(k) for k in numeric) and old.get("status")==row.get("status"):
            continue
        # CLOSED includes an economic settlement view of still-redeemable tokens.
        # It can move the same profit from unrealized to realized without a new
        # trade. The open/redeemable view preserves the disclosed cash/mark split.
        statuses={str(old.get("status","")).upper(),str(row.get("status","")).upper()}
        same_economic_view=(len(statuses)==2 and "CLOSED" in statuses
            and equal_number("total_pnl") and equal_number("current_size")
            and old.get("last_event_at")==row.get("last_event_at"))
        if same_economic_view:
            for item in (old,row):
                if abs(decimal(item["realized_pnl"])+decimal(item["unrealized_pnl"])-decimal(item["total_pnl"]))>Decimal("0.00001"):
                    raise ValueError("Inconsistent economic lifecycle view")
            if str(row.get("status","")).upper()!="CLOSED":
                positions[key]=row
            continue
        raise ValueError("Position changed across pages/statuses; rerun this wallet")
    return list(positions.values())


def summarize(wallet, name, rows, complete, issues):
    valid = []
    unknown = sum(classify(r) == "unclassified" for r in rows)
    for row in deduplicate([r for r in rows if classify(r) == "btc15"]):
        owner = row.get("proxy_wallet") or row.get("wallet") or row.get("user_id")
        if owner and str(owner).lower() != wallet:
            raise ValueError("Position belongs to another wallet")
        kind = classify(row)
        if kind == "btc15":
            realized = decimal(row.get("realized_pnl"))
            size = decimal(row.get("current_size", 0))
            status = str(row.get("status", "")).upper()
            unrealized_value = row.get("unrealized_pnl")
            if unrealized_value is None and status == "CLOSED" and abs(size) < Decimal("0.000001"):
                unrealized_value = 0
            unrealized = decimal(unrealized_value)
            total = realized + unrealized
            if row.get("total_pnl") is not None:
                if abs(decimal(row["total_pnl"])-total) > Decimal("0.00001") * max(Decimal("1"), abs(total)):
                    raise ValueError("Reported total does not reconcile to realized + unrealized")
            valid.append(dict(row, realized_pnl=realized, unrealized_pnl=unrealized, computed_total_pnl=total))
        elif kind == "unclassified":
            unknown += 1
    markets = defaultdict(lambda: dict(realized=ZERO, unrealized=ZERO, total=ZERO, outcomes=set()))
    for row in valid:
        g = markets[str(row["condition_id"])]
        g["realized"] += row["realized_pnl"]
        g["unrealized"] += row["unrealized_pnl"]
        g["total"] += row["computed_total_pnl"]
        g["outcomes"].add(str(row.get("token_id") or row.get("asset_id")))
    starts = [int(BTC15.fullmatch(row.get("slug") or row["event_slug"]).group(1)) for row in valid]
    result = dict(wallet=wallet, name=name or wallet, profile_url="https://polymarket.com/profile/"+wallet,
                  canonical_series_complete=complete, issues=list(issues),
                  bitcoin_updown_unclassified_positions=unknown, positions=len(valid), markets=len(markets),
                  api_reported_realized_pnl=sum((r["realized_pnl"] for r in valid), ZERO),
                  api_reported_unrealized_pnl=sum((r["unrealized_pnl"] for r in valid), ZERO),
                  api_reported_total_pnl=sum((r["computed_total_pnl"] for r in valid), ZERO),
                  profitable_markets=sum(m["total"] > 0 for m in markets.values()),
                  losing_markets=sum(m["total"] < 0 for m in markets.values()),
                  two_sided_markets=sum(len(m["outcomes"]) > 1 for m in markets.values()),
                  first_market_start=min(starts) if starts else None, last_market_start=max(starts) if starts else None)
    # Fees/rewards are not guessed or subtracted from an ambiguously defined field.
    result["accounting"] = "API-reported position P&L; not independently audited net-of-all-fees/rewards or cash withdrawals"
    return result, valid


class API:
    def __init__(self, output, requests_per_second=5, offline=False):
        self.output = output
        self.offline = offline
        self.interval = 1/requests_per_second
        self.lock = threading.Lock()
        self.next_request = 0.
        self.requests = 0
        self.cache_hits = 0
        self.observed_times = []

    def get(self, route, params):
        if route not in ("/leaderboard", "/trades", "/positions"):
            raise ValueError("This scanner only permits public data GET routes")
        query = urllib.parse.urlencode(sorted(params.items()))
        url = BASE+route+"?"+query
        key = hashlib.sha256(url.encode()).hexdigest()
        cache = self.output/"receipts"/(key+".json")
        if cache.exists():
            receipt = json.loads(cache.read_text(encoding="utf-8"), parse_float=Decimal)
            with self.lock:
                self.cache_hits += 1
                self.observed_times.append(float(receipt["fetched_at"]))
            return receipt["response"]
        if self.offline:
            raise FileNotFoundError("Cached page missing: history incomplete")
        for attempt in range(4):
            with self.lock:
                now = time.monotonic()
                due = max(now, self.next_request)
                self.next_request = due+self.interval
            if due > now:
                time.sleep(due-now)
            try:
                request = urllib.request.Request(url, headers={"User-Agent":"BTC15WalletResearch/1.0","Accept":"application/json"})
                with urllib.request.urlopen(request, timeout=30) as reply:
                    if urllib.parse.urlsplit(reply.url).hostname != "data-api.polymarket.com":
                        raise ValueError("Unexpected data API redirect")
                    value = json.loads(reply.read(), parse_float=Decimal)
                if not isinstance(value, dict) or not isinstance(value.get("data"), list):
                    raise ValueError("Unexpected public API envelope")
                with self.lock:
                    self.requests += 1
                    fetched_at = time.time()
                    self.observed_times.append(fetched_at)
                    dump(cache, dict(url=url, fetched_at=fetched_at, response=value))
                return value
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                    raise RuntimeError(f"HTTP {exc.code} on {route}") from exc
                time.sleep(min(2**attempt, 8))
            except (TimeoutError, urllib.error.URLError):
                if attempt == 3:
                    raise
                time.sleep(min(2**attempt, 8))
        raise RuntimeError("Public API retries exhausted")

    def pages(self, route, params, maximum):
        cursor, seen = None, set()
        for _ in range(maximum):
            request = dict(params)
            if cursor:
                request["cursor"] = cursor
            page = self.get(route, request)
            yield page["data"]
            pagination = page.get("pagination")
            if not isinstance(pagination, dict) or not isinstance(pagination.get("has_more"), bool):
                raise ValueError("API did not state pagination completeness")
            if not pagination["has_more"]:
                return
            nxt = pagination.get("next_cursor")
            if not nxt or nxt in seen:
                raise ValueError("Missing/repeated cursor: history incomplete")
            if not page["data"]:
                raise ValueError("Empty page with more history: history incomplete")
            seen.add(nxt)
            cursor = nxt
        raise ValueError("Page budget reached: history incomplete")


def candidate_wallet(row):
    value = row.get("user_id") or row.get("proxy_wallet") or row.get("wallet")
    if not isinstance(value, str) or not ADDRESS.fullmatch(value):
        return None
    return value.lower()


def discover(api, board_limit, recent_pages):
    found = {}
    issues = []
    for window in ("month", "week", "all"):
        try:
            total = 0
            for page in api.pages("/leaderboard", dict(time_period=window, category="crypto", limit=min(board_limit, 100)), 20):
                for row in page:
                    wallet = candidate_wallet(row)
                    if wallet:
                        item = found.setdefault(wallet, dict(wallet=wallet, name=row.get("user_name") or row.get("name") or wallet,
                                                             sources=[], recent_btc15_trades=0))
                        item["sources"].append("crypto_"+window)
                    total += 1
                    if total >= board_limit:
                        break
                if total >= board_limit:
                    break
        except Exception as exc:
            issues.append(f"Discovery crypto/{window}: {type(exc).__name__}: {exc}")
    if recent_pages:
        try:
            for page in api.pages("/trades", dict(limit=500), recent_pages):
                for row in page:
                    if classify(row) != "btc15":
                        continue
                    wallet = candidate_wallet(row)
                    if wallet:
                        item = found.setdefault(wallet, dict(wallet=wallet, name=row.get("name") or row.get("pseudonym") or wallet,
                                                             sources=["recent_btc15_trades"], recent_btc15_trades=0))
                        item["recent_btc15_trades"] += 1
        except ValueError as exc:
            # Recent-trade discovery is intentionally bounded, not a complete archive.
            if "Page budget" not in str(exc):
                issues.append("Recent-trade discovery: "+str(exc))
        except Exception as exc:
            issues.append(f"Recent-trade discovery: {type(exc).__name__}: {exc}")
    return sorted(found.values(), key=lambda r: (r["recent_btc15_trades"] > 0, len(set(r["sources"])), r["recent_btc15_trades"]), reverse=True), issues


def scan_wallet(api, candidate, max_pages, page_size):
    wallet = candidate["wallet"]
    rows, issues, statuses = [], [], {}
    for status in ("CLOSED", "OPEN"):
        try:
            count = 0
            for page in api.pages("/positions", dict(user=wallet, status=status, title="Bitcoin Up or Down",
                                                    sort_by="TIMESTAMP", sort_direction="DESC", limit=page_size), max_pages):
                rows.extend(page)
                count += len(page)
            statuses[status] = dict(complete=True, rows=count)
        except Exception as exc:
            statuses[status] = dict(complete=False)
            issues.append(f"{status}: {type(exc).__name__}: {exc}")
    complete = all(statuses[s]["complete"] for s in ("CLOSED","OPEN"))
    try:
        result, valid = summarize(wallet, candidate["name"], rows, complete, issues)
    except Exception as exc:
        result = dict(wallet=wallet, name=candidate["name"], canonical_series_complete=False,
                      issues=[*issues, f"Accounting validation: {type(exc).__name__}: {exc}"], markets=0,
                      api_reported_realized_pnl=ZERO, api_reported_unrealized_pnl=ZERO, api_reported_total_pnl=ZERO)
        valid = []
    result["statuses"] = statuses
    result["discovery"] = candidate
    # Retain every matched profit and loss row, not only the profitable ones.
    dump(api.output/"wallets"/(wallet+".json"), dict(summary=result, btc15_positions=valid))
    return result


def render(output, report):
    def money(n):
        return f"{decimal(n):+,.2f}"
    parts = ['<!doctype html><html lang="en"><meta charset="utf-8"><title>BTC15 public wallet screen</title>',
             '<style>body{font:16px/1.5 system-ui;max-width:1250px;margin:35px auto;padding:0 20px}table{border-collapse:collapse;width:100%}th,td{padding:9px;border-bottom:1px solid #ddd;text-align:right}th:first-child,td:first-child{text-align:left}small{color:#586474}</style>',
             '<h1>Polymarket.com BTC 15-minute wallet profitability screen</h1>',
             '<p>API-reported lifetime position P&amp;L in the canonical btc-updown-15m-* series. USDC amounts; not verified cash withdrawals or independently audited net returns. Unrealized P&amp;L is marked exposure.</p>',
             '<p>Resolved tokens can appear in both CLOSED and REDEEMABLE views. Identical economic positions are counted once, retaining the open/redeemable realized-versus-marked split.</p>',
             '<p>Candidate sample, not an exhaustive global leaderboard. Crypto rankings are used only for discovery. Both profitable and losing positions are included. Only complete cursor scans are eligible below.</p>',
             '<p>Observation completed: '+escape(report["completed_utc"])+'</p>',
             '<table><tr><th>Wallet / public name</th><th>Reported realized</th><th>Unrealized</th><th>Total</th><th>Markets</th><th>Two-sided</th></tr>']
    parts.append("<p>API receipts span "+escape(report["earliest_receipt_utc"])+" through "+escape(report["latest_receipt_utc"])+". An existing output folder reuses cached receipts; choose a new folder for a fresh snapshot.</p>")
    for r in report["profitable"]:
        parts.append('<tr><td><a href="'+escape(r["profile_url"],quote=True)+'">'+escape(r["name"])+'</a><br><small>'+escape(r["wallet"])+'</small></td>'
                     +f'<td>{money(r["api_reported_realized_pnl"])}</td><td>{money(r["api_reported_unrealized_pnl"])}</td><td>{money(r["api_reported_total_pnl"])}</td><td>{r["markets"]}</td><td>{r["two_sided_markets"]}</td></tr>')
    parts.append('</table><p>Some Bitcoin Up/Down positions can use other naming schemes; unclassified positions are disclosed per wallet. Completeness is for the canonical series returned by this API, not an independent chain audit.</p>')
    parts.append('<details><summary>Scope, errors and all wallet results</summary><pre style="white-space:pre-wrap">'+escape(json.dumps(report,indent=2,default=str))+'</pre></details></html>')
    (output/"report.html").write_text("".join(parts),encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New folder for fresh data; existing folder resumes cached receipts")
    parser.add_argument("--candidates", type=int, default=150)
    parser.add_argument("--leaderboard-limit", type=int, default=100)
    parser.add_argument("--recent-pages", type=int, default=3)
    parser.add_argument("--max-pages", type=int, default=200)
    parser.add_argument("--page-size", type=int, default=500)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--min-markets", type=int, default=1)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--offline-rebuild", action="store_true", help="Rebuild from receipts without any network requests")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--wallet", action="append", default=[])
    args = parser.parse_args()
    if min(args.candidates,args.leaderboard_limit,args.max_pages,args.page_size,args.workers,args.min_markets) < 1:
        parser.error("Scan limits must be positive")
    if args.workers > 8 or args.page_size > 500:
        parser.error("Use at most eight workers and page size at most 500")
    args.output.mkdir(parents=True,exist_ok=True)
    started = time.time()
    api = API(args.output, offline=args.offline_rebuild)
    if args.probe:
        board = api.get("/leaderboard",dict(time_period="month",category="crypto",limit=3))
        trades = api.get("/trades",dict(limit=500))
        matches = [r for r in trades["data"] if classify(r) == "btc15"]
        wallet = candidate_wallet(matches[0]) if matches else candidate_wallet(board["data"][0])
        positions = api.get("/positions",dict(user=wallet,status="CLOSED",title="Bitcoin Up or Down",
                                               sort_by="TIMESTAMP",sort_direction="DESC",limit=500))
        opened = api.get("/positions",dict(user=wallet,status="OPEN",title="Bitcoin Up or Down",
                                            sort_by="TIMESTAMP",sort_direction="DESC",limit=500))
        print(json.dumps(dict(probe_wallet=wallet, recent_btc15_matches=len(matches),
                              closed_page_size=len(positions["data"]), closed_sample=positions["data"][:2],
                              open_page_size=len(opened["data"]), open_sample=opened["data"][:1]),indent=2,default=str))
        return
    if args.wallet:
        candidates = []
        for wallet in args.wallet:
            if not ADDRESS.fullmatch(wallet):
                parser.error("A supplied wallet is not an EVM address")
            candidates.append(dict(wallet=wallet.lower(), name=wallet.lower(), sources=["explicit"],recent_btc15_trades=0))
        discovery_issues = []
    else:
        candidates, discovery_issues = discover(api,args.leaderboard_limit,args.recent_pages)
    selected = candidates[:args.candidates]
    dump(args.output/"discovery.json",dict(created_at=started,candidates=candidates,issues=discovery_issues))
    if not selected:
        raise SystemExit("No candidate wallets found; see discovery.json")
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(scan_wallet,api,c,args.max_pages,args.page_size):c for c in selected}
        for future in as_completed(pending):
            r = future.result()
            results.append(r)
            if not args.quiet:
                print(json.dumps(dict(done=len(results),wallet=r["wallet"],name=r["name"],markets=r["markets"],
                                      complete=r["canonical_series_complete"],total_pnl=r["api_reported_total_pnl"]),default=str),flush=True)
    results.sort(key=lambda r:r["api_reported_total_pnl"],reverse=True)
    profitable = [r for r in results if r["canonical_series_complete"] and r["markets"] >= args.min_markets
                  and r["api_reported_realized_pnl"] > 0 and r["api_reported_total_pnl"] > 0]
    report = dict(started_at=started,completed_at=time.time(),
                  completed_utc=datetime.now(timezone.utc).isoformat(), venue="Polymarket.com (not Polymarket US or Robinhood)",
                  scope="All API-returned canonical btc-updown-15m-* history; candidate sample, not globally exhaustive",
                  accounting="API-reported realized and marked unrealized position P&L; fee/reward treatment not independently audited",
                  currency="USDC",offline_rebuild=args.offline_rebuild,minimum_markets=args.min_markets,candidates_discovered=len(candidates),wallets_scanned=len(results),
                  complete_wallets=sum(r["canonical_series_complete"] for r in results),
                  incomplete_wallets=sum(not r["canonical_series_complete"] for r in results),
                  discovery_issues=discovery_issues,profitable=profitable,all_results=results,public_api_requests=api.requests,
                  sources=DOCS,no_model_or_account_changes=True,cache_hits=api.cache_hits,
                  earliest_receipt_utc=datetime.fromtimestamp(min(api.observed_times),timezone.utc).isoformat(),
                  latest_receipt_utc=datetime.fromtimestamp(max(api.observed_times),timezone.utc).isoformat())
    dump(args.output/"report.json",report)
    render(args.output,report)
    print("RESULTS "+json.dumps(dict(wallets_scanned=len(results),complete_wallets=report["complete_wallets"],
                                    profitable=[{k:r[k] for k in ("name","wallet","markets","api_reported_realized_pnl","api_reported_unrealized_pnl","api_reported_total_pnl")} for r in profitable[:15]],report=str(args.output/"report.html")),default=str))


if __name__ == "__main__":
    main()
