"""Request type and body-size / timeout defaults.

``Request`` and ``ParsedCookies`` are Cython types from
``stario_cython.exchange``. Host parsing lives in ``stario.http.host``.
"""

from stario.http.host import host_without_port
from stario_cython.exchange import ParsedCookies, Request

# =============================================================================
# Security limits (used by ServerConfig / RequestPolicy)
# =============================================================================
DEFAULT_MAX_BODY_SIZE = 10 * 1024 * 1024  # 10 MB
DEFAULT_MAX_HEADER_BYTES = 64 * 1024  # 64 KiB
DEFAULT_BODY_TIMEOUT = 30.0  # seconds
# Connection deadlines and the pipelining cap. Kept here, not in
# `stario.http.config` (which re-exports them): the protocol extension reads
# them at import, and config loads TLS and file paths that it does not need.
DEFAULT_HEADER_TIMEOUT = 5.0
DEFAULT_KEEP_ALIVE_TIMEOUT = 5.0
DEFAULT_WRITE_TIMEOUT = 30.0
DEFAULT_MAX_PIPELINED_REQUESTS = 8

__all__ = [
    "DEFAULT_BODY_TIMEOUT",
    "DEFAULT_HEADER_TIMEOUT",
    "DEFAULT_KEEP_ALIVE_TIMEOUT",
    "DEFAULT_MAX_BODY_SIZE",
    "DEFAULT_MAX_HEADER_BYTES",
    "DEFAULT_MAX_PIPELINED_REQUESTS",
    "DEFAULT_WRITE_TIMEOUT",
    "ParsedCookies",
    "Request",
    "host_without_port",
]
