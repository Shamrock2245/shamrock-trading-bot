"""rsi_dip_v1 paper readiness is a report. It does not promote."""
import ast
import json
from pathlib import Path

import pytest

from core.rsi_dip_readiness import (
    MIN_CLOSES,
    MIN_PROFIT_FACTOR,
    MIN_WIN_RATE,
    build_report,
    is_sleeve_close,
    max_drawdown,
    metrics_from_closes,
    publish,
)

_REPO = Path(__file__).resolve().parents[1]


def _close(pnl, *, strategy="rsi_dip_v1", action="SELL", **extra):
    row = {
        "chain": "hyperliquid",
        "is_paper": True,
        "action": action,
        "strategy": strategy,
        "pnl_usd": pnl,
        "timestamp": extra.pop("timestamp", "2026-11-01T00:00:00+00:00"),
    }
    row.update(extra)
    return row


def test_drawdown_is_the_worst_peak_to_trough():
    # +5, +5, -3, -8, +1 → peak 10, trough -1, drawdown 11
    assert max_drawdown([5, 5, -3, -8, 1]) == 11.0
    assert max_drawdown([]) == 0.0
    assert max_drawdown([1, 2, 3]) == 0.0


def test_metrics_match_the_promote_bar_without_changing_it():
    assert (MIN_CLOSES, MIN_WIN_RATE, MIN_PROFIT_FACTOR) == (50, 0.50, 1.30)
    mixed = [_close(5), _close(5), _close(-3), _close(-8), _close(1)]
    stats = metrics_from_closes(mixed)
    assert stats["closes"] == 5
    assert stats["win_rate"] == pytest.approx(0.6, abs=0.001)
    assert stats["profit_factor"] == pytest.approx(11 / 11, abs=0.01)
    assert stats["net_pnl"] == 0.0
    assert stats["max_drawdown"] == 11.0
    assert stats["gates"]["ready"] is False
    assert stats["gates"]["trades_ok"] is False
    assert stats["gates"]["wr_ok"] is True
    assert stats["gates"]["pf_ok"] is False

    # 25 wins of 1.30 and 25 losses of 1.00: n=50, WR=50%, PF=1.30.
    ready_rows = [_close(1.30, timestamp=f"2026-11-01T00:{i:02d}:00+00:00") for i in range(25)]
    ready_rows += [_close(-1.0, timestamp=f"2026-11-02T00:{i:02d}:00+00:00") for i in range(25)]
    ready = metrics_from_closes(ready_rows)
    assert ready["closes"] == 50
    assert ready["win_rate"] == 0.5
    assert ready["profit_factor"] == 1.30
    assert ready["net_pnl"] == pytest.approx(7.5, abs=0.05)
    assert ready["gates"]["ready"] is True

    short = metrics_from_closes(ready_rows[:49])
    assert short["gates"]["ready"] is False
    weak_wr = [_close(2)] * 24 + [_close(-1)] * 26
    assert metrics_from_closes(weak_wr)["gates"]["wr_ok"] is False
    weak_pf = [_close(1)] * 25 + [_close(-1)] * 25
    assert metrics_from_closes(weak_pf)["profit_factor"] == 1.0
    assert metrics_from_closes(weak_pf)["gates"]["pf_ok"] is False


def test_only_sleeve_paper_closes_count():
    rows = [
        _close(2),
        _close(-9, strategy="predator_v1"),
        _close(8, action="BUY"),
        _close(0.0),
        _close(4, is_paper=False),
        _close(3, chain="solana"),
        _close(1, reason="restart_orphan"),
        _close(6, exclude_from_metrics=True),
    ]
    kept = [r for r in rows if is_sleeve_close(r)]
    assert len(kept) == 1
    assert metrics_from_closes(rows)["closes"] == 1
    assert metrics_from_closes(rows)["net_pnl"] == 2.0


def test_publish_writes_a_report_and_does_not_promote(monkeypatch, tmp_path):
    path = tmp_path / "rsi_dip_v1_readiness.json"
    monkeypatch.setenv("RSI_DIP_READINESS_FILE", str(path))
    report = publish([_close(2.0), _close(-1.0)])
    saved = json.loads(path.read_text())
    assert saved["strategy"] == "rsi_dip_v1"
    assert saved["closes"] == 2
    assert saved["win_rate"] == 0.5
    assert saved["profit_factor"] == 2.0
    assert saved["net_pnl"] == 1.0
    assert saved["max_drawdown"] == 1.0
    assert saved["auto_promote"] is False
    assert saved["applied"] is False
    assert saved["report_only"] is True
    assert saved["gates"]["min_trades"] == 50
    assert saved["gates"]["ready"] is False
    assert report["gates"]["ready"] is False
    assert not (tmp_path / "live_mode_override.json").exists()


def test_readiness_module_does_not_touch_the_promoter_or_mode():
    text = (_REPO / "core" / "rsi_dip_readiness.py").read_text()
    assert "paper_to_live_promoter" not in text
    assert "PAPER_PROMOTE_MIN" not in text
    tree = ast.parse(text)
    assigned = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            assigned.extend(getattr(t, "id", "") for t in node.targets)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assigned.append(node.target.id)
    assert "MODE" not in assigned
    assert "PAPER_MODE_LOCKED" not in assigned
    built = build_report([])
    assert built["auto_promote"] is False
    assert built["gates"]["min_pf"] == 1.30
