from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import patch

from btc15.data import iso
from btc15.paper import Settings
from btc15.review import DraftSigner, ReviewStore, build_ticket, recheck_ticket
from btc15.robinhood import parse_contract, page_data, validate_event_url
from tests.test_research import reference_market

NOW = 1800000000
END = NOW + 480
EID = "11111111-1111-4111-8111-111111111111"
CID = "22222222-2222-4222-8222-222222222222"
URL = "https://robinhood.com/us/en/prediction-markets/crypto/events/example-btc/"


def source_fixture():
    ref = reference_market(END)
    event = {"id": EID, "name": "BTC 15 min test", "state": "ARSENAL_EVENT_STATE_ACTIVE",
             "longDescription": "CF Benchmarks BRTI sixty seconds at least",
             "eventContracts": {"0": {
                 "id": CID, "eventId": EID, "symbol": ref["ticker"],
                 "exchange": "EXCHANGE_SOURCE_KALSHI", "multiplier": "1",
                 "tradability": "EVENT_CONTRACT_TRADABILITY_TRADABLE",
                 "floorStrikeValue": "60000", "openDate": iso(END - 900),
                 "expectedExpirationTime": iso(END + 300),
                 "expirationDate": iso(END + 7 * 86400),
                 "tickPriceRanges": [{"start": "0", "end": ".1", "step": ".001"},
                                     {"start": ".1", "end": ".9", "step": ".01"},
                                     {"start": ".9", "end": "1", "step": ".001"}],
             }}, "timeline": {"entries": [{"title": "Contract resolves", "timestamp": iso(END)}]}}
    quote = {"instrument_id": CID, "symbol": ref["ticker"], "yes_bid_price": ".69",
             "yes_ask_price": ".70", "no_bid_price": ".30", "no_ask_price": ".31",
             "updated_at": iso(NOW), "ask_venue_timestamp": iso(NOW), "bid_venue_timestamp": iso(NOW)}
    return ref, {"event": event, "quotes": {CID: quote}}


def draft_fixture():
    ref, props = source_fixture()
    rh = parse_contract(props, ref, URL)
    decision = {"action": "PAPER_BUY", "p_yes": .85, "side": "yes", "quantity": 13,
                "model_id": "test", "decision_seconds_before_close": 480}
    return ref, props, rh, decision, build_ticket(decision, ref, rh, Settings(), NOW + 1)


class WorkspaceFiles(unittest.TestCase):
    def setUp(self):
        self.temporary_root = Path(__file__).resolve().parents[1] / "data/test-temp"
        self.temporary_root.mkdir(parents=True, exist_ok=True)
        self.temp = Path(tempfile.mkdtemp(prefix="review-", dir=self.temporary_root))

    def tearDown(self):
        self.doCleanups()
        if not self.temp.resolve().is_relative_to(self.temporary_root.resolve()):
            raise RuntimeError("Refusing to clean up outside test workspace")
        shutil.rmtree(self.temp)


