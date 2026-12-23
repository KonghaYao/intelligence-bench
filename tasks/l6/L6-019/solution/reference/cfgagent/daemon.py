import os
import shutil
import signal
import time
from pathlib import Path

from .bundle import natural_key, peek_version
from .reconciler import apply_package, recover_pending


_STOP = False


def _handle_signal(signum, frame):
    global _STOP
    _STOP = True


def _move_package(state_dir, package, bucket):
    dest_root = Path(state_dir) / bucket
    dest_root.mkdir(parents=True, exist_ok=True)
    target = dest_root / package.name
    idx = 1
    while os.path.lexists(str(target)):
        target = dest_root / (package.name + "-" + str(idx))
        idx += 1
    shutil.move(str(package), str(target))


def _list_packages(incoming):
    incoming = Path(incoming)
    if not incoming.exists():
        incoming.mkdir(parents=True, exist_ok=True)
    packages = []
    for p in incoming.iterdir():
        if p.is_dir() and not p.name.startswith("."):
            packages.append(p)
    packages.sort(
        key=lambda p: (
            natural_key(peek_version(p)),
            p.stat().st_mtime,
            p.name,
        )
    )
    return packages


def run_daemon(state_dir, active, incoming, healthcheck):
    global _STOP
    _STOP = False
    previous_term = signal.signal(signal.SIGTERM, _handle_signal)
    previous_int = signal.signal(signal.SIGINT, _handle_signal)
    state_dir = Path(state_dir)
    active = Path(active)
    incoming = Path(incoming)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        incoming.mkdir(parents=True, exist_ok=True)
        recover_pending(state_dir, active)
        poll = float(os.environ.get("CFGAGENT_POLL_INTERVAL", "0.2"))
        while not _STOP:
            packages = _list_packages(incoming)
            if not packages:
                time.sleep(poll)
                continue
            package = packages[0]
            rc, _ = apply_package(state_dir, active, package, healthcheck)
            if rc == 0:
                _move_package(state_dir, package, "processed")
            else:
                _move_package(state_dir, package, "rejected")
            if _STOP:
                break
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
