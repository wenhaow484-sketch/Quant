"""进程退出自动释放的本地 OS 文件锁与按目录库路径绑定的 DuckDB 连接/写锁原语。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, ExitStack
import errno
from pathlib import Path
import sys
import time
from typing import Any

import duckdb

LOCK_ERROR_TOKENS = ("lock", "used by another process", "used by", "另一个程序", "另一进程", "另一")
DuckDBIOError = duckdb.IOException


class LockHeldError(RuntimeError):
    """文件锁已被另一进程或调用持有（兼容既有 RuntimeError 捕获）。"""


def catalog_lock_path(db_path: Path | str) -> Path:
    """将短事务目录写锁唯一绑定到目标 DuckDB 路径，禁止调用方自创互不互斥的锁名。"""
    target = Path(db_path)
    return target.with_name(target.stem + ".catalog.lock")


@contextmanager
def exclusive_file_lock(path: Path | str, *, timeout: float = 0.0) -> Iterator[None]:
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if lock_path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockHeldError("另一个写入进程持有此锁") from None
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def exclusive_catalog_lock(db_path: Path | str, *, timeout: float = 15.0) -> Iterator[None]:
    """按 DuckDB 目标路径自动派生并获取短事务目录写锁。"""
    with exclusive_file_lock(catalog_lock_path(db_path), timeout=timeout):
        yield


def connect_duckdb_with_retry(
    db_path: Path | str,
    *,
    read_only: bool = True,
    timeout: float = 6.0,
    interval: float = 0.1,
    config: dict[str, Any] | None = None,
) -> duckdb.DuckDBPyConnection:
    """统一封装 Windows/POSIX 下 DuckDB 短暂锁争用的有限重试连接。"""
    deadline = time.monotonic() + max(0.0, timeout)
    target = str(db_path)
    while True:
        try:
            if config is not None:
                return duckdb.connect(target, read_only=read_only, config=config)
            return duckdb.connect(target, read_only=read_only)
        except duckdb.IOException as error:
            message = str(error).lower()
            is_lock = any(token in message for token in LOCK_ERROR_TOKENS)
            remaining = deadline - time.monotonic()
            if not is_lock or remaining <= 0:
                raise
            time.sleep(min(interval, remaining))


@contextmanager
def publication_lock(path: Path, legacy_marker: Path, *, timeout: float = 0) -> Iterator[None]:
    """Wait out a pre-upgrade writer without taking ownership of its marker."""
    deadline = time.monotonic() + timeout
    while legacy_marker.exists():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FileExistsError(errno.EEXIST, "旧版写入进程标记仍在", str(legacy_marker))
        time.sleep(min(0.5, remaining))
    with ExitStack() as stack:
        try:
            stack.enter_context(exclusive_file_lock(path, timeout=max(0, deadline - time.monotonic())))
        except LockHeldError as error:
            raise FileExistsError(errno.EEXIST, "任务正在写入", str(path)) from error
        if legacy_marker.exists():
            raise FileExistsError(errno.EEXIST, "旧版写入进程标记仍在", str(legacy_marker))
        yield
