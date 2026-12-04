"""Exclusive ownership with real Linux file locks and processes."""

import os
import select
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from pac.attempt import LauncherLock
from pac.sandbox import SandboxError

HOLD_LOCK = """
from pathlib import Path
import sys

from pac.attempt import LauncherLock

with LauncherLock(directory=Path(sys.argv[1])).acquire() as lock:
    print(lock.identity()[1], flush=True)
    sys.stdin.read()
"""


def test_another_process_is_refused_and_sigkill_releases_the_lock(tmp_path):
    lock = LauncherLock(directory=tmp_path)
    src = Path(__file__).resolve().parents[2] / "src"
    with subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(tmp_path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True,
                          env={**os.environ, "PYTHONPATH": str(src)}) as holder:
        try:
            assert select.select([holder.stdout], [], [], 10)[0], "lock holder did not start"
            old_instance = holder.stdout.readline().strip()
            assert old_instance and lock.path.read_text().strip() == old_instance
            inode = lock.path.stat().st_ino
            with pytest.raises(SandboxError, match="is already held"), lock.acquire():
                pytest.fail("a second launcher acquired the same lock")
            assert lock.path.read_text().strip() == old_instance
        finally:
            holder.kill()
            assert holder.wait(timeout=10) == -signal.SIGKILL

    with lock.acquire():
        assert lock.identity()[1] != old_instance
        assert lock.path.stat().st_ino == inode


def test_exec_child_does_not_keep_the_lock(tmp_path):
    lock = LauncherLock(directory=tmp_path)
    with lock.acquire():
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                 stdin=subprocess.PIPE, close_fds=False)
    try:
        assert child.poll() is None
        with lock.acquire():
            assert child.poll() is None
    finally:
        child.stdin.close()
        child.wait(timeout=10)


def test_clean_restart_preserves_the_lock_file_and_renews_the_instance(tmp_path):
    lock = LauncherLock(directory=tmp_path)
    with lock.acquire():
        instance = lock.identity()[1]
        inode = lock.path.stat().st_ino
        assert lock.path.read_text() == instance + "\n"

    with LauncherLock(directory=tmp_path).acquire() as restarted:
        restarted_instance = restarted.identity()[1]
        assert restarted.path.stat().st_ino == inode
        assert restarted_instance != instance
        assert restarted.path.read_text() == restarted_instance + "\n"
