"""An exclusive lock between processes (the bot and the dashboard) and threads.

The operating system holds the lock, not the existence of the file: it lets go
by itself when the process ends, however it ends, so a crash never leaves it
locked. The empty .lock file that stays behind means nothing.

Not re-entrant: taking a lock the same thread already holds waits forever.
"""
import os
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

# How often a busy lock is tried again on Windows, which cannot simply wait.
RETRY_SECONDS = 0.05


class FileLock:
    def __init__(self, path):
        self.path = path
        self.fd = None

    def __enter__(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                self._lock_windows(fd)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    @staticmethod
    def _lock_windows(fd):
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(RETRY_SECONDS)

    def __exit__(self, *exc):
        fd, self.fd = self.fd, None
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