class RobinhoodParsingTests(unittest.TestCase):
    def test_payout_and_latest_expiration_are_not_the_close_time(self):
        ref, props = source_fixture()
        parsed = parse_contract(props, ref, URL)
        self.assertEqual(parsed.close, END)
        self.assertEqual(parsed.contract_id, CID)
        self.assertEqual(parsed.quote("yes"), (.69, .70))

    def test_actual_exchange_target_and_contract_must_match(self):
        for key, bad in (("floorStrikeValue", "60000.01"), ("symbol", "KXOTHER"),
                         ("exchange", "EXCHANGE_SOURCE_OTHER"), ("multiplier", "2"),
                         ("eventId", str(uuid.uuid4()))):
            with self.subTest(key=key):
                ref, props = source_fixture()
                props["event"]["eventContracts"]["0"][key] = bad
                with self.assertRaises(ValueError):
                    parse_contract(props, ref, URL)

    def test_different_window_and_quote_id_are_rejected(self):
        ref, props = source_fixture()
        props["event"]["timeline"]["entries"][0]["timestamp"] = iso(END + 300)
        with self.assertRaises(ValueError):
            parse_contract(props, ref, URL)
        ref, props = source_fixture()
        props["quotes"][CID]["instrument_id"] = str(uuid.uuid4())
        with self.assertRaises(ValueError):
            parse_contract(props, ref, URL)

    def test_unsigned_page_script_is_only_parsed_as_data(self):
        _, props = source_fixture()
        raw = json.dumps({"props": {"pageProps": props}})
        html = '<html><script id="__NEXT_DATA__" type="application/json">' + raw + '</script></html>'
        self.assertEqual(page_data(html), props)
        with self.assertRaises(ValueError):
            page_data("<html>Sign in or blocked</html>")

    def test_external_and_malformed_handoff_destinations_are_rejected(self):
        for url in ("https://evil.example/", URL + "?token=test", URL + "#test",
                    URL.replace("https://", "http://"), URL.replace("robinhood.com", "robinhood.com.evil.example"),
                    URL.replace("robinhood.com", "user@robinhood.com")):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_event_url(url)

    def test_null_outcome_quote_is_not_a_zero_price(self):
        ref, props = source_fixture()
        props["quotes"][CID]["yes_ask_price"] = None
        parsed = parse_contract(props, ref, URL)
        with self.assertRaises(ValueError):
            parsed.quote("yes")


class DraftRulesTests(unittest.TestCase):
    def test_draft_uses_robinhood_quote_tick_grid_and_budget(self):
        _, _, _, _, ticket = draft_fixture()
        self.assertEqual(ticket["limit_price"], .71)
        self.assertEqual(ticket["quantity"], 13)
        self.assertAlmostEqual(ticket["estimated_total"], 9.49)
        self.assertLessEqual(ticket["estimated_total"], ticket["maximum_spend"])
        self.assertEqual(ticket["expires_at"], NOW + 20)

    def test_late_or_stale_quotes_cannot_create_a_draft(self):
        ref, _, rh, decision, _ = draft_fixture()
        for now, candidate in ((NOW + 21, replace(rh, quote_at=NOW + 21)),
                               (NOW + 6, rh), (NOW - 1, rh)):
            with self.subTest(now=now), self.assertRaises(ValueError):
                build_ticket(decision, ref, candidate, Settings(), now)

    def test_robinhood_can_reject_a_qualifying_reference_signal(self):
        ref, _, rh, decision, _ = draft_fixture()
        expensive = replace(rh, yes_bid=.88, yes_ask=.89)
        with self.assertRaisesRegex(ValueError, "edge"):
            build_ticket(decision, ref, expensive, Settings(), NOW + 1)

    def test_price_movement_and_expiry_block_handoff(self):
        _, _, rh, _, ticket = draft_fixture()
        with self.assertRaises(ValueError):
            recheck_ticket(ticket, replace(rh, quote_at=NOW + 5, yes_ask=.72), Settings(), NOW + 5)
        with self.assertRaises(ValueError):
            recheck_ticket(ticket, replace(rh, quote_at=NOW + 21), Settings(), NOW + 21)
        with self.assertRaises(ValueError):
            recheck_ticket(ticket, replace(rh, contract_id=str(uuid.uuid4())), Settings(), NOW + 1)

    def test_revalidation_never_extends_the_prediction_window(self):
        _, _, rh, _, ticket = draft_fixture()
        checked = recheck_ticket(ticket, replace(rh, quote_at=NOW + 5), Settings(), NOW + 5)
        self.assertEqual(checked["expires_at"], ticket["expires_at"])
        self.assertEqual(checked["quantity"], ticket["quantity"])
        self.assertEqual(checked["limit_price"], ticket["limit_price"])


