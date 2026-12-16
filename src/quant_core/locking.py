"""Compatibility exports for quant_core.infra.locking."""
from .infra.locking import (
    LOCK_ERROR_TOKENS as LOCK_ERROR_TOKENS,
    DuckDBIOError as DuckDBIOError,
    LockHeldError as LockHeldError,
    catalog_lock_path as catalog_lock_path,
    exclusive_file_lock as exclusive_file_lock,
    exclusive_catalog_lock as exclusive_catalog_lock,
    connect_duckdb_with_retry as connect_duckdb_with_retry,
)
