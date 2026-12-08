"""Start Sentry without letting a monitoring SDK mismatch kill the bot.

sentry-sdk 3.0 removed profiles_sample_rate, enable_tracing, send_default_pii,
and enable_logs. requirements allow >=2,<4, so the image can land on either
major. Options the installed SDK does not list in DEFAULT_OPTIONS are dropped.
Any init failure is logged and swallowed: trading continues with Sentry off.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# Keys both 2.x and 3.x accept. Used when DEFAULT_OPTIONS cannot be read.
_SAFE_OPTIONS = frozenset({"dsn", "traces_sample_rate", "environment", "release"})


def accepted_option_names() -> Optional[set]:
    """Option names this install will accept, or None if that list is unavailable."""
    try:
        from sentry_sdk.consts import DEFAULT_OPTIONS
    except Exception:
        return None
    try:
        return set(DEFAULT_OPTIONS)
    except Exception:
        return None


def build_sentry_options(dsn: str, *, mode: str = "paper", git_sha: str = "dev") -> dict:
    """Kwargs for sentry_sdk.init, limited to options this install recognizes.

    2.x profiling is profiles_sample_rate. 3.x renamed it to
    profile_session_sample_rate. send_default_pii=False is the 2.x way to keep
    request headers (and API keys) out of events; 3.x uses data_collection.
    """
    wanted = {
        "dsn": dsn,
        "traces_sample_rate": 0.1,
        "profiles_sample_rate": 0.1,
        "profile_session_sample_rate": 0.1,
        "environment": mode or "paper",
        "release": f"shamrock-bot@{git_sha or 'dev'}",
        "enable_tracing": True,
        "send_default_pii": False,
        "enable_logs": True,
        "data_collection": {
            "user_info": False,
            "http_headers": {"request": {"mode": "off"}},
        },
    }
    known = accepted_option_names()
    keep = _SAFE_OPTIONS if known is None else known
    return {key: value for key, value in wanted.items() if key in keep}


def init_sentry(dsn: Optional[str] = None) -> bool:
    """Initialize Sentry when SENTRY_DSN is set. Never raises.

    Returns True when the SDK accepted the client, False when Sentry is off
    or init failed. A TypeError from an unknown option must not propagate.
    """
    if dsn is None:
        dsn = os.environ.get("SENTRY_DSN", "")
    dsn = (dsn or "").strip()
    if not dsn:
        logger.debug("Sentry DSN not set — error tracking disabled")
        return False
    try:
        import sentry_sdk

        options = build_sentry_options(
            dsn,
            mode=os.environ.get("MODE", "paper"),
            git_sha=os.environ.get("GIT_SHA", "dev"),
        )
        sentry_sdk.init(**options)
    except Exception as exc:
        logger.warning(
            "Sentry init failed (%s: %s) — trading continues without error tracking",
            type(exc).__name__,
            exc,
        )
        return False
    logger.info("Sentry initialized — production error tracking active")
    return True
