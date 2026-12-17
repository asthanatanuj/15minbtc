import argparse
import json
import logging
import os
from pathlib import Path
import sys
import threading
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

from .paths import Paths


def main(argv=None):
    parser = argparse.ArgumentParser(description="BTC Workspace · unified local Bitcoin research & paper portfolio")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--source-root", type=Path, help="Read existing data/ and artifacts/ from this project folder")
    parser.add_argument("--state-dir", type=Path, help="Store this app's separate paper account and logs here")
    parser.add_argument("--demo", action="store_true", help="Explicit synthetic preview; no network or real recordings")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-background-research", action="store_true",
                        help="Run the live chart and strike calls while hourly/minute research recording is paused")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Choose a port between 1024 and 65535")
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "POLARS_MAX_THREADS"):
        os.environ.setdefault(name, "2")
    url = f"http://127.0.0.1:{args.port}"
    try:
        with urlopen(url + "/api/health", timeout=1) as response:
            health = json.load(response)
        if health.get("app") == "btc-workspace":
            if bool(health.get("demo")) != args.demo:
                print("This port is already running the other mode. Choose another --port.", file=sys.stderr)
                return 1
            if not args.no_browser:
                webbrowser.open(url)
            print("BTC Workspace is already running: " + url)
            return 0
    except (OSError, URLError, ValueError):
        pass
    paths = Paths.discover(args.source_root, args.state_dir)
    paths.state.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=paths.state / "app.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from .runtime import Runtime
    from .server import DeskServer, make_handler
    runtime = Runtime(paths, demo=args.demo, background_research=not args.no_background_research)
    try:
        server = DeskServer(("127.0.0.1", args.port), make_handler(runtime))
    except OSError as exc:
        runtime.close()
        print(f"Could not open port {args.port}: {exc}. Try --port {args.port+1}.", file=sys.stderr)
        return 1
    runtime.start()
    print(f"BTC Workspace {'(SYNTHETIC DEMO) ' if args.demo else ''}is ready: {url}", flush=True)
    print(f"Sign in as admin. Local credentials: {paths.state / 'admin-login.txt'}", flush=True)
    if not args.no_browser:
        threading.Timer(.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=.3)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
