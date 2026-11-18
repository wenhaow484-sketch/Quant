"""进程退出自动释放的本地OS文件锁，不删除其他进程的锁文件。"""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import time


@contextmanager
def exclusive_file_lock(path, *, timeout=0.):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if path.stat().st_size == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        deadline=time.monotonic()+timeout
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):
                    raise
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    raise RuntimeError('另一个写入进程持有此锁') from None
                time.sleep(min(.05,remaining))
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
