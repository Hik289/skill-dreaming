from __future__ import annotations

import threading
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None


def hold(path, *, wait=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, 'a+')
    try:
        handle.seek(0)
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        if wait:
            raise
        return None
    return handle


def release(handle):
    if handle is None:
        return
    try:
        handle.seek(0)
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


class Mutex:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.depth = 0
        self.handle = None

    def __enter__(self):
        self.lock.acquire()
        try:
            if self.depth == 0:
                self.handle = hold(self.path)
        except BaseException:
            self.lock.release()
            raise
        self.depth += 1
        return self

    def __exit__(self, *details):
        self.depth -= 1
        try:
            if self.depth == 0:
                handle, self.handle = self.handle, None
                release(handle)
        finally:
            self.lock.release()
