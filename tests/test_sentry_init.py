"""Sentry boot must not take the trading loop down."""
import logging

import pytest

from core.sentry_init import build_sentry_options, init_sentry


def _close_sentry():
    try:
        import sentry_sdk
        sentry_sdk.get_client().close(timeout=0)
    except Exception:
        pass


def test_installed_sdk_accepts_filtered_options():
    """The SDK in this environment must init with the options we actually pass."""
    import sentry_sdk
    from sentry_sdk.consts import DEFAULT_OPTIONS

    options = build_sentry_options(
        "https://public@o0.ingest.sentry.io/1",
        mode="paper",
        git_sha="test",
    )
    assert set(options) <= set(DEFAULT_OPTIONS)
    # 3.0 rejects these. They must be omitted on this install, not passed through.
    for dropped in ("profiles_sample_rate", "enable_tracing", "send_default_pii", "enable_logs"):
        if dropped not in DEFAULT_OPTIONS:
            assert dropped not in options
    assert options["traces_sample_rate"] == 0.1
    assert options["environment"] == "paper"
    assert options["release"] == "shamrock-bot@test"
    # 3.x keeps profiling under the renamed key and PII behind data_collection.
    if "profile_session_sample_rate" in DEFAULT_OPTIONS:
        assert options["profile_session_sample_rate"] == 0.1
    if "data_collection" in DEFAULT_OPTIONS:
        assert options["data_collection"]["user_info"] is False
        assert options["data_collection"]["http_headers"]["request"]["mode"] == "off"

    sentry_sdk.init(**options)  # the production TypeError was raised here
    try:
        client = sentry_sdk.get_client()
        assert client.options.get("traces_sample_rate") == 0.1
        assert "profiles_sample_rate" not in client.options
    finally:
        _close_sentry()


def test_init_sentry_with_installed_sdk_does_not_raise(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "https://public@o0.ingest.sentry.io/1")
    monkeypatch.setenv("MODE", "paper")
    monkeypatch.setenv("GIT_SHA", "abc")
    try:
        assert init_sentry() is True
    finally:
        _close_sentry()


def test_init_typeerror_is_caught(monkeypatch, caplog):
    import sentry_sdk

    def boom(**_kwargs):
        raise TypeError("Unknown option 'profiles_sample_rate'")

    monkeypatch.setattr(sentry_sdk, "init", boom)
    monkeypatch.setenv("SENTRY_DSN", "https://public@o0.ingest.sentry.io/1")
    with caplog.at_level(logging.WARNING):
        assert init_sentry() is False
    assert any("Sentry init failed" in rec.message and "TypeError" in rec.message for rec in caplog.records)


def test_missing_dsn_skips_init(monkeypatch):
    import sentry_sdk

    called = {"n": 0}

    def boom(**_kwargs):
        called["n"] += 1
        raise AssertionError("init must not run without a DSN")

    monkeypatch.setattr(sentry_sdk, "init", boom)
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert init_sentry() is False
    assert init_sentry(dsn="") is False
    assert called["n"] == 0


def test_main_does_not_pass_rejected_options_unguarded():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "profiles_sample_rate=" not in text
    assert "sentry_sdk.init(" not in text
    boot = text.split("init_sentry()", 1)[1][:500]
    assert "except Exception" in boot
    assert "except ImportError" not in boot
