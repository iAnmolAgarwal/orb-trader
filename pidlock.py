"""Single-instance PID lockfile for live/paper sessions (REVIEW.md N1).

Scope: the lock guards the shared live `state/` directory — exactly one
process may manage orders against it at a time. Replay runs
(`scripts/replay.py`) are state-isolated by design (fresh temp state dir,
sim clock, no broker orders), so they deliberately do NOT take the lock and
stay runnable while a live/paper session holds it.

Acquisition is race-free: `os.open(O_CREAT | O_EXCL)` creates-or-fails
atomically — there is no check-then-create gap. A leftover file whose owner
pid is dead (crash) is reclaimed with a warning; a live owner raises
`AlreadyRunningError` (main.py maps it to exit code 4).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger("orb.pidlock")

LOCK_FILENAME = "orb_trader.pid"


class AlreadyRunningError(RuntimeError):
    """Another live/paper session owns the lockfile."""

    def __init__(self, path: Path, owner_pid: int) -> None:
        super().__init__(f"another ORB-Trader session (pid {owner_pid}) "
                         f"holds {path}")
        self.owner_pid = owner_pid


def _pid_alive(pid: int) -> bool:
    """Signal-0 liveness probe: ProcessLookupError means dead; PermissionError
    means the pid exists but belongs to another user — still alive."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_owner(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


class PidLock:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / LOCK_FILENAME
        self._owned_pid: int | None = None

    def acquire(self) -> None:
        pid = os.getpid()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # two passes: the second runs only after a stale lock was unlinked;
        # failing again means a concurrent starter won the re-create race
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                             0o644)
            except FileExistsError:
                owner = _read_owner(self.path)
                if owner is not None and _pid_alive(owner):
                    raise AlreadyRunningError(self.path, owner)
                logger.warning("stale lockfile %s (owner pid %s is gone) — "
                               "reclaiming", self.path, owner)
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w") as fh:
                fh.write(str(pid))
            self._owned_pid = pid
            return
        raise AlreadyRunningError(self.path, _read_owner(self.path) or -1)

    def release(self) -> None:
        """Idempotent. Never deletes a lockfile we no longer own — a later
        session may have legitimately reclaimed it after our pid went stale."""
        if self._owned_pid is None:
            return
        owner = _read_owner(self.path)
        if owner == self._owned_pid:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        elif owner is not None:
            logger.warning("not removing lockfile %s: owned by pid %s, not us "
                           "(%s)", self.path, owner, self._owned_pid)
        self._owned_pid = None
