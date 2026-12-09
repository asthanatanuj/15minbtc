# Remote access without a hosting subscription

## Free temporary link without a Windows service

When Tailscale installation is unavailable, start the live workspace and run
`quick-link.bat`. This runs Cloudflare's portable connector as the current user;
it does not install a service, request elevation, create a cloud account, or
select a paid plan. It downloads the official Windows executable and verifies
the SHA-256 digest published with its GitHub release.

The helper keeps the existing admin credentials, configures only the exact
generated HTTPS hostname, restarts only the consolidated app, and verifies
public sign-in, the Secure session cookie, terminal data, sign-out, and denial
of anonymous data API requests. A failed verification stops its connector.
The app still listens only on loopback. The other local apps are not published.

The verified address and connector PID are saved in the Git-ignored
`data/unified/quick-link.json`; connector logs and its executable also stay
under `data/unified/`. Keep the PC, app, and connector running. A new Quick
Tunnel gets a different address. Only the newly configured hostname is accepted
by the app; older links do not remain authorized hostnames.

Quick Tunnels are intended for testing, have no uptime guarantee, allow up to
200 simultaneous requests, and do not support SSE. This app uses ordinary HTTP
polling, not SSE. Cloudflare may also reject tunnel provisioning temporarily
with HTTP 429; retry later rather than repeatedly creating tunnels. This route
does not change the market provider calls or their limits described below.

Reference: [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).

## Tailscale option

Use **Tailscale Personal + Funnel** for a public HTTPS address protected by the
workspace's admin login. Your PC remains the server: it must be powered on,
awake, connected to the internet, and running the app and original collectors.
Remote viewers do not need Tailscale installed. No domain purchase is required.

Turning this PC off is possible only after moving the backend, recordings,
models, and collectors to another always-on host. A static frontend deployment
alone will not keep market data collection running.

## Why this route

Checked against vendor documentation on December 8, 2026:

| Option | Free offering and practical fit |
| --- | --- |
| Tailscale Personal + Funnel | Personal is $0, with up to six users and unlimited user devices. Funnel is available on all plans and provides public HTTPS. It has non-configurable bandwidth limits. The existing Windows app, SQLite files, models, and feed processes stay on this PC. There is no per-dashboard-request hosting meter. |
| Vercel Hobby | Includes 1 million function invocations, 1 million CDN requests, 100 GB fast data transfer, 4 active CPU hours, and 360 GB-hours of provisioned memory per month. The current polling can exceed the request allowance for one continuously visible dashboard. |
| Vercel Daemons | Now supports continuous background processes on Hobby, within its compute quotas. It still consumes provisioned memory while waiting, and its beta storage is ephemeral, with no persistent storage support. The existing SQLite recordings and state therefore need a separate durable storage design. A hypothetical 1 GB process running for 30 days alone uses 720 GB-hours. |

Vercel can be a future migration project, but it is not a free, unchanged home
for this complete application. Tailscale avoids that migration and its extra
services. Existing electricity, internet usage, and any ISP data caps still apply.

