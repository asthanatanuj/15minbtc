"""Exercise the product boundary with real HTTP, SQLite persistence and paper fills."""

import csv
import gzip
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.request import build_opener, HTTPCookieProcessor
from http.cookiejar import CookieJar

from btcdesk.data import forecast_status, read_rows, Library
from btcdesk.paths import Paths, ROOT
from btcdesk.runtime import Runtime
from btcdesk.server import DeskServer, make_handler


class ForecastFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.f = dict(ticker="A", forecast_created_at=1000, close_time=1600, p_yes=.7)

    def test_current_matching_contract(self):
        self.assertEqual(forecast_status(self.f, 1040, "A")["state"], "current")

    def test_expired_wrong_contract_future_and_old_receipts_are_delayed(self):
        for now, ticker in ((1600, "A"), (1040, "B"), (999, "A"), (1091, "A")):
            with self.subTest(now=now, ticker=ticker):
                self.assertEqual(forecast_status(self.f, now, ticker)["state"], "delayed")

    def test_missing_forecast_is_an_explicit_wait(self):
        self.assertEqual(forecast_status(None)["state"], "waiting")

    def test_invalid_probability_or_timestamps_never_reach_current_cards(self):
        for extra in (dict(p_yes=float("nan")), dict(p_yes=1.5), dict(p_yes=True),
                      dict(forecast_created_at="invalid"), dict(close_time=float("inf"))):
            self.assertEqual(forecast_status(self.f | extra, 1040, "A")["state"], "waiting")

    def test_database_reader_cannot_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.sqlite3"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE evidence (value TEXT)")
            db.execute("INSERT INTO evidence VALUES ('original')")
            db.commit(); db.close()
            with self.assertRaises(sqlite3.OperationalError):
                read_rows(path, "DELETE FROM evidence")
            self.assertEqual(read_rows(path, "SELECT value FROM evidence"), [{"value": "original"}])

    def test_chart_resume_only_reads_bounded_tail_after_long_absence(self):
        from btc15.terminal_chart import LiveTradeFeed
        from btc15.research_store import ResearchStore
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ResearchStore(root / "data/research.sqlite3")
            base = int(time.time() // 5) * 5 - 100
            def insert(i):
                store.db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?)",
                    ("coinbase", str(i), base+5*i, base+5*i, 60000+i, .1, "buy"))
                store.db.commit()
            insert(0)
            feed = LiveTradeFeed(root, lookback_rows=3, enable_rest_fallback=False)
            for i in range(1, 11):
                insert(i)
            feed.refresh()
            self.assertEqual(feed.last_rowid, 11)
            self.assertEqual(set(feed.buckets_5s), {base, base+40, base+45, base+50})
            feed._session.close(); store.close()


class WorkspaceHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source = self.base / "original"
        self.source.mkdir()
        self.paths = Paths(ROOT, self.source, self.base / "workspace")
        self.runtime = Runtime(self.paths, demo=True)
        self.runtime.start()
        self.server = DeskServer(("127.0.0.1", 0), make_handler(self.runtime))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))
        password = (self.paths.state / 'admin-login.txt').read_text().split('Password: ')[1].strip()
        self.assertEqual(self.request('/api/login', dict(username='admin', password=password))[0], 200)
        self.token = self.request("/api/bootstrap")[1]["token"]

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.runtime.close()
        self.tmp.cleanup()

    def request(self, path, body=None, *, headers=None, raw=False):
        data = None if body is None else json.dumps(body).encode()
        head = {"Content-Type": "application/json"}
        if hasattr(self, 'token'):
            head['X-Desk-Token'] = self.token
        head.update(headers or {})
        request = Request(self.url+path, data=data, headers=head)
        try:
            response = self.opener.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            content = response.read()
            return response.status, content if raw else json.loads(content), response.headers

    def buy(self, **overrides):
        body = dict(ticker="DEMO-BTC15", side="yes", qty=10, expected_price=.64)
        return self.request("/api/paper/buy", body | overrides)

    def test_login_required_for_every_data_route_and_download(self):
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))
        for path in ('/api/bootstrap', '/api/state', '/api/overview', '/api/models', '/api/pnl', '/api/paper',
                     '/api/library', '/api/system', '/api/document?id=anything', '/api/paper/export'):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 401)
        for path in ('/', '/terminal', '/app.js', '/terminal.js'):
            status, html, _ = self.request(path, raw=True)
            self.assertEqual(status, 200)  # Redirect followed to the public sign-in screen.
            self.assertIn(b'Welcome back', html)
        self.assertEqual(self.request('/api/health')[0], 200)
        self.assertEqual(self.buy()[0], 401)

    def test_models_route_and_page_assets(self):
        _, html, _ = self.request('/', raw=True)
        self.assertIn(b'id="page-models"', html)
        self.assertIn(b'id="model-terminal"', html)
        self.assertIn(b'id="model-list"', html)
        _, js, _ = self.request('/app.js', raw=True)
        self.assertIn(b'model-card', js)
        self.assertIn(b'barPct', js)
        _, css, _ = self.request('/app.css', raw=True)
        self.assertIn(b'.model-card.ready.down', css)
        status, data, _ = self.request('/api/models')
        self.assertEqual(status, 200)
        self.assertTrue(data['demo'])
        self.assertEqual(data['ticker'], 'DEMO-BTC15')
        by_key = {m['key']: m for m in data['models']}
        for key in ('strike60', 'original', 'nov27', 'retrained', 'settlement',
                    'candles', 'trend_control', 'trend_raw', 'trend', 'market', 'hourly'):
            self.assertEqual(by_key[key]['state'], 'ready', key)
        self.assertEqual(by_key['candles']['side'], 'DOWN')
        self.assertAlmostEqual(by_key['candles']['confidence'], 1 - by_key['candles']['p_yes'])

    def test_pnl_route_and_page_assets(self):
        _, html, _ = self.request('/', raw=True)
        for token in (b'data-page="pnl"', b'id="page-pnl"', b'id="pnl-chart"',
                      b'id="pnl-bot-rows"', b'id="pnl-model-rows"', b'id="pnl-trade-rows"'):
            self.assertIn(token, html)
        _, js, _ = self.request('/app.js', raw=True)
        self.assertIn(b'drawPnlChart', js)
        self.assertIn(b'/api/pnl', js)
        _, css, _ = self.request('/app.css', raw=True)
        self.assertIn(b'.pnl-legend', css)
        status, data, _ = self.request('/api/pnl')
        self.assertEqual(status, 200)
        self.assertTrue(data['demo'])
        self.assertGreaterEqual(len(data['bots']), 2)
        self.assertGreaterEqual(len(data['models']), 2)
        self.assertIn('active', data['summary'])
        self.assertAlmostEqual(data['summary']['active']['realized_pnl'], 9.2)
        self.assertGreater(len(data['recent_trades']), 0)

    def test_logout_revokes_session_and_replay(self):
        jar = next(handler.cookiejar for handler in self.opener.handlers if hasattr(handler, 'cookiejar'))
        cookie = '; '.join(c.name+'='+c.value for c in jar)
        self.assertEqual(self.request('/api/logout', {})[0], 200)
        self.assertEqual(self.request('/api/bootstrap')[0], 401)
        self.assertEqual(self.request('/api/bootstrap', headers={'Cookie':cookie})[0], 401)
        self.assertEqual(self.buy()[0], 401)

    def test_wrong_credentials_and_login_csrf_are_rejected(self):
        self.assertEqual(self.request('/api/login', dict(username='admin', password='wrong'))[0], 401)
        self.assertEqual(self.request('/api/login', {}, headers={'Origin':'https://evil.example'})[0], 403)

    def test_login_cookie_is_httponly_and_session_token_rotates(self):
        password = (self.paths.state / 'admin-login.txt').read_text().split('Password: ')[1].strip()
        old_token = self.token
        status, _, headers = self.request('/api/login', dict(username='admin', password=password))
        self.assertEqual(status, 200)
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertIn('SameSite=Strict', headers['Set-Cookie'])
        self.token = self.request('/api/bootstrap')[1]['token']
        self.assertNotEqual(self.token, old_token)
        self.assertEqual(self.request('/api/logout', {}, headers={'X-Desk-Token':old_token})[0], 403)

    def test_compressed_market_data_retains_the_full_snapshot(self):
        status, content, headers = self.request('/api/state?tf=5', headers={'Accept-Encoding':'gzip'}, raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Encoding'], 'gzip')
        data = json.loads(gzip.decompress(content))
        self.assertEqual(data['tf_seconds'], 5)
        self.assertIn('signals', data)
        self.assertIn('oracle', data)
        self.assertLess(len(content), len(gzip.decompress(content)))
        status, content, headers = self.request('/api/state?tf=5', headers={'Accept-Encoding':'gzip;q=0'}, raw=True)
        self.assertNotIn('Content-Encoding', headers)
        self.assertEqual(json.loads(content)['tf_seconds'], 5)

    def test_second_app_on_another_port_does_not_replace_the_live_login(self):
        second = DeskServer(('127.0.0.1', 0), make_handler(self.runtime))
        thread = threading.Thread(target=second.serve_forever, daemon=True)
        thread.start()
        try:
            password = (self.paths.state / 'admin-login.txt').read_text().split('Password: ')[1].strip()
            request = Request(f'http://127.0.0.1:{second.server_port}/api/login',
                data=json.dumps(dict(username='admin', password=password)).encode(),
                headers={'Content-Type':'application/json'})
            with self.opener.open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(self.request('/api/bootstrap')[0], 200)
        finally:
            second.shutdown(); second.server_close(); thread.join()

    def test_credentials_and_password_hash_are_never_documents_or_static_files(self):
        secret = (self.paths.state / 'admin-login.txt').read_text().split('Password: ')[1].strip().encode()
        for path in ('/data/unified/admin-login.txt', '/admin-auth.json',
                     '/api/document?id=../../data/unified/admin-login.txt'):
            status, content, _ = self.request(path, raw=True)
            self.assertIn(status, (400, 404))
            self.assertNotIn(secret, content)

    def test_overview_is_a_complete_explicit_demo(self):
        status, data, _ = self.request("/api/overview?tf=5")
        self.assertEqual(status, 200)
        self.assertTrue(data["demo"])
        self.assertEqual(data["chart"]["tf_seconds"], 5)
        self.assertGreater(len(data["chart"]["bars"]), 10)
        self.assertEqual(data["forecast"]["state"], "current")
        self.assertFalse(list(self.source.iterdir()), "The original directory must stay untouched")

    def test_invalid_timeframe_returns_readable_error(self):
        status, data, _ = self.request("/api/overview?tf=60")
        self.assertEqual(status, 400)
        self.assertIn("5, 10, or 15", data["error"])

    def test_terminal_serves_native_controls_with_csp_compatible_scripts(self):
        status, html, headers = self.request("/terminal", raw=True)
        self.assertEqual(status, 200)
        for control in (b'chk-fvg', b'chk-bias', b'chk-c', b'btn-5s', b'btn-10s', b'btn-15s',
                        b'Active Contract &amp; BRTI', b'4-Timeframe Alignment', b'Chop Gate &amp; Zone Room'):
            self.assertIn(control, html)
        self.assertNotIn(b'onclick=', html)
        self.assertNotIn(b'onchange=', html)
        self.assertIn("script-src 'self';", headers["Content-Security-Policy"])
        self.assertEqual(self.request("/terminal.css", raw=True)[0], 200)
        status, script, headers = self.request("/terminal.js", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'show_c=${showc}', script)
        self.assertIn(b'bias=${bias}', script)

    def test_terminal_filter_combinations_have_independent_caches(self):
        self.runtime.demo = False
        self.runtime.chart_feed = Mock()
        self.runtime.chart_feed.snapshot.side_effect = lambda **kwargs: {"options": kwargs}
        for tf in (5, 10, 15):
            for show_c in (0, 1):
                for bias in (0, 1):
                    status, data, _ = self.request(f"/api/state?tf={tf}&show_c={show_c}&bias={bias}")
                    self.assertEqual(status, 200)
                    self.assertEqual(data["options"], dict(tf_seconds=tf, show_c_signals=bool(show_c), require_bias_alignment=bool(bias)))
        self.assertEqual(self.runtime.chart_feed.snapshot.call_count, 12)
        self.assertFalse(self.runtime.chart()["options"]["show_c_signals"])
        self.assertFalse(self.runtime.chart()["options"]["require_bias_alignment"])
        self.assertEqual(self.runtime.chart_feed.snapshot.call_count, 12)
        # Native Terminal polling must not alternate between fresh and cached data
        # when rendering takes part of the original 1.5-second poll interval.
        self.request("/api/state?tf=10")
        self.assertEqual(self.runtime.chart_feed.snapshot.call_count, 13)

    def test_terminal_returns_exact_terminal_calculations_including_grade_c(self):
        from tests.test_terminal_chart import _buckets_from_ticks
        from btc15.terminal_chart import compute_terminal_chart_state
        base = 1796000000
        prices = {72: 60075., 73: 60030., 80: 60050., 81: 60025., 84: 60048.,
                  85: 60025., 96: 60062., 97: 60068.}
        buckets = _buckets_from_ticks([(base+i*10+2, prices.get(i, 60000+i*.4),
                                       .8 if i == 96 else .2 if i == 97 else .05, "buy") for i in range(99)])
        self.runtime.demo = False
        self.runtime.chart_feed = Mock()
        self.runtime.chart_feed.snapshot.side_effect = lambda **kwargs: compute_terminal_chart_state(
            buckets, now_ts=base+990, **kwargs)
        for show_c, bias in ((0, 0), (1, 0), (1, 1)):
            expected = compute_terminal_chart_state(buckets, tf_seconds=10, show_c_signals=bool(show_c),
                                                 require_bias_alignment=bool(bias), now_ts=base+990)
            status, result, _ = self.request(f"/api/state?tf=10&show_c={show_c}&bias={bias}")
            self.assertEqual(status, 200)
            self.assertIn('state', result.pop('strike_minute'))
            self.assertEqual(result, expected)
            if show_c and not bias:
                self.assertTrue(any(s["grade"] == "C" and s["fresh_zone_blocked"] for s in result["signals"]))

    def test_paper_buy_sell_fees_history_and_csv_agree(self):
        self.assertEqual(self.buy()[0], 200)
        snapshot = self.request("/api/paper")[1]
        self.assertAlmostEqual(snapshot["account"]["cash"], 293.43)
        self.assertEqual(snapshot["open_positions"][0]["qty"], 10)
        self.assertEqual(snapshot["open_positions"][0]["mark_basis"], "Live bid")
        status, _, _ = self.request("/api/paper/sell", dict(ticker="DEMO-BTC15", side="yes", qty=10, expected_price=.61))
        self.assertEqual(status, 200)
        snapshot = self.request("/api/paper")[1]
        self.assertEqual(snapshot["open_positions"], [])
        self.assertAlmostEqual(snapshot["account"]["cash"], 299.36)
        self.assertAlmostEqual(snapshot["account"]["realized_pnl"], -.64)
        status, content, headers = self.request("/api/paper/export", raw=True)
        rows = list(csv.DictReader(StringIO(content.decode("utf-8-sig"))))
        self.assertEqual([r["action"] for r in rows], ["BUY", "SELL"])
        self.assertEqual(rows[-1]["realized_pnl"], "-0.6400")
        self.assertIn("attachment", headers["Content-Disposition"])

    def test_account_persists_across_runtime_restart(self):
        self.buy()
        other = Runtime(self.paths, demo=True)
        try:
            self.assertAlmostEqual(other.ledger.state_snapshot()["account"]["cash"], 293.43)
        finally:
            other.close()

    def test_stale_expired_or_future_quote_cannot_fill(self):
        current = self.runtime.feed.current_quote()
        for overrides in (dict(updated_at=time.time()-10, stale=False), dict(close_time=time.time()-1),
                          dict(updated_at=time.time()+10, stale=False)):
            with self.subTest(overrides=overrides), patch.object(self.runtime.feed, "current_quote", return_value=current | overrides):
                self.assertEqual(self.buy()[0], 400)
        self.assertEqual(self.runtime.ledger.state_snapshot()["account"]["cash"], 300)

    def test_rollover_price_movement_and_depth_are_rechecked(self):
        for overrides in (dict(ticker="previous-market"), dict(expected_price=.60), dict(qty=86)):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.buy(**overrides)[0], 400)
        self.assertEqual(self.runtime.ledger.state_snapshot()["account"]["cash"], 300)

    def test_fractional_boolean_and_negative_quantity_cannot_fill(self):
        for qty in (True, 1.5, 0, -2, "10"):
            with self.subTest(qty=qty):
                self.assertEqual(self.buy(qty=qty)[0], 400)

    def test_stale_mark_uses_cost_and_disables_sale(self):
        self.buy()
        quote = self.runtime.feed.current_quote() | dict(stale=True, yes_bid=.99)
        with patch.object(self.runtime.feed, "current_quote", return_value=quote):
            position = self.request("/api/paper")[1]["open_positions"][0]
        self.assertEqual(position["mark_basis"], "Entry cost")
        self.assertEqual(position["mark_value"], 6.4)
        self.assertFalse(position["can_sell"])

    def test_csrf_and_cross_origin_requests_are_rejected(self):
        body = dict(ticker="DEMO-BTC15", side="yes", qty=1, expected_price=.64)
        for headers in ({"X-Desk-Token": ""}, {"X-Desk-Token": "\u00e9"}, {"Origin": "https://unrelated.example"}, {"Host": "unrelated.example"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/api/paper/buy", body, headers=headers)[0], 403)
        self.assertEqual(self.runtime.ledger.state_snapshot()["account"]["cash"], 300)

    def test_deposit_is_recorded_separately_from_profit(self):
        self.assertEqual(self.request("/api/paper/deposit", {"amount": 50})[0], 200)
        account = self.request("/api/paper")[1]["account"]
        self.assertEqual(account["cash"], 350)
        self.assertEqual(account["net_pnl"], 0)
        for amount in (-10, 0, True, "50", float("nan")):
            self.assertEqual(self.request("/api/paper/deposit", {"amount": amount})[0], 400)

    def test_authenticated_stop_leaves_account_intact(self):
        self.buy()
        self.assertEqual(self.request("/api/shutdown", {})[0], 200)
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())
        self.assertAlmostEqual(self.runtime.ledger.state_snapshot()["account"]["cash"], 293.43)

    def test_library_only_serves_known_documents_and_sandboxes_html(self):
        directory = self.runtime.library.source / "data/reports/example"
        directory.mkdir(parents=True)
        (directory / "report.html").write_text("<script>alert('no')</script><h1>Evidence</h1>")
        self.runtime.library.updated = 0
        entries = self.request("/api/library")[1]
        report = next(e for e in entries if e["format"] == "html")
        status, content, headers = self.request("/api/document?id="+report["id"], raw=True)
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox;"))
        self.assertNotIn("allow-scripts", headers["Content-Security-Policy"])
        self.assertEqual(self.request("/api/document?id=../../config.json")[0], 400)
        self.assertEqual(self.request("/../config.json")[0], 404)

    def test_archived_report_labels_use_current_terminology_without_rewriting_sources(self):
        folder = self.source / "artifacts/retired_pressure_runs/example"
        folder.mkdir(parents=True)
        original = '{"name":"RETIRED research", "file":"retired_pressure_runs/example"}'
        (folder / "report.json").write_text(original)
        library = Library(ROOT, self.source)
        entry = next(e for e in library.list() if e["category"] == "Saved reports")
        self.assertNotIn("retired", entry["title"].lower())
        _, content = library.get(entry["id"])
        self.assertNotIn(b"retired", content.lower())
        self.assertIn(b"TERMINAL research", content)
        self.assertEqual((folder / "report.json").read_text(), original)


class HourlyIntegrationTests(unittest.TestCase):
    def test_recent_candles_are_time_bounded_to_avoid_cached_stale_endpoint(self):
        from btc1h.live_advisor import fetch_recent_coinbase_1m
        session = Mock()
        response = session.get.return_value
        response.json.return_value = [[1790000040, 99, 102, 100, 101, 1], [1790000100, 99, 102, 100, 101, 1]]
        with patch("btc1h.live_advisor.time.time", return_value=1790000105):
            result = fetch_recent_coinbase_1m(session)
        kwargs = session.get.call_args.kwargs
        self.assertIn("start", kwargs["params"])
        self.assertIn("end", kwargs["params"])
        self.assertEqual([r[0] for r in result], [1790000040])

    def test_equity_market_window_tracks_new_york_daylight_saving(self):
        from datetime import datetime, timezone
        import numpy as np
        from btc1h.features import BTC_FEATURE_NAMES
        from btc1h.live_advisor import build_live_btc_vector
        store = Mock(); store.latest.return_value = None
        bars = [(i*60, 60000., 60002., 59998., 60000.+.01*i) for i in range(12500)]
        for stamp, expected in (("2026-07-06T13:45:00", 1), ("2026-12-07T13:45:00", 0), ("2026-12-07T14:45:00", 1)):
            cutoff = int(datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp())
            vector = build_live_btc_vector({}, cutoff=cutoff, strike=60000, remaining_min=45,
                                          cb_bars=bars, live_store=store, research_db=None)
            self.assertEqual(vector[BTC_FEATURE_NAMES.index("us_market_open")], expected)


class LiveModelReaderTests(unittest.TestCase):
    def test_waiting_and_corrupt_database_fall_back_without_crashing(self):
        from btcdesk.live_models import LiveModelReader
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            state = base / "state"
            source.mkdir(); state.mkdir()
            reader = LiveModelReader(Paths(ROOT, source, state))
            chart = {"market": {"ticker": "KXBTC15M-TEST", "strike": 98000, "close_time": 2000,
                                "yes_bid": .54, "yes_ask": .58, "no_bid": .42, "no_ask": .46, "quote_at": 1500}}
            snap = reader.snapshot(chart, {"state": "waiting", "message": "Loading"}, {"state": "waiting", "message": "Loading"}, now=1500)
            by_key = {m["key"]: m for m in snap["models"]}
            for key in ("strike60", "original", "nov27", "retrained", "settlement",
                        "candles", "trend_control", "trend_raw", "trend"):
                self.assertEqual(by_key[key]["state"], "waiting", key)
            self.assertEqual(by_key["market"]["state"], "ready")
            self.assertAlmostEqual(by_key["market"]["p_yes"], .56)

            (state / "bucko-tracker.sqlite3").write_text("not a sqlite file")
            corrupt = reader.snapshot(chart, {}, {}, now=1500)
            self.assertEqual(len(corrupt["models"]), len(snap["models"]))

    def test_live_models_read_sqlite_studies_and_side_polarity(self):
        from btc15.features import FEATURE_NAMES
        from btcdesk.live_models import LiveModelReader
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            state = base / "state"
            source.mkdir(); state.mkdir()
            now = 1600.0
            case_ts = 1500.0
            ticker = "KXBTC15M-LIVE"
            db = sqlite3.connect(state / "bucko-tracker.sqlite3")
            db.execute("""CREATE TABLE cases (id INTEGER PRIMARY KEY, ticker TEXT, model_id TEXT,
                created_at REAL, p_up REAL, snapshot_json TEXT, flags_json TEXT, context_ok INTEGER, bucko_ok INTEGER)""")
            snap_json = json.dumps({"market": {"yes_bid": .58, "yes_ask": .62, "no_bid": .38, "no_ask": .42, "close_time": 2100}})
            flags_json = json.dumps({"timeframe_alignment": True, "bias_15m": True, "fresh_zone_clear": True})
            db.execute("INSERT INTO cases VALUES (1,?,?,?,?,?,?,1,0)", (ticker, "strike-m1", case_ts, .71, snap_json, flags_json))
            db.commit(); db.close()

            fdb = sqlite3.connect(state / "strike-minute-feedback.sqlite3")
            fdb.execute("CREATE TABLE calls (ticker TEXT, model_id TEXT, created_at REAL, feature_json TEXT)")
            fdb.execute("INSERT INTO calls VALUES (?,?,?,?)", (ticker, "strike-m1", case_ts, json.dumps([0.1] * len(FEATURE_NAMES))))
            fdb.commit(); fdb.close()

            cdb = sqlite3.connect(state / "candle-paper.sqlite3")
            cdb.execute("CREATE TABLE signals (source_id INTEGER, snapshot_json TEXT)")
            cdb.execute("INSERT INTO signals VALUES (1,?)", (json.dumps({"candle_study": {"captured_at": 1502, "probabilities": {"settlement": .61, "candles": .33}}}),))
            cdb.commit(); cdb.close()

            tdb = sqlite3.connect(state / "trend-paper.sqlite3")
            tdb.execute("CREATE TABLE frozen_cases (source_id INTEGER, payload_json TEXT)")
            payload = {"snapshot_json": json.dumps({"trend_study": {"captured_at": 1503, "control_yes": .55, "estimates": {"raw_yes": .42, "calibrated_yes": .66}}})}
            tdb.execute("INSERT INTO frozen_cases VALUES (1,?)", (json.dumps(payload),))
            tdb.commit(); tdb.close()

            reader = LiveModelReader(Paths(ROOT, source, state))
            reader.deployed = {"model_id": "orig-m1"}
            reader.retrained = {"id": "ret-m1", "frozen_at": 1000}
            chart = {"market": {"ticker": ticker, "strike": 99000, "close_time": 2100}}
            with patch("btcdesk.live_models.deployed_prediction", return_value=0.68), \
                 patch("btcdesk.live_models.pricing_prediction", return_value=([0.62], [0.69])):
                snap = reader.snapshot(
                    chart,
                    {"state": "ready", "p_btc_up_to_close": .63, "regime": "trend", "created_at": 1510},
                    {"state": "ready", "decision_at": 1520, "outcomes": [{"side": "no", "horizon": 120, "direction": "DOWN", "probability": .67, "current_bid": .41, "predicted_bid": .45}]},
                    now=now,
                )
            by_key = {m["key"]: m for m in snap["models"]}
            self.assertEqual(snap["filters"], {"three_filter": True, "context": True, "full_bucko": False})
            self.assertEqual(by_key["original"]["side"], "UP")
            self.assertAlmostEqual(by_key["candles"]["confidence"], .67)
            self.assertEqual(by_key["candles"]["side"], "DOWN")
            self.assertEqual(by_key["trend_raw"]["side"], "DOWN")
            self.assertEqual(by_key["trend"]["side"], "UP")
            self.assertEqual(by_key["retrained"]["model_id"], "ret-m1")
            self.assertEqual(by_key["resale_no_120"]["side"], "DOWN")


class LivePnlReaderTests(unittest.TestCase):
    def test_live_pnl_reader_aggregates_bots_open_marks_accuracy_and_corrupt_dbs(self):
        from btcdesk.live_pnl import LivePnlReader, UNITS
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            state = base / "state"
            source.mkdir(); state.mkdir()
            now = 2000.0

            db = sqlite3.connect(state / "combo-settlement.sqlite3")
            db.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, started_at REAL, plan_json TEXT, cash_units INTEGER, source_cursor INTEGER);
                CREATE TABLE health (run_id TEXT PRIMARY KEY, checked_at REAL, state TEXT, detail TEXT);
                CREATE TABLE trades (id INTEGER PRIMARY KEY, run_id TEXT, source_id INTEGER, ticker TEXT, side TEXT,
                    strike REAL, created_at REAL, observed_at REAL, close_time REAL, intent_at REAL, entry_due_at REAL,
                    state TEXT, reason TEXT, attempted_at REAL, quantity INTEGER, entry_at REAL, entry_price_units INTEGER,
                    entry_fee_units INTEGER, total_cost_units INTEGER, entry_quote_json TEXT, settlement_at REAL,
                    settlement_result TEXT, settlement_json TEXT, payout_units INTEGER, pnl_units INTEGER);
            """)
            db.execute("INSERT INTO runs VALUES (?,?,?,?,0)",
                       ("r1", 1000.0, json.dumps({"initial_cash_dollars": 300}), int(295.0 * UNITS)))
            db.execute("INSERT INTO health VALUES (?,?,?,?)",
                       ("r1", now - 5, "Paper trading", "Three filters"))
            # Settled win (+$4.00 net), settled loss (-$2.00 net), open winning live mark (+$1.00 before payout)
            db.execute("INSERT INTO trades VALUES (1,'r1',1,'KX1','UP',99000,1100,1100,1500,1100,1101,'settled','',1101,10,1101,5800,2000,60000,'{}',1500,'yes','{}',100000,40000)")
            db.execute("INSERT INTO trades VALUES (2,'r1',2,'KX2','UP',99000,1550,1550,1800,1550,1551,'settled','',1551,2,1551,9500,1000,20000,'{}',1800,'no','{}',0,-20000)")
            db.execute("INSERT INTO trades VALUES (3,'r1',3,'KX_LIVE','UP',99000,1900,1900,2300,1900,1901,'open','',1901,10,1901,4900,1000,50000,'{}',NULL,NULL,NULL,NULL,NULL)")
            db.commit(); db.close()

            cdb = sqlite3.connect(state / "combo-paper.sqlite3")
            cdb.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, started_at REAL, ends_at REAL, plan_json TEXT);
                CREATE TABLE accounts (run_id TEXT, arm TEXT, cash_units INTEGER);
                CREATE TABLE health (run_id TEXT PRIMARY KEY, checked_at REAL, state TEXT, detail TEXT);
                CREATE TABLE signals (run_id TEXT, source_id INTEGER, ticker TEXT, created_at REAL, due_at REAL, side TEXT, chart_ok INTEGER, combo_ok INTEGER, flags_json TEXT, outcome_state TEXT, success INTEGER);
                CREATE TABLE trades (id INTEGER PRIMARY KEY, run_id TEXT, source_id INTEGER, arm TEXT, ticker TEXT, side TEXT, created_at REAL, due_at REAL, close_time REAL, strike REAL, intent_at REAL, entry_due_at REAL, state TEXT, reason TEXT, attempted_at REAL, entry_at REAL, entry_price_units INTEGER, entry_fee_units INTEGER, exit_trigger_at REAL, exit_reason TEXT, exit_at REAL, exit_price_units INTEGER, exit_fee_units INTEGER, exit_quote_json TEXT, pnl_units INTEGER, stressed_pnl_units INTEGER, mark_units INTEGER, mark_at REAL, missed_deadline INTEGER);
            """)
            cdb.execute("INSERT INTO runs VALUES ('cp1', 500.0, 900.0, '{}')")
            cdb.execute("INSERT INTO accounts VALUES ('cp1', 'combo', ?)", (int(301.5 * UNITS),))
            cdb.execute("INSERT INTO health VALUES ('cp1', ?, 'Completed', 'Done')", (now - 500,))
            cdb.execute("INSERT INTO trades VALUES (1,'cp1',1,'combo','KX0','UP',600,660,900,98000,600,601,'closed','',601,601,5000,500,660,'60s',661,7000,500,'{}',15000,13000,NULL,NULL,0)")
            cdb.execute("INSERT INTO signals VALUES ('cp1',1,'KX0',600,660,'UP',1,1,'{}','scored',1)")
            cdb.commit(); cdb.close()

            fdb = sqlite3.connect(state / "strike-minute-feedback.sqlite3")
            fdb.execute("CREATE TABLE calls (ticker TEXT, slot INTEGER, model_id TEXT, created_at REAL, due_at REAL, strike REAL, spot REAL, p_up REAL, side TEXT, feature_json TEXT, state TEXT, outcome_price REAL, outcome_at REAL, success INTEGER)")
            fdb.execute("INSERT INTO calls VALUES ('KX1',0,'m1',1950,2010,99000,99010,.7,'UP','[]','scored',99020,2010,1)")
            fdb.execute("INSERT INTO calls VALUES ('KX2',0,'m1',1960,2020,99000,99010,.7,'UP','[]','scored',98990,2020,0)")
            fdb.commit(); fdb.close()

            (state / "bucko-tracker.sqlite3").write_text("corrupt sqlite")

            reader = LivePnlReader(Paths(ROOT, source, state))
            quote = {"ticker": "KX_LIVE", "updated_at": now - 1, "close_time": now + 300, "stale": False, "yes_bid": .62}
            portfolio = {"account": {"cash": 300.0, "total_deposited": 300.0, "open_market_value": 0.0, "equity": 300.0, "realized_pnl": 0.0, "unrealized_pnl": 0.0, "net_pnl": 0.0, "wins": 0, "losses": 0, "closed_count": 0}, "open_positions": []}
            snap = reader.snapshot(quote, portfolio, now=now)

            by_id = {b["id"]: b for b in snap["bots"]}
            cs = by_id["combo_settlement"]
            self.assertTrue(cs["active"])
            self.assertAlmostEqual(cs["realized_pnl"], 2.0)
            self.assertAlmostEqual(cs["unrealized_pnl"], 1.2)  # 10 * 0.62 - 5.00 cost
            self.assertAlmostEqual(cs["estimated_equity"], 301.2)
            self.assertAlmostEqual(cs["max_drawdown"], 2.0)
            self.assertEqual(cs["wins"], 1)
            self.assertEqual(cs["losses"], 1)

            self.assertFalse(by_id["combo_paper_combo"]["active"])
            self.assertAlmostEqual(by_id["combo_paper_combo"]["realized_pnl"], 1.5)
            self.assertAlmostEqual(snap["summary"]["active"]["realized_pnl"], 2.0)
            self.assertAlmostEqual(snap["summary"]["all"]["realized_pnl"], 3.5)

            models = {m["id"]: m for m in snap["models"]}
            self.assertEqual(models["strike60"]["scored"], 2)
            self.assertAlmostEqual(models["strike60"]["accuracy"], 0.5)
            self.assertEqual(models["combo_paper_sig_combo"]["accuracy"], 1.0)


if __name__ == "__main__":
    unittest.main()
