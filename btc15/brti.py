"""Entitled CF Benchmarks market data only, authenticated with a local Kalshi key."""

import base64
import json
import math
import os
from pathlib import Path
import threading
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa, ed25519
import requests
import websocket

from .data import iso
from .research_store import ResearchStore

REST = "https://external-api.kalshi.com"
WS = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
READ_PATHS = ("/trade-api/v2/cfbenchmarks/values", "/trade-api/v2/cfbenchmarks/history/values", "/trade-api/ws/v2")


def local_credentials(root):
    path = Path(root) / "data/feed_credentials.json"
    value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("Feed credentials must be a JSON object")
    return value


class BrtiClient:
    def __init__(self, key_id, private_key):
        if not isinstance(private_key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)):
            raise ValueError("Kalshi needs an RSA or Ed25519 signing key")
        self.key_id, self.private_key = key_id, private_key
        self.session = requests.Session()

    @classmethod
    def configured(cls, root):
        credentials = local_credentials(root)
        key_id = os.environ.get("KALSHI_API_KEY_ID") or credentials.get("kalshi_api_key_id")
        location = os.environ.get("KALSHI_PRIVATE_KEY_PATH") or credentials.get("kalshi_private_key_path")
        if not key_id or not location:
            return None
        path = Path(location)
        if not path.is_absolute():
            path = Path(root) / path
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        return cls(key_id, key)

    def headers(self, path, now=None):
        path = path.split("?")[0]
        if path not in READ_PATHS:
            raise ValueError("This client permits only CF market-data reads")
        stamp = str(int((time.time() if now is None else now) * 1000))
        message = (stamp + "GET" + path).encode()
        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            signature = self.private_key.sign(message)
        else:
            signature = self.private_key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                               salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": stamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode()}

    def history(self, ending_at):
        if not math.isfinite(ending_at) or ending_at > time.time():
            raise ValueError("Index history must end in the past")
        path = "/trade-api/v2/cfbenchmarks/history/values"
        # CF requires the timestamp to be truncated to the requested granularity.
        # HOUR names that UTC hour; it is not an arbitrary rolling-hour endpoint.
        hour = math.floor(ending_at / 3600) * 3600
        response = self.session.get(REST + path, params={"id": "BRTI", "timespan": "HOUR", "timestamp": iso(hour)},
                                    headers=self.headers(path), timeout=15, allow_redirects=False)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected index-history response")
        return response.json()


def brti_observation(message, received_at):
    if message.get("type") != "cfbenchmarks_value":
        return None
    msg = message["msg"]
    if msg.get("index_id") != "BRTI":
        return None
    raw = json.loads(msg["data"]) if isinstance(msg["data"], str) else msg["data"]
    if raw.get("id") != "BRTI":
        raise ValueError("BRTI frame identity mismatch")
    at, value = float(raw["time"]) / 1000, float(raw["value"])
    if not math.isfinite(at + value) or value <= 0 or at > received_at + 2:
        raise ValueError("Invalid or future BRTI value")
    payload = {"index_id": "BRTI", "value": value}
    average = msg.get("avg_60s_data") or {}
    if average:
        avg = float(average["value"])
        if not math.isfinite(avg) or avg <= 0:
            raise ValueError("Invalid BRTI average")
        payload.update(avg_60s=avg, avg_count=int(average["window_size"]),
            avg_window_seconds=(average["window_end_ts_exclusive"] - average["window_start_ts_ms"]) / 1000)
    return at, payload


class BrtiRecorder(threading.Thread):
    def __init__(self, root, path, stop):
        super().__init__(daemon=True, name="btc15-BRTI")
        self.root, self.path, self.stop = root, path, stop

    def run(self):
        store = ResearchStore(self.path)
        try:
            while not self.stop.is_set():
                connection = client = None
                try:
                    client = BrtiClient.configured(self.root)
                    if client is None:
                        store.try_status("brti", time.time(), "not_configured", "Needs local Kalshi API credentials and CF entitlement; see FEED_SETUP.md")
                        self.stop.wait(30)
                        continue
                    connection = websocket.create_connection(WS, header=client.headers("/trade-api/ws/v2"), timeout=15)
                    connection.send(json.dumps({"id": 1, "cmd": "subscribe",
                        "params": {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}))
                    while not self.stop.is_set():
                        message = json.loads(connection.recv())
                        if message.get("type") == "error":
                            raise ValueError("BRTI subscription rejected; verify entitlement and key scope")
                        now = time.time()
                        item = brti_observation(message, now)
                        if item:
                            at, payload = item
                            with store.db:
                                store.sample("brti", str(message.get("seq")) + ":" + str(at), at, now, payload)
                            store.try_status("brti", now, "collecting", "Actual entitled BRTI feed; official outcomes remain the labels")
                except Exception as exc:
                    # Never print signatures, key IDs, credentials, or raw auth responses.
                    store.try_status("brti", time.time(), "unavailable", type(exc).__name__ + ": check local credentials, entitlement, and connection")
                    self.stop.wait(10)
                finally:
                    if connection:
                        try:
                            connection.close()
                        except Exception:
                            pass
                    if client:
                        client.session.close()
        finally:
            store.close()


def check_access(root):
    """One authenticated data-read check; never prints credentials or responses."""
    client=None
    try:
        client=BrtiClient.configured(root)
        if client is None:
            return {'state':'not_configured','next_step':'Configure local Kalshi key ID and PEM path using FEED_SETUP.md. Gold chart access does not configure Kalshi authentication.'}
        path='/trade-api/v2/cfbenchmarks/values'
        response=client.session.get(REST+path,params={'id':'BRTI'},headers=client.headers(path),timeout=10,allow_redirects=False)
        if response.status_code!=200:
            return {'state':'access_not_verified','http_status':response.status_code,
                    'next_step':'Verify the Kalshi key and CF Benchmarks data entitlement with Kalshi.'}
        return {'state':'authenticated_data_route_available',
                'next_step':'The running collector must receive live BRTI frames before index inputs become available.'}
    except Exception:
        return {'state':'check_failed','next_step':'Check local key configuration and network access; no credentials were logged.'}
    finally:
        if client:client.session.close()


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--check',action='store_true',required=True)
    parser.parse_args()
    print(json.dumps(check_access(Path(__file__).resolve().parent.parent),indent=2))
