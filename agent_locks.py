"""跨进程独占锁。句柄关闭即释放，POSIX 上保留向监督进程移交锁的能力。"""
import errno
import os
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def acquire(handle, *, blocking=True):
    if os.name != "nt":
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(handle, flags)
        return
    handle.seek(0)
    while True:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if not blocking:
                raise BlockingIOError from exc
            time.sleep(0.05)
