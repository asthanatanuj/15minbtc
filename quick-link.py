"""Create a free temporary HTTPS link; preserve and verify the admin login."""
import hashlib
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPCookieProcessor, Request, urlopen

from btcdesk.paths import Paths, ROOT
from launch import python_command

LOCAL = 'http://127.0.0.1:8787'


def request(url, body=None, *, opener=None, headers=None):
    head = {'Content-Type':'application/json', 'User-Agent':'BTC-Workspace-Setup'} | (headers or {})
    req = Request(url, data=None if body is None else json.dumps(body).encode(), headers=head)
    try:
        response = (opener.open if opener else urlopen)(req, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, response.read(), response.headers


def data(url, body=None, **kwargs):
    status, content, _ = request(url, body, **kwargs)
    if status != 200:
        raise RuntimeError(f'Workspace request failed ({status}); no credentials are printed.')
    return json.loads(content)


def connector(state):
    tools = state / 'tools'
    tools.mkdir(exist_ok=True)
    binary = tools / 'cloudflared.exe'
    manifest = tools / 'cloudflared-release.json'
    if binary.exists() and manifest.exists():
        expected = json.loads(manifest.read_text(encoding='utf-8-sig'))['sha256']
        if hashlib.sha256(binary.read_bytes()).hexdigest() != expected:
            raise RuntimeError('The portable connector checksum changed. Refusing to run it.')
        return binary
    release = data('https://api.github.com/repos/cloudflare/cloudflared/releases/latest')
    asset = next(a for a in release['assets'] if a['name'] == 'cloudflared-windows-amd64.exe')
    digest = asset.get('digest') or ''
    if not digest.startswith('sha256:') or not asset['browser_download_url'].startswith('https://github.com/cloudflare/cloudflared/releases/'):
        raise RuntimeError('The official release has no usable checksum or download URL.')
    print('Downloading the official portable connector...', flush=True)
    with urlopen(asset['browser_download_url'], timeout=60) as response:
        payload = response.read()
    if hashlib.sha256(payload).hexdigest() != digest[7:]:
        raise RuntimeError('Connector checksum mismatch. Nothing has been executed.')
    binary.write_bytes(payload)
    manifest.write_text(json.dumps(dict(version=release['tag_name'], sha256=digest[7:])), encoding='utf-8')
    return binary


def main():
    for setting in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'POLARS_MAX_THREADS'):
        os.environ.setdefault(setting, '2')
    paths = Paths.discover()
    if data(LOCAL+'/api/health').get('app') != 'btc-workspace':
        raise RuntimeError('Start the live workspace with run.bat first.')
    if request(LOCAL+'/api/bootstrap')[0] != 401:
        raise RuntimeError('Refusing to publish a server without login protection.')
    password = (paths.state/'admin-login.txt').read_text().split('Password: ')[1].strip()
    login = dict(username='admin', password=password)
    local = build_opener(HTTPCookieProcessor(CookieJar()))
    data(LOCAL+'/api/login', login, opener=local)
    bootstrap = data(LOCAL+'/api/bootstrap', opener=local)
    if bootstrap.get('demo'):
        raise RuntimeError('Start the live workspace on port 8787 first.')
    interpreter = python_command()
    if not interpreter:
        raise RuntimeError('The workspace Python environment was not found.')
    binary = connector(paths.state)
    empty_config = paths.state/'quick-link-empty.yml'
    empty_config.write_text('{}\n', encoding='utf-8')
    stamp = str(time.time_ns())
    log = paths.state/f'cloudflare-{stamp}.log'
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    environment = {k:v for k,v in os.environ.items() if not k.startswith('TUNNEL_')}
    with log.open('wb') as output:
        tunnel = subprocess.Popen([str(binary), 'tunnel', '--config', str(empty_config),
            '--no-autoupdate', '--url', LOCAL, '--protocol', 'http2'],
            cwd=ROOT, env=environment, stdout=output, stderr=subprocess.STDOUT, creationflags=flags)
    try:
        print('Requesting a free Quick Tunnel address...', flush=True)
        deadline = time.monotonic()+75
        origin = None
        while time.monotonic() < deadline and tunnel.poll() is None:
            found = re.search(r'https://[a-z0-9-]+\.trycloudflare\.com\b', log.read_text(errors='replace'))
            if found:
                origin = found.group()
                break
            time.sleep(.3)
        if not origin:
            if 'status 429' in log.read_text(errors='replace'):
                raise RuntimeError('Cloudflare rejected tunnel creation with HTTP 429. Wait before retrying. The local app and admin credentials are unchanged.')
            raise RuntimeError(f'The tunnel did not start. See {log}')
        (paths.state/'remote-access.json').write_text(json.dumps(dict(origin=origin)), encoding='utf-8')
        print('Restarting only the consolidated app with its exact HTTPS origin...', flush=True)
        data(LOCAL+'/api/shutdown', {}, opener=local, headers={'X-Desk-Token':bootstrap['token']})
        deadline = time.monotonic()+25
        while time.monotonic() < deadline:
            try:
                request(LOCAL+'/api/health')
            except (OSError, URLError):
                break
            time.sleep(.3)
        else:
            raise RuntimeError('The workspace did not stop. No public verification was possible.')
        backend_env = dict(os.environ, BTC_DESK_PUBLIC_ORIGIN=origin)
        with (paths.state/'server.stdout.log').open('wb') as out, (paths.state/'server.stderr.log').open('wb') as err:
            subprocess.Popen([interpreter, '-m', 'btcdesk', '--no-browser', '--state-dir', str(paths.state),
                '--source-root', bootstrap['source']], cwd=ROOT, env=backend_env,
                stdout=out, stderr=err, creationflags=flags)
        print('Verifying the public login and protected APIs...', flush=True)
        deadline = time.monotonic()+90
        while time.monotonic() < deadline:
            try:
                if request(origin+'/api/bootstrap')[0] == 401:
                    break
            except (OSError, URLError):
                pass
            if tunnel.poll() is not None:
                raise RuntimeError('The tunnel stopped before verification.')
            time.sleep(2)
        else:
            raise RuntimeError('Public access did not become ready. The tunnel will be stopped.')
        public = build_opener(HTTPCookieProcessor(CookieJar()))
        status, _, headers = request(origin+'/api/login', login, opener=public, headers={'Origin':origin})
        if status != 200 or '; Secure' not in headers.get('Set-Cookie', ''):
            raise RuntimeError('Public HTTPS sign-in or its Secure cookie failed verification.')
        token = data(origin+'/api/bootstrap', opener=public)['token']
        chart = data(origin+'/api/state?tf=10', opener=public)
        if 'bars' not in chart or 'oracle' not in chart:
            raise RuntimeError('The authenticated terminal response is incomplete.')
        data(origin+'/api/logout', {}, opener=public, headers={'Origin':origin, 'X-Desk-Token':token})
        for route in ('bootstrap','overview','state','paper','library','system','paper/export','document?id=anything'):
            if request(origin+'/api/'+route, opener=public)[0] != 401:
                raise RuntimeError('A private endpoint did not reject a signed-out visitor.')
        record = dict(origin=origin, pid=tunnel.pid, log=str(log), verified=True)
        (paths.state/'quick-link.json').write_text(json.dumps(record, indent=2), encoding='utf-8')
        print('Verified: admin sign-in, Secure cookie, terminal data, sign-out, and anonymous API denial.', flush=True)
        print('PUBLIC_URL='+origin, flush=True)
        print('Keep this PC and connector running. The address changes when you create a new tunnel.', flush=True)
        return 0
    except BaseException:
        tunnel.terminate()
        tunnel.wait(timeout=10)
        raise


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print('Quick link setup stopped: '+str(exc), flush=True)
        raise SystemExit(1)
