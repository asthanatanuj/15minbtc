"""Dependency-free, loopback-only HTTP boundary for the unified app."""

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import secrets
import socket
import threading
from urllib.parse import parse_qs, urlsplit

from . import __version__

ASSETS = Path(__file__).parent / "web"
LOG = logging.getLogger(__name__)


def make_handler(runtime):
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        server_version = "BTCWorkspace/" + __version__
        protocol_version = "HTTP/1.1"

        def send(self, status, payload, mime="application/json; charset=utf-8", *, filename=None, sandbox=False):
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload, allow_nan=False).encode()
            elif isinstance(payload, str):
                payload = payload.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:" if sandbox else
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def valid_host(self):
            host = self.headers.get("Host", "")
            port = self.server.server_port
            return host in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self.valid_host():
                self.send(403, {"error": "Open the app using its local address."})
                return
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            try:
                assets = {"/": ("index.html", "text/html; charset=utf-8"),
                          "/app.css": ("app.css", "text/css; charset=utf-8"),
                          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                          "/favicon.svg": ("favicon.svg", "image/svg+xml")}
                if url.path in assets:
                    name, mime = assets[url.path]
                    self.send(200, (ASSETS / name).read_bytes(), mime)
                elif url.path in ("/terminal", "/terminal.css", "/terminal.js"):
                    from .terminal import terminal_assets
                    html, css, script = terminal_assets()
                    if url.path == "/terminal":
                        self.send(200, html, "text/html; charset=utf-8")
                    elif url.path == "/terminal.css":
                        self.send(200, css + "\n" + (ASSETS / "terminal.css").read_text(encoding="utf-8"), "text/css; charset=utf-8")
                    else:
                        self.send(200, script, "text/javascript; charset=utf-8")
                elif url.path == "/api/state":
                    raw_tf = query.get("tf", ["10"])[0]
                    tf = 5 if raw_tf == "5" else 15 if raw_tf == "15" else 10
                    self.send(200, runtime.chart(tf,
                        show_c_signals=query.get("show_c", ["0"])[0] == "1",
                        require_bias_alignment=query.get("bias", ["0"])[0] == "1",
                        force_refresh=True))
                elif url.path == "/api/health":
                    self.send(200, dict(app="btc-workspace", version=__version__, demo=runtime.demo))
                elif url.path == "/api/bootstrap":
                    self.send(200, dict(token=token, **runtime.system()))
                elif url.path == "/api/overview":
                    tf = int(query.get("tf", ["10"])[0])
                    self.send(200, runtime.overview(tf))
                elif url.path == "/api/paper":
                    self.send(200, runtime.paper())
                elif url.path == "/api/system":
                    self.send(200, runtime.system())
                elif url.path == "/api/library":
                    self.send(200, runtime.library.list())
                elif url.path == "/api/document":
                    entry, content = runtime.library.get(query.get("id", [""])[0])
                    fmt = entry["format"]
                    if query.get("download") == ["1"]:
                        self.send(200, content, "application/octet-stream", filename=entry["path"].name)
                    elif fmt == "html":
                        self.send(200, content, "text/html; charset=utf-8", sandbox=True)
                    else:
                        self.send(200, dict(title=entry["title"], format=fmt, content=content.decode("utf-8-sig")))
                elif url.path == "/api/paper/export":
                    self.send(200, runtime.export_orders(), "text/csv; charset=utf-8", filename="btc-workspace-paper-orders.csv")
                else:
                    self.send(404, {"error": "Page not found"})
            except (ValueError, KeyError) as exc:
                self.send(400, {"error": str(exc)})
            except Exception:
                LOG.exception("GET %s failed", url.path)
                self.send(503, {"error": "This view is temporarily unavailable. Please try again."})

        def do_POST(self):
            if not self.valid_host():
                self.send(403, {"error": "Local requests only"})
                return
            origin = self.headers.get("Origin")
            expected_origin = "http://" + self.headers["Host"]
            if (origin and origin != expected_origin) or not hmac.compare_digest(self.headers.get("X-Desk-Token", ""), token):
                self.send(403, {"error": "This page expired. Refresh the app and try again."})
                self.close_connection = True
                return
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Send a JSON request")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request size")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("Invalid request")
                path = urlsplit(self.path).path
                if path in ("/api/paper/buy", "/api/paper/sell"):
                    self.send(200, runtime.trade(path.rsplit("/", 1)[1], body))
                elif path == "/api/paper/deposit":
                    amount = body.get("amount")
                    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 1 <= amount <= 1_000_000:
                        raise ValueError("Enter a paper deposit between $1 and $1,000,000")
                    self.send(200, runtime.ledger.deposit(amount))
                elif path == "/api/shutdown":
                    self.send(200, {"ok": True, "message": "Workspace stopped. Your data is saved."})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                else:
                    self.send(404, {"error": "Action not found"})
            except (ValueError, TypeError, KeyError) as exc:
                self.send(400, {"error": str(exc)})
                self.close_connection = True
            except Exception:
                LOG.exception("Paper action failed")
                self.send(503, {"error": "The paper action could not complete. Check your portfolio before retrying."})

        def log_message(self, fmt, *args):
            LOG.debug(fmt, *args)

    return Handler


class DeskServer(ThreadingHTTPServer):
    daemon_threads = True
    # Bind exclusively on Windows: a second launcher must not steal a live port.
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
