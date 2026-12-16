"""Shared bounded in-memory readers and short catalog transactions."""

from contextlib import contextmanager, nullcontext
import duckdb

from .locking import connect_duckdb_with_retry, exclusive_catalog_lock

READ_DUCKDB_CONFIG: dict[str, str | bool | int | float | list[str]] = {
    "threads": 2,
    "memory_limit": "384MB",
    "temp_directory": "",
    "autoload_known_extensions": False,
    "autoinstall_known_extensions": False,
}


def memory_database(**options):
    return duckdb.connect(config={**READ_DUCKDB_CONFIG, **options})


@contextmanager
def catalog_connection(path, *, read_only=True, timeout=6.0, config=None):
    """Always acquire the OS lock before opening a writable DuckDB, and close first."""
    with nullcontext() if read_only else exclusive_catalog_lock(path, timeout=timeout):
        db = connect_duckdb_with_retry(path, read_only=read_only, timeout=timeout, config=config)
        try:
            yield db
        finally:
            db.close()
