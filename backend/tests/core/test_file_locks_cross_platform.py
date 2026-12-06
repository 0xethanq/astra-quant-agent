"""Cross-platform locking tests for astra_backend.file_locks and scripts.local_lock."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from astra_backend.file_locks import (
    NonBlockingFileLock,
    file_lock,
    is_file_locked,
    lock_is_held,
    try_file_lock,
)
from scripts.local_lock import local_file_lock, lock_is_held as local_lock_is_held


class CrossPlatformFileLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_file_lock_and_local_lock_reentrancy(self):
        target = self.root / "state.json"
        self.assertFalse(lock_is_held(target))
        with file_lock(target):
            self.assertTrue(lock_is_held(target))
            with file_lock(target):
                self.assertTrue(lock_is_held(target))
            self.assertTrue(lock_is_held(target))
        self.assertFalse(lock_is_held(target))

        local_target = self.root / "pool.json"
        self.assertFalse(local_lock_is_held(local_target))
        with local_file_lock(local_target):
            self.assertTrue(local_lock_is_held(local_target))
            with local_file_lock(local_target):
                self.assertTrue(local_lock_is_held(local_target))
            self.assertTrue(local_lock_is_held(local_target))
        self.assertFalse(local_lock_is_held(local_target))

    def test_non_blocking_lock_allows_concurrent_pid_read(self):
        lock_file = self.root / "worker.lock"
        with try_file_lock(lock_file) as lock:
            self.assertIsNotNone(lock)
            lock.write_text("987654\n")
            self.assertEqual(lock_file.read_text(encoding="utf-8").strip(), "987654")
            self.assertTrue(is_file_locked(lock_file))
            with try_file_lock(lock_file) as contended:
                self.assertIsNone(contended)
        self.assertFalse(is_file_locked(lock_file))

        second = NonBlockingFileLock(lock_file)
        self.assertTrue(second.try_acquire())
        second.release()

    def test_subprocess_contention_across_processes(self):
        lock_file = self.root / "daemon.lock"
        backend_dir = str(Path(__file__).resolve().parents[2])
        script = (
            "import sys, time; "
            f"sys.path.insert(0, {backend_dir!r}); "
            "from astra_backend.file_locks import NonBlockingFileLock; "
            f"lk = NonBlockingFileLock({str(lock_file)!r}); "
            "ok = lk.try_acquire(); "
            "lk.write_text('child\\n') if ok else None; "
            "print('LOCKED' if ok else 'FAIL', flush=True); "
            "time.sleep(5)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = proc.stdout.readline().strip()
            if line != "LOCKED":
                self.fail(f"child failed: {line!r} stderr={proc.stderr.read()}")
            self.assertEqual(lock_file.read_text(encoding="utf-8").strip(), "child")
            self.assertTrue(is_file_locked(lock_file))
            probe = NonBlockingFileLock(lock_file)
            self.assertFalse(probe.try_acquire())
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        # Wait briefly on OS handle teardown
        for _ in range(10):
            if not is_file_locked(lock_file):
                break
            time.sleep(0.05)
        self.assertFalse(is_file_locked(lock_file))


if __name__ == "__main__":
    unittest.main()
