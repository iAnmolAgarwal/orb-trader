"""REVIEW.md N1 regression: single-instance PID lockfile. A second live/paper
session must refuse to start (exit code 4) while one holds state/orb_trader.pid;
a stale lock from a dead process is reclaimed with a warning; clean shutdown
releases; a crash leaves the file but the next start reclaims it. Replays are
state-isolated and never take the lock (scope decision documented in pidlock.py).
"""

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pidlock import LOCK_FILENAME, AlreadyRunningError, PidLock

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _dead_pid() -> int:
    """A real pid that is guaranteed to be dead (the process already exited)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_second_instance_refused_while_first_holds_lock(tmp_path):
    first = PidLock(tmp_path)
    first.acquire()
    second = PidLock(tmp_path)
    with pytest.raises(AlreadyRunningError) as excinfo:
        second.acquire()
    assert excinfo.value.owner_pid == os.getpid()
    # the refused attempt must not have touched the holder's file
    assert (tmp_path / LOCK_FILENAME).read_text() == str(os.getpid())


def test_stale_lock_from_dead_pid_is_reclaimed_with_warning(tmp_path, caplog):
    (tmp_path / LOCK_FILENAME).write_text(str(_dead_pid()))
    lock = PidLock(tmp_path)
    with caplog.at_level(logging.WARNING, logger="orb.pidlock"):
        lock.acquire()
    assert any("reclaim" in r.message for r in caplog.records)
    assert (tmp_path / LOCK_FILENAME).read_text() == str(os.getpid())


def test_clean_shutdown_releases_the_lock(tmp_path):
    lock = PidLock(tmp_path)
    lock.acquire()
    lock.release()
    assert not (tmp_path / LOCK_FILENAME).exists()
    PidLock(tmp_path).acquire()      # immediately reacquirable, no warning path


def test_release_is_idempotent(tmp_path):
    lock = PidLock(tmp_path)
    lock.acquire()
    lock.release()
    lock.release()                   # second release must be a no-op


def test_crash_leaves_file_but_next_start_reclaims(tmp_path):
    # a crashed session: acquire in a child process that dies without release()
    code = (f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); "
            f"from pidlock import PidLock; PidLock({str(tmp_path)!r}).acquire()")
    child = subprocess.run([sys.executable, "-c", code])
    assert child.returncode == 0
    assert (tmp_path / LOCK_FILENAME).exists()   # the crash left it behind
    lock = PidLock(tmp_path)
    lock.acquire()                               # next start reclaims it
    assert (tmp_path / LOCK_FILENAME).read_text() == str(os.getpid())


def test_release_never_deletes_a_lock_we_no_longer_own(tmp_path):
    lock = PidLock(tmp_path)
    lock.acquire()
    # another process legitimately reclaimed our (stale-looking) lock
    (tmp_path / LOCK_FILENAME).write_text("99999999")
    lock.release()
    assert (tmp_path / LOCK_FILENAME).read_text() == "99999999"


def test_main_refuses_second_session_with_exit_code_4(tmp_path, monkeypatch):
    import main as main_mod
    monkeypatch.setattr(main_mod, "STATE_DIR", tmp_path)
    # pid 1 (launchd/init) is alive and never ours: a live foreign owner
    (tmp_path / LOCK_FILENAME).write_text("1")
    assert main_mod.main([]) == 4
    # refusing must not delete the live owner's lockfile
    assert (tmp_path / LOCK_FILENAME).read_text() == "1"