Sources: [Tailscale pricing](https://tailscale.com/pricing),
[Funnel requirements and limits](https://tailscale.com/docs/features/tailscale-funnel),
[Vercel Hobby quotas](https://vercel.com/docs/plans/hobby),
[Vercel Daemons](https://vercel.com/docs/daemons).

## API traffic and bandwidth

The app does not call a paid AI service or require a new paid market-data
subscription for remote access. Tailscale tunnels the same backend; opening
another browser does not launch another set of collectors.

| Traffic | Current behavior |
| --- | --- |
| Browser → workspace | Overview refreshes every 2 seconds while the browser tab is visible. The terminal iframe polls every 1.5 seconds. The paper view adds a request every 2 seconds. |
| Approximate browser requests | A continuously visible session with overview and terminal polling makes about 100,800 requests/day, or 3,024,000 over 30 days, before paper polling, actions, and static assets. These are workspace requests, not one-for-one exchange API calls. Background browser throttling can lower this. |
| Spot chart | Reads the original SQLite recording. If that recording is over 15 seconds behind, its shared Coinbase REST fallback is throttled to at most one attempt every 2 seconds per process. |
| Contract quotes | One shared background feed per running app process. Without WebSocket credentials, the existing feed polls REST at roughly 300 ms plus response time, and refreshes contract metadata around every 2 seconds. |
| Forecasts | Reuses current original forecast receipts when available. Otherwise fills missing candle context and runs the frozen model locally. The hourly advisor retries on a 60-second loop. These run independently of viewer count. |
| Other original apps | Standalone chart, desktop collector, shadow recorder, and hourly recorder can maintain separate provider connections. Their combined traffic shares this PC's public IP. Keeping them open is separate from publishing the consolidated app. |

Provider limits still apply. Coinbase documents 10 public REST requests/second
per IP, with bursts up to 15. Kalshi applies separate unauthenticated limits and
requires backoff on HTTP 429; authenticated account tiers do not establish the
limit for this app's anonymous public calls. Moving the UI behind Tailscale does
not bypass either provider's limits. No exchange credentials are copied to the
public-facing checkout by remote setup.

The server negotiates gzip for large responses without dropping any chart
fields or changing indicators. For scale, a local sample before compression was
about 78 KB for overview and 75 KB for terminal state: roughly 230 GB/month if
one viewer kept both polls continuously active and responses stayed that size.
The compressed sample was around 26 KB and 24 KB respectively, or about
75 GB/month under those same continuous-viewing assumptions. Actual traffic depends on data, activity, and browser
behavior. Close unused browser tabs to reduce traffic. Original collectors
continue independently when browser tabs are closed.

Sources: [Coinbase limits](https://docs.cdp.coinbase.com/exchange/rest-api/rate-limits),
[Kalshi limits](https://docs.kalshi.com/getting_started/rate_limits).

## Set up the public address

1. Start the updated workspace with `run.bat`. Confirm that opening
   <http://127.0.0.1:8787> asks you to sign in.
2. Install [Tailscale for Windows](https://tailscale.com/download/windows).
   Complete the Windows administrator approval yourself, then sign into
   Tailscale's free **Personal** plan.
3. Double-click `setup-remote.bat`. It configures only the consolidated app on
   loopback port 8787, safely restarts that app, then enables Tailscale Funnel.
   Complete Tailscale's HTTPS/Funnel approval if it presents a link, and rerun
   setup afterward if requested. This does not publish a folder or other ports.
4. Open the `https://…ts.net` address printed by Tailscale and sign in as `admin`.
   Test it from a phone on cellular data to confirm access outside your home.

The script refuses to publish a running server that allows anonymous access to
private data, and checks the configured hostname before starting the proxy.
It also refuses existing unrelated Tailscale Serve routes, because making a
listener public could otherwise expose their private paths along with this app.
It does not stop the original data collectors. It does not change your power
settings or select a paid plan. A cancelled Windows installer means Tailscale
is not installed and the public connection is not ready.

To keep access private to your own Tailscale-connected devices instead, run
`./remote-access.ps1 -Private` in PowerShell after signing in.

## Login and local files

The username is **admin**. The first launch generates a cryptographically random
64-character hexadecimal password (256 bits). Find your generated login in
`data/unified/admin-login.txt`, or the selected `BTC_DESK_STATE` directory.
Save it in your password manager. This file is a local recovery copy, contains
the password in plaintext, and is restricted to the current Windows user; on
POSIX it has mode 0600. Both it and the salted scrypt hash in `admin-auth.json`
are excluded from Git and cannot be downloaded through the website.

Sign in is required for the dashboard, terminal, private assets, reports,
downloads, and data/action APIs. The minimal health endpoint and login assets
are public. Sessions expire after 12 hours or a server restart. Sign out revokes
the session. Cookies are HttpOnly, SameSite=Strict, and Secure on the configured
HTTPS address; action tokens are tied to individual sessions. Live and preview
use separate cookies so signing into one does not replace the other.

Ten sign-in attempts within five minutes temporarily throttle further attempts
across the server. This intentionally does not trust spoofable forwarded IP
headers. HTTP clients have timeouts and a bounded number of request threads.
This is a personal workspace, not a multi-user account or public SaaS system.

The exact allowed Tailscale HTTPS origin is saved in
`data/unified/remote-access.json`. Arbitrary Host/Origin and forwarded headers
cannot expand it. `BTC_DESK_PUBLIC_ORIGIN` can override that setting. If your
Tailscale machine DNS name changes, rerun setup.

## Stop or resume remote access

In PowerShell, stop just the public proxy with:

```powershell
& "$env:ProgramFiles\Tailscale\tailscale.exe" funnel --https=443 off
```

Funnel's `--bg` configuration persists across Tailscale restarts. The workspace
and collectors must also be running: after a Windows reboot, launch them again.
There is no cloud copy running while this PC is off, asleep, or disconnected.
