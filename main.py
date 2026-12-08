"""Start the unified workspace; all original BTC15 commands remain available."""

import sys


def main():
    if len(sys.argv) == 1 or sys.argv[1] == "app":
        from btcdesk.__main__ import main as app_main
        return app_main(sys.argv[2:] if len(sys.argv) > 1 else [])
    from btc15.cli import main as legacy_main
    return legacy_main()

if __name__ == "__main__":
    raise SystemExit(main())
