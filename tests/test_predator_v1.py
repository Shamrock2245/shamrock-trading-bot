"""tests/test_predator_v1.py — Predator v1 gate unit tests."""

from datetime import datetime
from zoneinfo import ZoneInfo

from core.predator_v1 import evaluate_entry

ET = ZoneInfo("America/New_York")


def _noon_et():
    return datetime(2026, 7, 21, 3, 0, tzinfo=ET)


def test_disabled_is_noop(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "false")
    v = evaluate_entry("TRB", "long", "Choppy", persist=False)
    assert v.allow is True
    assert v.reason == "predator_disabled"


def test_hard_ban_trb(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    v = evaluate_entry("TRB", "long", "Trending", now=_noon_et(), persist=False)
    assert v.allow is False
    assert v.reason == "hard_banned"


def test_grass_hard_banned(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    v = evaluate_entry("GRASS", "long", "Trending", now=_noon_et(), persist=False)
    assert v.allow is False
    assert v.reason == "hard_banned"


def test_allowlist_miss(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE,VVV")
    v = evaluate_entry("DOGE", "long", "Trending", now=_noon_et(), persist=False)
    assert v.allow is False
    assert v.reason == "not_on_allowlist"


def test_chop_blocked_in_live_mode(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_EXPANSION_ONLY", "true")
    monkeypatch.setenv("PREDATOR_PAPER_CHOP_HALF_SIZE", "true")
    monkeypatch.setenv("MODE", "live")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE")
    v = evaluate_entry("AAVE", "long", "Choppy", now=_noon_et(), persist=False)
    assert v.allow is False
    assert v.reason == "regime_chop"


def test_paper_chop_half_size_allowed(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_EXPANSION_ONLY", "true")
    monkeypatch.setenv("PREDATOR_PAPER_CHOP_HALF_SIZE", "true")
    monkeypatch.setenv("PREDATOR_BLOCK_TOXIC_HOURS", "false")
    monkeypatch.setenv("MODE", "paper")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE")
    v = evaluate_entry("AAVE", "long", "Choppy", now=_noon_et(), persist=False)
    assert v.allow is True
    assert v.reason == "regime_chop_half"
    assert v.extra.get("size_mult") == 0.5
    assert v.extra.get("regime_tag") == "chop_half"


def test_paper_chop_half_disabled_still_blocks(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_EXPANSION_ONLY", "true")
    monkeypatch.setenv("PREDATOR_PAPER_CHOP_HALF_SIZE", "false")
    monkeypatch.setenv("MODE", "paper")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE")
    v = evaluate_entry("AAVE", "long", "Ranging", now=_noon_et(), persist=False)
    assert v.allow is False
    assert v.reason == "regime_chop"


def test_expansion_clear(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_EXPANSION_ONLY", "true")
    monkeypatch.setenv("PREDATOR_BLOCK_TOXIC_HOURS", "false")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE,VVV")
    v = evaluate_entry("AAVE", "long", "Trending", now=_noon_et(), persist=False)
    assert v.allow is True
    assert v.reason == "expansion_clear"


def test_toxic_hour_blocks(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_BLOCK_TOXIC_HOURS", "true")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE")
    toxic = datetime(2026, 7, 22, 10, 0, tzinfo=ET)
    v = evaluate_entry("AAVE", "long", "Trending", now=toxic, persist=False)
    assert v.allow is False
    assert v.reason.startswith("toxic_hour")


def test_daily_cap(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_BLOCK_TOXIC_HOURS", "false")
    monkeypatch.setenv("PREDATOR_MAX_OPENS_PER_DAY", "2")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE")
    v = evaluate_entry(
        "AAVE", "long", "Trending", opens_today=2, now=_noon_et(), persist=False
    )
    assert v.allow is False
    assert v.reason == "daily_open_cap"


def test_unknown_regime_fail_closed(monkeypatch):
    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    monkeypatch.setenv("PREDATOR_EXPANSION_ONLY", "true")
    monkeypatch.setenv("HL_PERPS_ALLOWLIST", "AAVE")
    v = evaluate_entry("AAVE", "long", None, now=_noon_et(), persist=False)
    assert v.allow is False
    assert v.reason == "regime_unknown"


# ── Scanner wiring: Predator must FAIL CLOSED when enabled ───────────────────

import importlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_REPO = Path(__file__).resolve().parents[1]


def _reload_scanner(monkeypatch, **env):
    base = {
        "HL_PERPS_UNIVERSE": "full",
        "HL_PERPS_EXPECTANCY_GATE_ENABLED": "false",
        "HL_PERPS_HARD_BAN_COINS": "KAITO,APE",
        "HL_PERPS_TOXIC_COINS": "",
        "WINNING_ENTRY_FILTER_ENABLED": "false",
        "HL_PERPS_LONG_ONLY": "true",
        "HL_PERPS_REGIME_GATE_ENABLED": "false",
        "HL_PERPS_BLOCKED_HOURS_ET": "",
        "PREDATOR_BLOCK_TOXIC_HOURS": "false",
        "HL_PERPS_ALLOWLIST": "GMX",
    }
    base.update(env)
    for k, v in base.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, str(v))
    import core.hl_perps_scanner as sc
    return importlib.reload(sc)


def _ready_scanner(sc):
    scanner = sc.HLPerpsScanner(hl_executor=MagicMock())
    scanner.hl_executor.is_available.return_value = True
    scanner.hl_executor.positions = {}
    scanner.hl_executor.get_balance.return_value = {"account_value": 1700.0}
    scanner.hl_executor.open_long = MagicMock(return_value={"coin": "GMX"})
    return scanner


def _gmx_signal():
    return SimpleNamespace(
        coin="GMX",
        direction="long",
        score=80.0,
        leverage=3,
        position_size_usd=150.0,
        entry_price=6.5,
        stop_loss_price=6.3,
        take_profit_price=6.9,
        components={},
    )


def _patch_regime(monkeypatch, name):
    import core.regime_filter as rf

    monkeypatch.setattr(
        rf, "get_regime", lambda *a, **k: SimpleNamespace(regime=rf.Regime[name])
    )


@pytest.fixture(autouse=False)
def _no_snapshot(monkeypatch, tmp_path):
    import core.predator_v1 as pv1

    monkeypatch.setattr(pv1, "_SNAPSHOT", tmp_path / "predator_v1.json")


def test_scanner_predator_allows_trending_allowlisted(monkeypatch, _no_snapshot):
    sc = _reload_scanner(monkeypatch, PREDATOR_V1_ENABLED="true")
    _patch_regime(monkeypatch, "TRENDING")
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is True
    scanner.hl_executor.open_long.assert_called_once()


def test_scanner_predator_blocks_chop_in_live(monkeypatch, _no_snapshot):
    sc = _reload_scanner(
        monkeypatch, PREDATOR_V1_ENABLED="true", MODE="live",
        PREDATOR_PAPER_CHOP_HALF_SIZE="true",
        HL_PERPS_REGIME_GATE_ENABLED="true",
    )
    _patch_regime(monkeypatch, "CHOPPY")
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is False
    scanner.hl_executor.open_long.assert_not_called()


def test_scanner_predator_paper_chop_half_size(monkeypatch, _no_snapshot):
    sc = _reload_scanner(
        monkeypatch,
        PREDATOR_V1_ENABLED="true",
        MODE="paper",
        PREDATOR_PAPER_CHOP_HALF_SIZE="true",
        HL_PERPS_REGIME_GATE_ENABLED="true",
        HOT_STREAK_ENABLED="false",
        HL_PERPS_EDGE_SIZING_ENABLED="false",
    )
    _patch_regime(monkeypatch, "CHOPPY")
    scanner = _ready_scanner(sc)
    sig = _gmx_signal()  # position_size_usd=150
    assert scanner._execute_signal(sig) is True
    scanner.hl_executor.open_long.assert_called_once()
    kwargs = scanner.hl_executor.open_long.call_args.kwargs
    # Half of 150 = 75 (regime_size_mult=0.5)
    assert kwargs["size_usd"] == 75.0
    assert kwargs.get("regime") == "chop_half"


def test_scanner_hot_streak_does_not_inflate_chop_half(monkeypatch, _no_snapshot, tmp_path):
    """Armed hot streak must not push chop_half above 0.5×."""
    from core.hot_streak import reset_amplifier_for_tests

    monkeypatch.setenv("HOT_STREAK_ENABLED", "true")
    monkeypatch.setenv("HOT_STREAK_MIN_WINS", "3")
    amp = reset_amplifier_for_tests(tmp_path / "hot_streak.json")
    for _ in range(5):
        amp.record_close(True, pnl_usd=10.0, coin="GMX", on_allowlist=True)
    assert amp.get_multiplier() >= 1.5

    sc = _reload_scanner(
        monkeypatch,
        PREDATOR_V1_ENABLED="true",
        MODE="paper",
        PREDATOR_PAPER_CHOP_HALF_SIZE="true",
        HL_PERPS_REGIME_GATE_ENABLED="true",
        HOT_STREAK_ENABLED="true",
        HL_PERPS_EDGE_SIZING_ENABLED="false",
    )
    _patch_regime(monkeypatch, "CHOPPY")
    scanner = _ready_scanner(sc)
    sig = _gmx_signal()
    assert scanner._execute_signal(sig) is True
    kwargs = scanner.hl_executor.open_long.call_args.kwargs
    assert kwargs["size_usd"] == 75.0  # still exactly half, not 75*1.5
    assert kwargs.get("regime") == "chop_half"


def test_scanner_predator_blocks_off_allowlist(monkeypatch, _no_snapshot):
    sc = _reload_scanner(
        monkeypatch, PREDATOR_V1_ENABLED="true", HL_PERPS_ALLOWLIST="AAVE"
    )
    _patch_regime(monkeypatch, "TRENDING")
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is False
    scanner.hl_executor.open_long.assert_not_called()


def test_scanner_predator_regime_fetch_error_fails_closed(monkeypatch, _no_snapshot):
    sc = _reload_scanner(monkeypatch, PREDATOR_V1_ENABLED="true")
    import core.regime_filter as rf

    def _boom(*a, **k):
        raise RuntimeError("binance down")

    monkeypatch.setattr(rf, "get_regime", _boom)
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is False
    scanner.hl_executor.open_long.assert_not_called()


def test_scanner_predator_evaluate_exception_fails_closed(monkeypatch, _no_snapshot, caplog):
    sc = _reload_scanner(monkeypatch, PREDATOR_V1_ENABLED="true")
    _patch_regime(monkeypatch, "TRENDING")
    import core.predator_v1 as pv1

    def _boom(*a, **k):
        raise ValueError("kaboom")

    monkeypatch.setattr(pv1, "evaluate_entry", _boom)
    scanner = _ready_scanner(sc)
    with caplog.at_level("ERROR"):
        assert scanner._execute_signal(_gmx_signal()) is False
    scanner.hl_executor.open_long.assert_not_called()
    assert any("[PREDATOR]" in r.getMessage() and "fail-closed" in r.getMessage()
               for r in caplog.records)


def test_scanner_predator_import_failure_fails_closed(monkeypatch, _no_snapshot):
    sc = _reload_scanner(monkeypatch, PREDATOR_V1_ENABLED="true")
    _patch_regime(monkeypatch, "TRENDING")
    import core

    monkeypatch.delattr(core, "predator_v1", raising=False)
    monkeypatch.setitem(sys.modules, "core.predator_v1", None)
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is False
    scanner.hl_executor.open_long.assert_not_called()


def test_scanner_pause_does_not_open_and_an_open_position_still_closes(
    monkeypatch, _no_snapshot, tmp_path,
):
    from tests.test_paper_exit_ab import _exec

    sc = _reload_scanner(
        monkeypatch,
        PREDATOR_V1_ENABLED="true",
        PREDATOR_V1_PAUSED="true",
        HL_PERPS_ALLOWLIST="AAVE,GMX",
    )
    _patch_regime(monkeypatch, "TRENDING")
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is False
    scanner.hl_executor.open_long.assert_not_called()
    verdict = evaluate_entry(
        "AAVE", "long", "Trending", now=_noon_et(), persist=False,
    )
    assert verdict.allow is False
    assert verdict.reason == "entries_paused"

    monkeypatch.setenv("PREDATOR_V1_PAUSED", "false")
    allowed = evaluate_entry(
        "AAVE", "long", "Trending", now=_noon_et(), persist=False,
    )
    assert allowed.allow is True

    monkeypatch.setenv("PREDATOR_V1_PAUSED", "true")
    e = _exec(monkeypatch, tmp_path, info=None)
    opened = e._paper_open_position(
        "INJ", "buy", 50.0, 3, 70, stop_loss_price=9.7, take_profit_price=10.9,
    )
    assert opened and "INJ" in e.positions
    # Pause is an entry gate. The close path does not read the flag.
    closed = e._paper_close_position("INJ", fill_price=10.4, exit_reason="paper_tp")
    assert closed
    assert "INJ" not in e.positions


def test_scanner_predator_disabled_is_legacy(monkeypatch, _no_snapshot):
    sc = _reload_scanner(
        monkeypatch, PREDATOR_V1_ENABLED="false", HL_PERPS_ALLOWLIST="AAVE"
    )
    _patch_regime(monkeypatch, "CHOPPY")
    scanner = _ready_scanner(sc)
    assert scanner._execute_signal(_gmx_signal()) is True


# ── Three-File Update Rule + paper-lock guards ───────────────────────────────

def _env_example() -> dict:
    out = {}
    for line in (_REPO / ".env.example").read_text().splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def _ci_sets() -> dict:
    """Values the deploy step forces into the server .env via sed."""
    ci = (_REPO / ".github/workflows/ci.yml").read_text()
    return dict(re.findall(r"s[/|]\^([A-Z0-9_]+)=\.\*[/|]\1=([^/|]*)[/|]", ci))


def _csv(v: str) -> set:
    return {c.strip().upper() for c in v.split(",") if c.strip()}


def test_three_file_rule_predator_vars():
    import core.predator_v1 as pv1

    env = _env_example()
    ci = _ci_sets()
    for key in (
        "PREDATOR_V1_ENABLED",
        "PREDATOR_V1_PAUSED",
        "PREDATOR_EXPANSION_ONLY",
        "PREDATOR_PAPER_CHOP_HALF_SIZE",
        "PREDATOR_BLOCK_TOXIC_HOURS",
        "PREDATOR_TOXIC_HOURS_ET",
        "PREDATOR_MAX_OPENS_PER_DAY",
        "HL_PERPS_ALLOWLIST",
        "HL_PERPS_HARD_BAN_COINS",
    ):
        assert key in env, f"{key} missing from .env.example"
        assert key in ci, f"{key} missing from CI deploy sed block"
        assert env[key] == ci[key], f"{key}: .env.example={env[key]!r} ci={ci[key]!r}"
    assert ci["PREDATOR_V1_ENABLED"] == "true"
    assert ci["PREDATOR_V1_PAUSED"] == "true"
    paused_src = (_REPO / "core" / "predator_v1.py").read_text()
    assert '_flag("PREDATOR_V1_PAUSED", "false")' in paused_src
    assert _csv(env["HL_PERPS_ALLOWLIST"]) == _csv(pv1._DEFAULT_ALLOWLIST)
    assert _csv(env["HL_PERPS_HARD_BAN_COINS"]) == _csv(pv1._DEFAULT_HARD_BAN)


def test_three_file_rule_hl_risk_vars():
    env = _env_example()
    ci = _ci_sets()
    for key in (
        "HL_PERPS_LONG_ONLY",
        "HL_PERPS_MIN_RR",
        "HL_PERPS_MAX_NEW_PER_SCAN",
        "HL_PERPS_MAX_OPENS_PER_DAY",
        "HL_PERPS_MAX_POSITIONS",
        "HYPERLIQUID_MAX_POSITIONS",
        "HL_PERPS_MAX_TOTAL_EXPOSURE",
        "HYPERLIQUID_MAX_TOTAL_EXPOSURE",
    ):
        assert key in env, f"{key} missing from .env.example"
        assert key in ci, f"{key} missing from CI deploy sed block"
        assert env[key] == ci[key], f"{key}: .env.example={env[key]!r} ci={ci[key]!r}"
    assert env["HL_PERPS_MAX_POSITIONS"] == "5"
    assert env["HYPERLIQUID_MAX_POSITIONS"] == "5"
    assert env["HL_PERPS_MAX_TOTAL_EXPOSURE"] == "1750"
    assert env["HYPERLIQUID_MAX_TOTAL_EXPOSURE"] == "1750"
    scanner_src = (_REPO / "core" / "hl_perps_scanner.py").read_text()
    settings_src = (_REPO / "config" / "settings.py").read_text()
    assert 'os.getenv("HL_PERPS_MAX_POSITIONS", "5")' in scanner_src
    assert 'os.getenv("HL_PERPS_MAX_TOTAL_EXPOSURE", "1750.0")' in scanner_src
    assert 'os.getenv("HYPERLIQUID_MAX_TOTAL_EXPOSURE", "1750.0")' in settings_src
    assert 'os.getenv("HYPERLIQUID_MAX_POSITIONS", "5")' in settings_src



def test_predator_defaults_match_scanner_defaults(monkeypatch):
    import core.predator_v1 as pv1

    sc = _reload_scanner(
        monkeypatch, HL_PERPS_ALLOWLIST=None, HL_PERPS_HARD_BAN_COINS=None
    )
    assert sc.HL_PERPS_ALLOWLIST == _csv(pv1._DEFAULT_ALLOWLIST)
    assert sc.HL_PERPS_HARD_BAN_COINS == _csv(pv1._DEFAULT_HARD_BAN)
    assert not (sc.HL_PERPS_ALLOWLIST & sc.HL_PERPS_HARD_BAN_COINS)


def test_ci_deploy_keeps_paper_lock_and_moralis_off():
    ci_text = (_REPO / ".github/workflows/ci.yml").read_text()
    ci = _ci_sets()
    assert ci.get("MODE") == "paper"
    assert ci.get("PAPER_MODE_LOCKED") == "true"
    assert ci.get("MORALIS_ENABLED") == "false"
    assert "MODE=live" not in ci_text
    assert "PAPER_MODE_LOCKED=false" not in ci_text
    assert "MORALIS_ENABLED=true" not in ci_text


def test_get_max_allowed_leverage_matches_predator(monkeypatch):
    sc = _reload_scanner(
        monkeypatch, HL_PERPS_ALLOWLIST=None, HL_PERPS_HARD_BAN_COINS=None
    )
    scanner = sc.HLPerpsScanner.__new__(sc.HLPerpsScanner)
    scanner.HL_PERPS_ALLOWLIST = sc.HL_PERPS_ALLOWLIST
    scanner.HL_PERPS_HARD_BAN_COINS = sc.HL_PERPS_HARD_BAN_COINS
    scanner._coin_perf = {}

    # Hard-banned bleeders capped at 1x
    for bleeder in ("FARTCOIN", "TRB", "GRASS", "ONDO", "MET", "EIGEN"):
        assert scanner.get_max_allowed_leverage(bleeder, 15) == 1

    # Allowlist printers get full requested leverage
    for printer in ("DYDX", "JUP", "LINK", "BTC", "AAVE", "VVV", "MON", "TNSR"):
        assert scanner.get_max_allowed_leverage(printer, 15) == 15
        assert scanner.get_max_allowed_leverage(printer, 10) == 10

    # Underperforming live token (<35% WR) capped at 3x
    scanner._coin_perf["RANDOM"] = {"wins": 1, "losses": 3}
    assert scanner.get_max_allowed_leverage("RANDOM", 10) == 3


def test_predator_snapshot_and_deny_telemetry(monkeypatch):
    import core.predator_v1 as pv1

    monkeypatch.setenv("PREDATOR_V1_ENABLED", "true")
    # Reset stats
    pv1._EVAL_STATS = {"evaluations": 0, "allowed": 0, "denied": 0, "reasons": {}}

    # Rejected entry
    v_block = pv1.evaluate_entry("FARTCOIN", "long", "EXPANSION", now=_noon_et(), persist=False)
    assert not v_block.allow
    assert v_block.reason == "hard_banned"

    # Allowed entry
    v_allow = pv1.evaluate_entry("AAVE", "long", "EXPANSION", now=_noon_et(), persist=False)
    assert v_allow.allow
    assert v_allow.reason == "expansion_clear"

    stats = pv1.get_deny_stats()
    assert stats["evaluations"] == 2
    assert stats["allowed"] == 1
    assert stats["denied"] == 1
    assert stats["deny_rate_pct"] == 50.0
    assert stats["reasons"]["hard_banned"] == 1

    paper = pv1.get_paper_metrics()
    assert "closed_trades" in paper
    assert "win_rate" in paper
    assert "profit_factor" in paper
    assert "gates" in paper
    assert paper["gates"]["min_trades"] == 50
    assert paper["gates"]["min_wr"] == 0.50
    assert paper["gates"]["min_pf"] == 1.30

    snap = pv1.snapshot_payload(v_allow, v_block)
    assert "deny_stats" in snap
    assert "paper_metrics" in snap
    assert snap["deny_stats"]["denied"] == 1


