import fcntl
import os
import contextlib

@contextlib.contextmanager
def file_lock(lock_path: str, timeout_seconds: int = 10, blocking: bool = False):
    """Acquires a deterministic POSIX advisory file lock."""
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    f = open(lock_path, "w")
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(f, flags)
        yield f
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()
