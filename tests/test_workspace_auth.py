from pathlib import Path
from http.client import HTTPConnection
import json
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from btcdesk.auth import Auth
from btcdesk.server import DeskServer, make_handler


class AuthTests(unittest.TestCase):
    def test_extra_login_persists_without_replacing_admin_or_storing_plaintext(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            auth = Auth(root)
            original = dict(auth.record)
            admin_password = (root/'admin-login.txt').read_text().split('Password: ')[1].strip()
            auth.add_user('second-user', 'test-account-password')
            loaded = Auth(root)
            self.assertEqual(loaded.record['digest'], original['digest'])
            self.assertNotIn('test-account-password', (root/'admin-auth.json').read_text())
            self.assertEqual(loaded.login('admin', admin_password)[1], 200)
            sid, status = loaded.login('second-user', 'test-account-password')
            self.assertEqual(status, 200)
            self.assertEqual(loaded.session('desk_session='+sid)[1]['username'], 'second-user')
            self.assertEqual(loaded.login('unknown', admin_password)[1], 401)
            self.assertEqual(loaded.login('second-user', admin_password)[1], 401)
            with self.assertRaises(ValueError):
                loaded.add_user('admin', 'replacement')
            with self.assertRaises(ValueError):
                loaded.add_user('second-user', 'replacement')

    def test_password_hash_persistence_expiry_and_revocation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            auth = Auth(root)
            password = (root / 'admin-login.txt').read_text().split('Password: ')[1].strip()
            self.assertEqual(len(password), 64)
            int(password, 16)
            self.assertNotIn(password, (root / 'admin-auth.json').read_text())
            self.assertEqual(Auth(root).record, auth.record)
            self.assertEqual(auth.login('other', password), (None, 401))
            sid, status = auth.login('admin', password)
            self.assertEqual(status, 200)
            self.assertIsNotNone(auth.session('desk_session='+sid)[1])
            with patch('btcdesk.auth.time.monotonic', return_value=auth.sessions[sid]['expires']+1):
                self.assertIsNone(auth.session('desk_session='+sid)[1])
            sid, _ = auth.login('admin', password)
            auth.logout(sid)
            self.assertIsNone(auth.session('desk_session='+sid)[1])

    def test_failed_logins_are_globally_bounded_without_trusting_forwarded_ip(self):
        with tempfile.TemporaryDirectory() as directory:
            auth = Auth(Path(directory))
            for _ in range(10):
                self.assertEqual(auth.login('admin', 'wrong')[1], 401)
            self.assertEqual(auth.login('admin', 'wrong')[1], 429)
            with patch('btcdesk.auth.time.monotonic', return_value=auth.attempts[-1]+301):
                self.assertEqual(auth.login('admin', 'wrong')[1], 401)


class RemoteHTTPTests(unittest.TestCase):
    origin = 'https://test-device.test-tailnet.ts.net'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        runtime = SimpleNamespace(paths=SimpleNamespace(state=self.root), demo=True,
                                  system=lambda: {'demo': True})
        with patch.dict('os.environ', BTC_DESK_PUBLIC_ORIGIN=self.origin):
            handler = make_handler(runtime)
        self.server = DeskServer(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.password = (self.root / 'admin-login.txt').read_text().split('Password: ')[1].strip()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tmp.cleanup()

    def request(self, path, body=None, headers=None):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        head = {'Host':self.origin[8:], 'Content-Type':'application/json'} | (headers or {})
        conn.request('GET' if body is None else 'POST', path,
                     None if body is None else json.dumps(body), head)
        response = conn.getresponse()
        result = response.status, response.read(), dict(response.getheaders())
        conn.close()
        return result

    def test_public_host_still_requires_login_and_https_cookie(self):
        self.assertEqual(self.request('/api/bootstrap')[0], 401)
        status, _, headers = self.request('/api/login', {'username':'admin', 'password':self.password},
                                          {'Origin':self.origin})
        self.assertEqual(status, 200)
        self.assertIn('; Secure', headers['Set-Cookie'])
        self.assertIn('max-age=', headers['Strict-Transport-Security'])
        cookie = headers['Set-Cookie'].split(';')[0]
        status, body, _ = self.request('/api/bootstrap', headers={'Cookie':cookie})
        self.assertEqual(status, 200)
        token = json.loads(body)['token']
        self.assertEqual(self.request('/api/logout', {}, {'Cookie':cookie, 'Origin':self.origin,
                                                         'X-Desk-Token':token})[0], 200)
        self.assertEqual(self.request('/api/bootstrap', headers={'Cookie':cookie})[0], 401)

    def test_forwarded_headers_do_not_expand_host_or_origin_allowlist(self):
        self.assertEqual(self.request('/api/login', {}, {'Host':'evil.example',
            'X-Forwarded-Host':self.origin[8:], 'X-Forwarded-Proto':'https'})[0], 403)
        for origin in ('http://' + self.origin[8:], 'https://another.ts.net', 'null'):
            self.assertEqual(self.request('/api/login', {}, {'Origin':origin})[0], 403)
        self.assertEqual(self.request('/api/login', {}, {'Sec-Fetch-Site':'cross-site'})[0], 403)

    def test_remote_origin_file_survives_restarts_and_invalid_origin_fails_closed(self):
        runtime = SimpleNamespace(paths=SimpleNamespace(state=self.root))
        config = self.root / 'remote-access.json'
        config.write_text(json.dumps({'origin':self.origin}), encoding='utf-8-sig')
        with patch.dict('os.environ', BTC_DESK_PUBLIC_ORIGIN=''):
            self.assertTrue(make_handler(runtime))
        for origin in ('http://localhost:8787', 'https://evil.example', self.origin+'/path',
                       'https://@test.ts.net', self.origin+'?ignored=1',
                       'https://eviltrycloudflare.com', 'https://test.trycloudflare.com.evil.example'):
            with self.subTest(origin=origin), patch.dict('os.environ', BTC_DESK_PUBLIC_ORIGIN=origin):
                with self.assertRaises(ValueError):
                    make_handler(runtime)


class CloudflareHTTPTests(RemoteHTTPTests):
    origin = 'https://test-workspace.trycloudflare.com'