class DraftPersistenceTests(WorkspaceFiles):
    def test_restart_duplicate_and_budget_handling(self):
        *_, ticket = draft_fixture()
        path = self.temp / "review.sqlite3"
        store = ReviewStore(path)
        self.assertTrue(store.put(ticket))
        self.assertFalse(store.put({**ticket, "id": str(uuid.uuid4())}))
        store.reserve_handoff(ticket, Settings(daily_loss_limit=15), NOW + 2)
        with self.assertRaises(ValueError):
            store.reserve_handoff(ticket, Settings(), NOW + 2)
        store.db.close()
        store = ReviewStore(path)
        try:
            self.assertEqual(store.get(ticket["id"])["state"], "handed_off")
            second = {**ticket, "id": str(uuid.uuid4()), "ticker": ticket["ticker"] + "-2"}
            store.put(second)
            with self.assertRaisesRegex(ValueError, "budget"):
                store.reserve_handoff(second, Settings(daily_loss_limit=15), NOW + 2)
        finally:
            store.db.close()

    def test_expired_dismissed_and_changed_drafts_are_not_opened(self):
        *_, ticket = draft_fixture()
        store = ReviewStore(self.temp / "review.sqlite3")
        try:
            store.put(ticket)
            with self.assertRaises(ValueError):
                store.reserve_handoff({**ticket, "quantity": 100}, Settings(), NOW + 2)
            store.expire(NOW + 21)
            self.assertEqual(store.get(ticket["id"])["state"], "expired")
            with self.assertRaises(ValueError):
                store.reserve_handoff(ticket, Settings(), NOW + 21)
        finally:
            store.db.close()

    def test_lock_delay_cannot_bypass_the_review_deadline(self):
        *_, ticket = draft_fixture()
        store = ReviewStore(self.temp / "review.sqlite3")
        try:
            store.put(ticket)
            with patch("btc15.review.time.monotonic", side_effect=[0, 25]), self.assertRaises(ValueError):
                store.reserve_handoff(ticket, Settings(), NOW + 2)
            self.assertEqual(store.get(ticket["id"])["state"], "ready")
        finally:
            store.db.close()


class SignatureTests(WorkspaceFiles):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser signature interoperability")
    def test_browser_verifies_python_signature_and_rejects_changed_or_expired_ticket(self):
        *_, ticket = draft_fixture()
        signer = DraftSigner(self.temp)
        extension = self.temp / "helper"
        signer.install_public_key(extension)
        source = (extension / "trusted-key.js").read_text(encoding="utf-8")
        public = json.loads(source.split("=", 1)[1].strip().rstrip(";"))
        url = signer.handoff_url(ticket, NOW + 2)
        payload = {"token": url.split("#btc15=")[1], "public": public, "now": NOW + 2}
        logic = Path(__file__).resolve().parents[1] / "handoff_extension/logic.js"
        script = r"""
const fs = require('node:fs');
global.crypto = require('node:crypto').webcrypto;
const api = require(process.argv[1]);
const p = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const t = await api.verifyEnvelope(p.token, p.public, p.now);
  if (t.side !== 'yes') throw Error('Wrong verified side');
  let rejected = 0;
  const pieces = p.token.split('.');
  const raw = JSON.parse(Buffer.from(pieces[0], 'base64url'));
  raw.quantity = 500;
  try { await api.verifyEnvelope(Buffer.from(JSON.stringify(raw)).toString('base64url') + '.' + pieces[1], p.public, p.now); }
  catch { rejected++; }
  try { await api.verifyEnvelope(p.token, p.public, t.expires_at + 1); }
  catch { rejected++; }
  if (rejected !== 2) throw Error('Tampering/expiry were not rejected');
  console.log('Signature, tampering and expiry checks passed');
})().catch(e => { console.error(e.message); process.exit(1); });
"""
        result = subprocess.run(["node", "-e", script, str(logic)], input=json.dumps(payload),
                                text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("passed", result.stdout)

    def test_demo_and_expired_tickets_are_not_signed(self):
        *_, ticket = draft_fixture()
        signer = DraftSigner(self.temp)
        for candidate, now in (({**ticket, "synthetic": True}, NOW + 2), (ticket, NOW + 21)):
            with self.assertRaises(ValueError):
                signer.handoff_url(candidate, now)


if __name__ == "__main__":
    unittest.main()
