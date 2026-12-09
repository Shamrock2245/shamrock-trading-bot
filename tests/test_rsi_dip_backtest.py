"""Full-history rsi_dip_v1 backtest uses the live rules and does not promote."""
import ast
from pathlib import Path

import pytest

from core.rsi_dip_backtest import (
    NOTIONAL_USD,
    build_report,
    decide_exit,
    recommend,
    simulate,
    split_walk_forward,
    summarize,
)
from core.rsi_dip_v1 import EXIT_RSI, EXIT_STOP, EXIT_TIME, SLIPPAGE_PER_SIDE, TAKER_FEE_PER_SIDE
from core.walk_forward_tuner import DAY_MS, HOUR_MS

_REPO = Path(__file__).resolve().parents[1]


def _candles(closes, start=1_700_000_000_000):
    out = []
    for i, cl in enumerate(closes):
        t = start + i * HOUR_MS
        out.append({
            "t": t,
            "T": t + HOUR_MS - 1,
            "o": cl,
            "h": cl * 1.01,
            "l": cl * 0.99,
            "c": cl,
        })
    return out


def _dip_then_rally():
    closes = [100.0] * 40
    px = 100.0
    for _ in range(30):
        px *= 0.97
        closes.append(px)
    for _ in range(24):
        px *= 1.035
        closes.append(px)
    return closes


def test_decide_exit_uses_live_precedence_and_slippage():
    pos = {"entry": 100.0, "stop": 90.0, "entry_ms": 0}
    stop_bar = {
        "t": HOUR_MS, "T": 2 * HOUR_MS - 1,
        "o": 95.0, "h": 96.0, "l": 80.0, "c": 94.0,
    }
    # RSI is already reverted, but the low is through the stop.
    reason, fill, exit_ms = decide_exit(stop_bar, 80.0, pos)
    assert reason == EXIT_STOP
    assert fill == pytest.approx(90.0 * (1.0 - SLIPPAGE_PER_SIDE))
    assert exit_ms == stop_bar["t"] + HOUR_MS

    rsi_bar = {
        "t": 12 * HOUR_MS, "T": 13 * HOUR_MS - 1,
        "o": 110.0, "h": 112.0, "l": 108.0, "c": 111.0,
    }
    reason, fill, exit_ms = decide_exit(rsi_bar, 60.0, pos)
    assert reason == EXIT_RSI
    assert fill == pytest.approx(111.0 * (1.0 - SLIPPAGE_PER_SIDE))
    assert exit_ms == rsi_bar["t"] + HOUR_MS


def test_simulate_charges_fees_and_funding_and_does_not_write_state(monkeypatch, tmp_path):
    monkeypatch.setenv("RSI_DIP_COOLDOWN_STATE_FILE", str(tmp_path / "stops.json"))

    def boom(*_a, **_k):
        raise AssertionError("backtest must not write live stop state")

    monkeypatch.setattr("core.rsi_dip_v1.note_stop_out", boom)
    candles = _candles(_dip_then_rally())
    plain = simulate({"AAA": candles}, max_concurrent=5, cooldown_h=6, rearm=35, now_ms=None)
    assert plain, "synthetic dip produced no trade"
    funded_rates = [
        {"time": bar["T"], "fundingRate": 0.0002} for bar in candles
    ]
    funded = simulate(
        {"AAA": candles},
        {"AAA": funded_rates},
        max_concurrent=5,
        cooldown_h=6,
        rearm=35,
        now_ms=None,
    )
    assert funded
    trade = funded[0]
    assert trade["fee_usd"] == pytest.approx(2 * TAKER_FEE_PER_SIDE * NOTIONAL_USD, rel=1e-9)
    assert trade["pnl_usd"] == pytest.approx(
        trade["price_usd"] - trade["fee_usd"] - trade["funding_usd"], rel=1e-9,
    )
    assert trade["funding_usd"] > 0
    assert trade["pnl_usd"] < plain[0]["pnl_usd"]
    assert not (tmp_path / "stops.json").exists()

    monkeypatch.setattr("core.rsi_dip_backtest.entry_signal", lambda _rsi: False)
    assert simulate({"AAA": candles}, now_ms=None) == []


def test_walk_forward_test_window_is_out_of_sample():
    def trade(day):
        return {"entry_ms": int(day * DAY_MS), "exit_ms": int((day + 1) * DAY_MS), "coin": "AAA",
                "pnl_usd": 1.0, "ret": 0.01, "hold_hours": 4.0, "funding_usd": 0.0, "fee_usd": 0.1}

    trades = [trade(10), trade(70), trade(90), trade(50)]
    oos, ins, folds = split_walk_forward(trades, 0, int(100 * DAY_MS), 60, 20)
    assert folds
    assert {int(t["entry_ms"] / DAY_MS) for t in oos} == {70, 90}
    assert {int(t["entry_ms"] / DAY_MS) for t in ins} == {10, 50}
    stats = summarize(oos, bootstrap_n=50)
    assert stats["trades"] == 2
    assert stats["win_rate"] == 1.0


