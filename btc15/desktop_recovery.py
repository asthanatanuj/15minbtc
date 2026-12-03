"""Launch and recover the local desktop collector within the signed-in session."""
from contextlib import contextmanager
import errno
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def collector_slot(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as lock:
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            yield True


def supervise(launch, *, automatic, sleep=time.sleep, clock=time.monotonic):
    failures = 0
    while True:
        started = clock()
        code = launch(automatic or failures > 0)
        if code == 0:
            return 0
        if clock() - started >= 600:
            failures = 0
        if failures >= 4:
            logging.error('Recovery stopped after repeated startup failures (exit %s)', code)
            return code
        delay = 10 * 2**failures
        logging.warning('Dashboard exited %s; retrying in %ss', code, delay)
        failures += 1
        sleep(delay)


def main():
    logdir = ROOT / 'data/logs'
    logdir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(logdir / 'desktop-recovery.log', maxBytes=200_000, backupCount=1)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    def launch(research_only):
        command = [sys.executable, str(ROOT / 'main.py'), 'dashboard']
        if research_only:
            command.append('--research-only')
        return subprocess.run(command, cwd=ROOT, check=False).returncode

    logging.info('Desktop launcher started (%s)', 'sign-in' if '--startup' in sys.argv else 'manual')
    return supervise(launch, automatic='--startup' in sys.argv)


if __name__ == '__main__':
    raise SystemExit(main())
