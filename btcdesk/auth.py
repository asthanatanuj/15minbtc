"""Local administrator credentials and bounded, expiring browser sessions."""
import hashlib
import hmac
from http.cookies import SimpleCookie, CookieError
import json
import os
import secrets
import threading
import time
import subprocess


class Auth:
    def __init__(self, state):
        state.mkdir(parents=True, exist_ok=True)
        path = state / 'admin-auth.json'
        if not path.exists():
            password = secrets.token_hex(32)
            salt = secrets.token_hex(32)
            record = dict(username='admin', salt=salt, digest=self.digest(password, salt))
            # Exclusive creation prevents accidental credential replacement.
            with path.open('x', encoding='utf-8') as f:
                json.dump(record, f)
            credentials = state / 'admin-login.txt'
            with credentials.open('x', encoding='utf-8') as f:
                f.write('Username: admin\nPassword: ' + password + '\n')
            for item in (path, credentials):
                os.chmod(item, 0o600)
                if os.name == 'nt':
                    account = os.environ['USERDOMAIN'] + '\\' + os.environ['USERNAME']
                    subprocess.run(['icacls', str(item), '/inheritance:r', '/grant:r', account + ':(F)'],
                                   check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.record = json.loads(path.read_text(encoding='utf-8'))
        self.sessions = {}
        self.attempts = []
        self.lock = threading.RLock()

    @staticmethod
    def digest(password, salt):
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()

    def login(self, username, password):
        with self.lock:
            now = time.monotonic()
            self.attempts = [t for t in self.attempts if now-t < 300]
            if len(self.attempts) >= 10:
                return None, 429
            self.attempts.append(now)
            if not isinstance(password, str) or len(password) > 256:
                return None, 401
            valid = hmac.compare_digest(self.digest(password, self.record['salt']), self.record['digest'])
            if not valid or username != 'admin':
                return None, 401
            self.sessions = {k: v for k, v in self.sessions.items() if v['expires'] > now}
            if len(self.sessions) >= 32:
                self.sessions.pop(next(iter(self.sessions)))
            sid = secrets.token_urlsafe(48)
            self.sessions[sid] = dict(expires=now+43200, csrf=secrets.token_urlsafe(32))
            return sid, 200

    def session(self, cookie, name='desk_session'):
        try:
            parsed = SimpleCookie()
            parsed.load(cookie or '')
            sid = parsed[name].value if name in parsed else ''
        except CookieError:
            return None, None
        with self.lock:
            session = self.sessions.get(sid)
            if session and session['expires'] > time.monotonic():
                return sid, session
            self.sessions.pop(sid, None)
            return None, None

    def logout(self, sid):
        with self.lock:
            self.sessions.pop(sid, None)