def test_recommendation_is_not_applied_and_skips_banned_and_thin_names():
    rows = [
        {"coin": "ETH", "hard_banned": True, "oos_trades": 20, "expectancy_usd": 5.0},
        {"coin": "AAVE", "hard_banned": False, "oos_trades": 8, "expectancy_usd": 1.2},
        {"coin": "BTC", "hard_banned": False, "oos_trades": 7, "expectancy_usd": 3.0},
        {"coin": "SOL", "hard_banned": False, "oos_trades": 9, "expectancy_usd": -0.1},
    ]
    rec = recommend(rows, min_trades=8)
    assert rec["applied"] is False
    assert rec["changes_applied"] is False
    assert rec["auto_promote"] is False
    assert rec["coins"] == ["AAVE"]
    assert rec["env_value"] == "AAVE"


def test_report_excludes_banned_coins_from_the_headline_and_stays_unapplied():
    candles = {"AAA": _candles(_dip_then_rally()), "ETH": _candles(_dip_then_rally())}
    report = build_report(
        candles,
        ban={"ETH"},
        allow={"AAA"},
        train_days=60,
        test_days=20,
        cooldown_h=6,
        rearm=35,
        now_ms=None,
    )
    assert report["applied"] is False
    assert report["auto_promote"] is False
    assert report["recommendation"]["applied"] is False
    assert "ETH" not in report["recommendation"]["coins"]
    assert "ETH" not in {row["coin"] for row in report["per_coin_portfolio"]}
    assert any(row["coin"] == "ETH" and row["hard_banned"] for row in report["per_coin"])
    text = (_REPO / "core" / "rsi_dip_backtest.py").read_text()
    assert "paper_to_live_promoter" not in text
    tree = ast.parse(text)
    assigned = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            assigned.extend(getattr(t, "id", "") for t in node.targets)
    assert "MODE" not in assigned
    assert "PAPER_MODE_LOCKED" not in assigned


def _peak_open(trades: list[dict]) -> int:
    """Peak positions if a same-timestamp exit frees the slot before a new entry."""
    events = []
    for trade in trades:
        events.append((int(trade["entry_ms"]), 1))
        events.append((int(trade["exit_ms"]), -1))
    events.sort()
    open_n = 0
    peak = 0
    for _ts, delta in events:
        open_n += delta
        peak = max(peak, open_n)
    return peak


def test_time_stop_fires_on_the_hour_boundary_not_one_bar_late():
    pos = {"entry": 100.0, "stop": 50.0, "entry_ms": 0}
    almost = {
        "t": 10 * HOUR_MS, "T": 11 * HOUR_MS - 1,
        "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0,
    }
    boundary = {
        "t": 11 * HOUR_MS, "T": 12 * HOUR_MS - 1,
        "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0,
    }
    assert decide_exit(almost, 30.0, pos) is None
    reason, _fill, exit_ms = decide_exit(boundary, 30.0, pos)
    assert reason == EXIT_TIME
    assert exit_ms == 12 * HOUR_MS


def test_close_of_bar_exit_does_not_free_the_slot_for_the_same_open(monkeypatch):
    """A time exit is known at the close. The slot is still taken at that bar's open."""
    def rsi_path(closes, period=14):
        out = []
        for i, close in enumerate(closes):
            if i < period:
                out.append(None)
            elif close < 50:
                out.append(10.0)
            else:
                out.append(40.0)
        return out

    def atr_path(_highs, _lows, closes, period=14):
        return [None if i < period else 5.0 for i in range(len(closes))]

    monkeypatch.setattr("core.rsi_dip_backtest.rsi_path", rsi_path)
    monkeypatch.setattr("core.rsi_dip_backtest.atr_path", atr_path)
    # AAA signals on bar 20 and enters bar 21. The 12h stop is the close of bar 32.
    # BBB signals on bar 31, so the only fill is bar 32's open, while AAA is still in.
    aaa = _candles([100.0] * 20 + [40.0] + [100.0] * 24)
    bbb = _candles([100.0] * 31 + [40.0] + [100.0] * 13)
    trades = simulate(
        {"AAA": aaa, "BBB": bbb},
        max_concurrent=1,
        cooldown_h=0,
        rearm=0,
        now_ms=None,
    )
    assert [t["coin"] for t in trades] == ["AAA"]
    assert trades[0]["reason"] == EXIT_TIME
    assert trades[0]["hold_hours"] == pytest.approx(12.0)
    assert _peak_open(trades) <= 1
    same = _candles(_dip_then_rally())
    crowded = simulate(
        {"AAA": same, "BBB": same, "CCC": same},
        max_concurrent=1,
        cooldown_h=6,
        rearm=35,
        now_ms=None,
    )
    assert _peak_open(crowded) <= 1


def test_unknown_funding_is_excluded_instead_of_booked_as_zero():
    candles = {"AAA": _candles(_dip_then_rally()), "BBB": _candles(_dip_then_rally())}
    report = build_report(
        candles,
        {"AAA": []},
        ban=set(),
        allow={"AAA"},
        funding_unknown={"BBB"},
        train_days=60,
        test_days=20,
        cooldown_h=6,
        rearm=35,
        now_ms=None,
    )
    assert report["funding_unavailable"] == ["BBB"]
    assert report["costs"]["funding_complete"] is False
    assert "BBB" not in {row["coin"] for row in report["per_coin"]}
    assert "BBB" not in {row["coin"] for row in report["per_coin_portfolio"]}
    assert "BBB" not in report["recommendation"]["coins"]
    assert report["applied"] is False
