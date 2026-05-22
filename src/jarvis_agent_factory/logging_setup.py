"""Structured JSON logging with bot/chat/agent context propagation."""

from __future__ import annotations

import logging
import os
import sys

import structlog
from structlog.contextvars import bind_contextvars, clear_contextvars, unbind_contextvars

__all__ = ["configure", "get_logger", "bind", "clear", "unbind"]


def configure(level: str | None = None) -> None:
    """Configure structlog to emit JSON to stdout. Idempotent."""
    log_level = (level or os.environ.get("JAF_LOG_LEVEL", "INFO")).upper()
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, log_level, logging.INFO),
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, log_level, logging.INFO)),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)


def bind(**kwargs: object) -> None:
    bind_contextvars(**kwargs)


def clear() -> None:
    clear_contextvars()


def unbind(*keys: str) -> None:
    unbind_contextvars(*keys)
