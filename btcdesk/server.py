"""Dependency-free, loopback-only HTTP boundary for the unified app."""

import hmac
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import socket
import threading
from urllib.parse import parse_qs, urlsplit

from . import __version__

ASSETS = Path(__file__).parent / "web"
LOG = logging.getLogger(__name__)


def accepts_gzip(value):
    for item in value.lower().split(','):
        encoding, *parameters = item.strip().split(';')
        if encoding != 'gzip':
            continue
        quality = next((p.split('=', 1)[1].strip() for p in parameters if p.strip().startswith('q=')), '1')
        try:
            return 0 < float(quality) <= 1
        except ValueError:
            return False
    return False


def make_handler(runtime):
    from .auth import Auth
    auth = Auth(runtime.paths.state)
    public_origin = os.environ.get('BTC_DESK_PUBLIC_ORIGIN', '').rstrip('/')
    remote_config = runtime.paths.state / 'remote-access.json'
    if not public_origin and remote_config.exists():
        public_origin = json.loads(remote_config.read_text(encoding='utf-8-sig')).get('origin', '').rstrip('/')
    remote = urlsplit(public_origin)
    if public_origin and (remote.scheme != 'https' or remote.username is not None or
                          not (remote.hostname or '').endswith(('.ts.net', '.trycloudflare.com')) or
                          remote.port not in (None, 443, 8443, 10000) or
                          public_origin != 'https://' + remote.netloc):
        raise ValueError('BTC_DESK_PUBLIC_ORIGIN must be the exact HTTPS Tailscale or Quick Tunnel origin')

    class Handler(BaseHTTPRequestHandler):
        server_version = "BTCWorkspace/" + __version__
        protocol_version = "HTTP/1.1"

        def send(self, status, payload, mime="application/json; charset=utf-8", *, filename=None, sandbox=False):
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload, allow_nan=False).encode()
            elif isinstance(payload, str):
                payload = payload.encode("utf-8")
            compressed = len(payload) >= 1024 and accepts_gzip(self.headers.get('Accept-Encoding', ''))
            if compressed:
                payload = gzip.compress(payload, compresslevel=4, mtime=0)
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header('Vary', 'Accept-Encoding')
            if compressed:
                self.send_header('Content-Encoding', 'gzip')
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header('Connection', 'close')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if public_origin and self.origin() == public_origin:
                self.send_header('Strict-Transport-Security', 'max-age=31536000')
            if getattr(self, 'cookie_header', None):
                self.send_header('Set-Cookie', self.cookie_header)
                self.cookie_header = None
            if getattr(self, 'redirect', None):
                self.send_header('Location', self.redirect)
                self.redirect = None
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:" if sandbox else
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'")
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
            return host in (f"127.0.0.1:{port}", f"localhost:{port}") or bool(public_origin and host == urlsplit(public_origin).netloc)

        def origin(self):
            host = self.headers.get('Host', '')
            return public_origin if public_origin and host == urlsplit(public_origin).netloc else 'http://' + host

        def require_session(self, path):
            sid, session = auth.session(self.headers.get('Cookie'), self.cookie_name())
            self.sid, self.session = sid, session
            if session:
                return True
            self.close_connection = True
            if path.startswith('/api/'):
                self.send(401, {'error': 'Please sign in again.'})
            else:
                self.redirect = '/login'
                self.send(303, '', 'text/plain')
            return False

        def cookie_name(self):
            # Browser cookies ignore ports: isolate live and synthetic preview.
            return 'desk_session_' + str(self.server.server_port)

        def do_GET(self):
            if not self.valid_host():
                self.send(403, {"error": "Use the configured workspace address."})
                return
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path in ('/login', '/login.js', '/login.css'):
                name = 'login.html' if url.path == '/login' else url.path[1:]
                mime = 'text/html' if name.endswith('.html') else 'text/javascript' if name.endswith('.js') else 'text/css'
                self.send(200, (ASSETS / name).read_bytes(), mime + '; charset=utf-8')
                return
            if url.path != '/api/health' and not self.require_session(url.path):
                return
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
                    self.send(200, dict(token=self.session['csrf'], **runtime.system()))
                elif url.path == "/api/overview":
                    tf = int(query.get("tf", ["10"])[0])
                    self.send(200, runtime.overview(tf))
                elif url.path == "/api/paper":
                    self.send(200, runtime.paper())
                elif url.path == "/api/models":
                    self.send(200, runtime.models())
                elif url.path == "/api/pnl":
                    self.send(200, runtime.pnl())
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
            # Never reuse a connection carrying an action or rejected body.
            self.close_connection = True
            if not self.valid_host():
                self.send(403, {"error": "Use the configured workspace address."})
                return
            origin = self.headers.get("Origin")
            expected_origin = self.origin()
            path = urlsplit(self.path).path
            if path != '/api/login' and not self.require_session(path):
                return
            invalid_origin = origin is not None and origin != expected_origin
            invalid_token = path != '/api/login' and not hmac.compare_digest(
                self.headers.get('X-Desk-Token', '').encode('utf-8'), self.session['csrf'].encode('ascii'))
            cross_site_login = path == '/api/login' and self.headers.get('Sec-Fetch-Site') == 'cross-site'
            if invalid_origin or invalid_token or cross_site_login:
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
                if path == '/api/login':
                    sid, status = auth.login(body.get('username'), body.get('password'))
                    if sid:
                        old_sid, _ = auth.session(self.headers.get('Cookie'), self.cookie_name())
                        auth.logout(old_sid)
                        secure = '; Secure' if expected_origin.startswith('https:') else ''
                        self.cookie_header = self.cookie_name() + '=' + sid + '; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200' + secure
                        self.send(200, {'ok': True})
                    else:
                        self.send(status, {'error': 'Too many sign-in attempts. Try again in five minutes.' if status == 429 else 'Incorrect username or password.'})
                elif path == '/api/logout':
                    auth.logout(self.sid)
                    secure = '; Secure' if expected_origin.startswith('https:') else ''
                    self.cookie_header = self.cookie_name() + '=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0' + secure
                    self.send(200, {'ok': True})
                elif path in ("/api/paper/buy", "/api/paper/sell"):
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

    def __init__(self, *args, **kwargs):
        self.request_slots = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(15)
        return request, address

    def process_request(self, request, client_address):
        # Bound slow clients and password checks on a public reverse proxy.
        if not self.request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
