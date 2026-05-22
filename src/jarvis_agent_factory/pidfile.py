"""Pidfile management for the dispatcher process.

The factory CLI reads this file to discover the dispatcher PID and send it
SIGHUP. We write on startup and unlink on shutdown.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path


def default_path() -> Path:
    data_dir = Path(os.environ.get("JAF_DATA_DIR", "./state"))
    return data_dir / "jaf.pid"


def write(path: Path | None = None) -> Path:
    p = path or default_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(os.getpid()))
    return p


def read(path: Path | None = None) -> int | None:
    p = path or default_path()
    try:
        return int(p.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def unlink(path: Path | None = None) -> None:
    p = path or default_path()
    try:
        p.unlink()
    except FileNotFoundError:
        pass


def is_running(pid: int) -> bool:
    """Best-effort liveness check via signal 0."""
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True
