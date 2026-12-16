"""Compatibility exports for quant_core.infra.http_guard."""
from .infra.http_guard import (
    DEFAULT_MAX_BYTES as DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT as DEFAULT_TIMEOUT,
    HttpGuardError as HttpGuardError,
    validate_https_url as validate_https_url,
    new_guarded_session as new_guarded_session,
    read_bounded_body as read_bounded_body,
)
