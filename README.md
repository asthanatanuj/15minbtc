# BTC Workspace

One local app for the BTC15 research platform, live chart terminal, paper portfolio, contract resale outlook, and BTC1H advisor.

**Start:** double-click `run.bat`, then use the browser at http://127.0.0.1:8787.

**Sign in:** username `admin`. The first launch generates a random 64-character hexadecimal password in the Git-ignored, user-restricted `data/unified/admin-login.txt` file. The dashboard, terminal, reports, and APIs require a session; use **Sign out** when finished.

**Access from anywhere:** use the free Tailscale Personal plan and double-click `setup-remote.bat` after installing Tailscale and signing in. This creates a public HTTPS route to the login-protected workspace. This PC must stay on and awake. Read [remote setup, costs, and API usage](REMOTE_ACCESS.md) before enabling it.

**Temporary link without installing a service:** with the live app running, use `quick-link.bat` for a free Cloudflare Quick Tunnel. It preserves and verifies admin login. The link changes each time a new tunnel is created; availability is not guaranteed. Your PC must stay on.

**Offline preview:** double-click `preview.bat` for the explicitly synthetic version on port 8788.

**New installation:** install Python 3.11+ and run `setup.bat`. Live market prices and paper trading require no trained model. Existing linked worktrees automatically reuse the original recordings, models, and Python environment.

The app provides a responsive dashboard, 5/10/15-second candlestick charts, supply/demand overlays, confirmed chart signals, current minute forecasts, hourly strike comparisons, contract resale estimates, a persistent manual paper account with fees and CSV export, a searchable research library, feed status, light/dark themes, and contextual help.

Read [the app guide](APP_GUIDE.md) for setup, data locations, model requirements, and the original research commands. [The original platform documentation](LEGACY_README.md) is preserved in full.

## Run from a terminal

```powershell
python -m btcdesk
python -m btcdesk --source-root C:\path\to\existing-project
python -m btcdesk --demo --port 8788
python main.py app --no-browser
```

The server binds to `127.0.0.1`. Keep the server window open; Ctrl+C stops it. Source recordings are read-only. New paper trades, independent forecast receipts, hourly context, and logs live under `data/unified/`. Real orders are never submitted. Current original collectors can keep running.

## Development checks

```powershell
python -m unittest discover -s tests
node --check btcdesk/web/app.js
npm install
npm test
```

Archive reconstruction tests also need `pip install -r requirements-research.txt`, or the existing source checkout's isolated Polars runtime. A linked checkout can reuse cached JavaScript test dependencies by setting `BTC_DESK_SOURCE` to the original project folder before `node --test tests/handoff.test.cjs`.

The three original branches are preserved. This branch merges the newer BTC15 desk and BTC1H histories and includes copies of the original uncommitted pressure-research tools. See the branch inventory in [the guide](APP_GUIDE.md#branch-preservation).
