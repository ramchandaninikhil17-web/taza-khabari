"""Structured logging setup with automatic secret redaction."""

from __future__ import annotations

import logging
import re
from typing import Any

import structlog

_SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "passphrase",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
    "p256dh",
)

_TOKEN_VALUE_PATTERNS = [
    re.compile(r"(bot\d+:[A-Za-z0-9_-]{20,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9._-]{12,})", re.IGNORECASE),
    re.compile(r"(AIza[0-9A-Za-z_-]{20,})"),
]


def _redact_string(val: str) -> str:
    masked = val
    for pat in _TOKEN_VALUE_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    return masked


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(part in kl for part in _SENSITIVE_KEY_PARTS):
                cleaned[k] = "[REDACTED]" if v else ""
            else:
                cleaned[k] = _redact_obj(v)
        return cleaned
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, str):
        return _redact_string(obj)
    return obj


def redact_secrets_processor(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Structlog processor stripping secrets from event dictionaries."""
    return _redact_obj(event_dict)


def configure_logging(level: str = "INFO") -> None:
    """Configure stdlib logging and structlog cleanly."""
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(message)s",
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_secrets_processor,
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def get_logger(name: str = "taza_khabari") -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger."""
    return structlog.get_logger(name)
