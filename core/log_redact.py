"""Redact API keys in query strings before a log record is formatted.

urllib3 retry warnings interpolate the full URL, including `?api-key=...`.
A record factory covers every logger, including ones created later, because
child loggers do not consult filters on the root logger.
"""
from __future__ import annotations

import logging
import re

_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:api[-_]?key|apikey|token|access_token)=)([^&#\s\"']+)"
)

_INSTALLED = False


def redact_text(text: str) -> str:
    """Replace secret query values with REDACTED. The parameter name stays."""
    return _QUERY_SECRET.sub(lambda match: match.group(1) + "REDACTED", text)


def _redact_arg(value):
    if isinstance(value, str):
        return redact_text(value)
    return value


class RedactSecretsFilter(logging.Filter):
    """Mutates the record in place. Always returns True (does not drop logs)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        args = record.args
        if isinstance(args, dict):
            record.args = {key: _redact_arg(val) for key, val in args.items()}
        elif isinstance(args, tuple):
            record.args = tuple(_redact_arg(val) for val in args)
        rendered = getattr(record, "message", None)
        if isinstance(rendered, str) and rendered:
            record.message = redact_text(rendered)
        return True


def install() -> None:
    """Install once. Safe to call from every entry point."""
    global _INSTALLED
    if _INSTALLED:
        return
    previous = logging.getLogRecordFactory()
    redact = RedactSecretsFilter()

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        redact.filter(record)
        return record

    logging.setLogRecordFactory(factory)
    root = logging.getLogger()
    if not any(isinstance(item, RedactSecretsFilter) for item in root.filters):
        root.addFilter(RedactSecretsFilter())
    for name in ("urllib3", "urllib3.connectionpool"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, RedactSecretsFilter) for item in logger.filters):
            logger.addFilter(RedactSecretsFilter())
    _INSTALLED = True
