"""Locate existing recordings without writing to another checkout."""

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def recording_root(root: Path = ROOT) -> Path:
    """Prefer this checkout; a linked worktree can reuse the original recordings."""
    root = Path(root).resolve()
    if (root / "data/research.sqlite3").exists():
        return root
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"], cwd=root,
            capture_output=True, text=True, timeout=5, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        candidate = (root / common).resolve().parent
        if (candidate / "data").is_dir():
            return candidate
    except (OSError, subprocess.SubprocessError):
        pass
    return root


@dataclass(frozen=True)
class Paths:
    app: Path
    source: Path
    state: Path

    @classmethod
    def discover(cls, source=None, state=None):
        source = source or os.environ.get("BTC_DESK_SOURCE")
        state = state or os.environ.get("BTC_DESK_STATE")
        return cls(ROOT, Path(source).resolve() if source else recording_root(),
                   Path(state).resolve() if state else ROOT / "data/unified")
