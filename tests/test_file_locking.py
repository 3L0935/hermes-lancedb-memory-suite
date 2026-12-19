"""The writer lock on platforms without fcntl (Windows).

CI runs on Linux, so the msvcrt branch is driven through a fake that keeps the
semantics the code relies on: msvcrt.locking() locks a byte range starting at
the descriptor's current offset, a range held through another handle fails
with EACCES, and nothing else is retried.
"""

import errno
import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from plugin import store
from plugin.store import LanceDBStore
from server import maintenance


ROOT = Path(__file__).resolve().parents[1]


class FakeMsvcrt:
    """Byte-range locks keyed by (inode, offset), owned by a descriptor."""

    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self):
        self._held: dict[tuple[int, int], int] = {}
        self._guard = threading.Lock()
        self.fail_with: int | None = None

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        if self.fail_with is not None:
            raise OSError(self.fail_with, os.strerror(self.fail_with))
        key = (os.fstat(fd).st_ino, os.lseek(fd, 0, os.SEEK_CUR))
        with self._guard:
            owner = self._held.get(key)
            if mode == self.LK_UNLCK:
                if owner != fd:
                    raise OSError(errno.EACCES, "range not locked by this handle")
                del self._held[key]
                return
            if owner is not None and owner != fd:
                raise OSError(errno.EACCES, "range locked by another handle")
            self._held[key] = fd


def windows_branch(fake: FakeMsvcrt):
    """Run the store and maintenance helpers as they run without fcntl."""
    return (
        patch.object(store, "fcntl", None),
        patch.object(store, "msvcrt", fake, create=True),
        patch.object(maintenance, "fcntl", None),
        patch.object(maintenance, "msvcrt", fake, create=True),
    )


class WindowsLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lock_path = Path(self.tmp.name) / ".write.lock"
        self.fake = FakeMsvcrt()
        for patcher in windows_branch(self.fake):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def open_lock(self):
        handle = self.lock_path.open("a+")
        self.addCleanup(handle.close)
        return handle

    def test_modules_import_without_fcntl(self):
        fake = FakeMsvcrt()
        with patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
            for name, path in (
                ("plugin._store_without_fcntl", ROOT / "plugin" / "store.py"),
                ("_maintenance_without_fcntl", ROOT / "server" / "maintenance.py"),
            ):
                spec = importlib.util.spec_from_file_location(name, path)
                assert spec is not None and spec.loader is not None
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self.assertIsNone(module.fcntl)
                self.assertIs(fake, module.msvcrt)

    def test_maintenance_sees_the_store_writer_lock_as_busy(self):
        writer, compactor = self.open_lock(), self.open_lock()
        store._lock_file_exclusive(writer)
        with self.assertRaises(BlockingIOError):
            maintenance._try_lock_file_exclusive(compactor)
        store._unlock_file(writer)

        maintenance._try_lock_file_exclusive(compactor)
        maintenance._unlock_file(compactor)

    def test_lock_is_taken_at_byte_zero_whatever_the_handle_offset(self):
        writer, compactor = self.open_lock(), self.open_lock()
        writer.write("x" * 16)
        writer.flush()
        store._lock_file_exclusive(writer)
        compactor.seek(8)
        with self.assertRaises(BlockingIOError):
            maintenance._try_lock_file_exclusive(compactor)
        store._unlock_file(writer)

    def test_store_writer_waits_for_maintenance_instead_of_giving_up(self):
        compactor, writer = self.open_lock(), self.open_lock()
        maintenance._try_lock_file_exclusive(compactor)
        acquired = threading.Event()

        def take_writer_lock():
            store._lock_file_exclusive(writer)
            acquired.set()

        thread = threading.Thread(target=take_writer_lock, daemon=True)
        thread.start()
        time.sleep(0.2)
        self.assertFalse(acquired.is_set(), "writer must block while maintenance holds the lock")
        maintenance._unlock_file(compactor)
        self.assertTrue(acquired.wait(2), "writer must get the lock once it is released")
        thread.join(2)
        store._unlock_file(writer)

    def test_unrelated_os_errors_surface_instead_of_looping(self):
        handle = self.open_lock()
        self.fake.fail_with = errno.EBADF
        with self.assertRaises(OSError) as raised:
            store._lock_file_exclusive(handle)
        self.assertEqual(errno.EBADF, raised.exception.errno)
        with self.assertRaises(OSError) as raised:
            maintenance._try_lock_file_exclusive(handle)
        self.assertNotIsInstance(raised.exception, BlockingIOError)


class WriteBatchLockReleaseTests(unittest.TestCase):
    def test_failed_refresh_releases_the_writer_lock(self):
        # On POSIX, closing the descriptor drops a flock, so a missing unlock is
        # invisible there. msvcrt wants an explicit unlock before close, which the
        # fake records: a range still held after the failure is a leaked lock.
        fake = FakeMsvcrt()
        patchers = windows_branch(fake)
        with tempfile.TemporaryDirectory() as tmp:
            for patcher in patchers:
                patcher.start()
            try:
                writer = LanceDBStore(Path(tmp) / "lancedb")
                with patch.object(writer, "_fresh", side_effect=RuntimeError("refresh failed")):
                    with self.assertRaises(RuntimeError):
                        with writer.write_batch():
                            self.fail("the batch body must not run")

                self.assertEqual({}, fake._held, "the failed batch start left the range locked")
                self.assertEqual(0, writer._mutation_depth)
                with writer.write_batch():
                    pass
                self.assertEqual({}, fake._held)
            finally:
                for patcher in reversed(patchers):
                    patcher.stop()


if __name__ == "__main__":
    unittest.main()
