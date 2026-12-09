"""Local administrator credentials and bounded, expiring browser sessions."""
import hashlib
import hmac
from http.cookies import SimpleCookie, CookieError
import json
import os
import secrets
import re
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
        self.path = path
        self.sessions = {}
        self.attempts = []
        self.lock = threading.RLock()

    @staticmethod
    def digest(password, salt):
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()

    def add_user(self, username, password):
        """Provision a shared-workspace login locally, never through the web API."""
        if not isinstance(username, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', username):
            raise ValueError('Use 1 to 64 letters, digits, underscores or hyphens for the username.')
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            raise ValueError('Enter a password of 1 to 256 characters.')
        with self.lock:
            record = json.loads(self.path.read_text(encoding='utf-8'))
            if username == record['username'] or username in record.get('users', {}):
                raise ValueError('This username already exists.')
            salt = secrets.token_hex(32)
            record.setdefault('users', {})[username] = dict(salt=salt, digest=self.digest(password, salt))
            temporary = self.path.with_name('auth-'+secrets.token_hex(12)+'.tmp')
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as output:
                    if os.name == 'nt':
                        account = os.environ['USERDOMAIN'] + '\\' + os.environ['USERNAME']
                        subprocess.run(['icacls', str(temporary), '/inheritance:r', '/grant:r', account+':(F)'],
                                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                    json.dump(record, output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
                self.record = record
            finally:
                temporary.unlink(missing_ok=True)

    def login(self, username, password):
        with self.lock:
            now = time.monotonic()
            self.attempts = [t for t in self.attempts if now-t < 300]
            if len(self.attempts) >= 10:
                return None, 429
            self.attempts.append(now)
            if not isinstance(password, str) or len(password) > 256:
                return None, 401
            account = self.record.get('users', {}).get(username) if isinstance(username, str) else None
            if username == self.record['username']:
                account = self.record
            known_user = account is not None
            account = account or self.record  # Unknown users still incur the password hash check.
            valid = hmac.compare_digest(self.digest(password, account['salt']), account['digest'])
            if not valid or not known_user:
                return None, 401
            self.sessions = {k: v for k, v in self.sessions.items() if v['expires'] > now}
            if len(self.sessions) >= 32:
                self.sessions.pop(next(iter(self.sessions)))
            sid = secrets.token_urlsafe(48)
            self.sessions[sid] = dict(username=username, expires=now+43200, csrf=secrets.token_urlsafe(32))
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


if __name__ == '__main__':
    import argparse
    import getpass
    from .paths import Paths
    parser = argparse.ArgumentParser(description='Add a local workspace login. Restart the workspace afterward.')
    parser.add_argument('--add-user', required=True, metavar='USERNAME')
    args = parser.parse_args()
    password = getpass.getpass('New account password: ')
    if password != getpass.getpass('Confirm password: '):
        parser.error('Passwords do not match.')
    try:
        Auth(Paths.discover().state).add_user(args.add_user, password)
    except ValueError as exc:
        parser.error(str(exc))
    print('Login created. Restart the workspace to load it. Existing accounts were preserved.')
