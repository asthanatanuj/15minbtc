"""Windows double-click bootstrap. Reuse a local or original checkout's Python."""

import argparse
from pathlib import Path
import subprocess
import sys

from btcdesk.paths import ROOT, recording_root


def python_command():
    source = recording_root()
    candidates = [ROOT / ".venv/Scripts/python.exe", source / ".venv/Scripts/python.exe", Path(sys.executable)]
    for path in dict.fromkeys(candidates):
        if not path.is_file():
            continue
        result = subprocess.run([str(path), "-c", "import sys; assert sys.version_info >= (3,11); import numpy, requests, scipy, sklearn, cryptography, websocket, joblib"],
            capture_output=True, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if result.returncode == 0:
            return str(path)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-background-research", action="store_true")
    args = parser.parse_args()
    interpreter = python_command()
    if not interpreter:
        print("Python 3.11+ with the app dependencies was not found. Run setup.bat, then run.bat.")
        return 1
    command = [interpreter]
    working = ROOT
    if args.legacy:
        working = recording_root()
        command += [str(working / "main.py"), "dashboard"]
    else:
        command += ["-m", "btcdesk", "--port", str(args.port)]
        if args.demo:
            command.append("--demo")
        if args.no_background_research:
            command.append("--no-background-research")
    try:
        return subprocess.call(command, cwd=working)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
