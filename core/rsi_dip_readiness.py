"""Paper readiness report for the rsi_dip_v1 sleeve. Report only.

Computes closes, win rate, profit factor, net, and max drawdown from the
sleeve's own forward paper trades and writes output/rsi_dip_v1_readiness.json
(and a dashboard copy). The bar matches the Predator promote gate
(>=50 closes, WR>=50%, PF>=1.30) but this module does not import the
promoter, does not change any gate threshold, and does not flip mode.

Confidence fields (expectancy, bootstrap PF 5th percentile, max drawdown,
average hold, and the full-history backtest OOS summary) are attached for
a human. They do not move `gates.ready`.

A ready report is a log line. Nothing here promotes or places an order.
"""
from __future__ import annotations

import json
import logging
import os
import random
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

STRATEGY = "rsi_dip_v1"
MIN_CLOSES = 50
MIN_WIN_RATE = 0.50
MIN_PROFIT_FACTOR = 1.30
_CLOSE_ACTIONS = ("SELL", "CLOSE", "SELL_SHORT")
_ORPHAN_REASONS = {"restart_orphan"}


def status_path() -> Path:
    return Path(os.getenv("RSI_DIP_READINESS_FILE", "output/rsi_dip_v1_readiness.json"))


def backtest_path() -> Path:
    return Path(os.getenv("RSI_DIP_BACKTEST_FILE", "output/rsi_dip_backtest.json"))


def _dashboard_path() -> Path | None:
    """Mirror for the dashboard. Skipped when the report path is overridden (tests)."""
    if os.getenv("RSI_DIP_READINESS_FILE"):
        return None
    root = os.getenv("DASHBOARD_STATE_DIR", "data/dashboard")
    return Path(root) / "rsi_dip_v1_readiness.json"


def _trades_path() -> Path:
    return Path(os.getenv("TRADES_FILE", "output/trades.json"))


def _ts(row: dict) -> float:
    raw = row.get("timestamp") or row.get("time") or row.get("closed_at") or 0
    try:
        if isinstance(raw, (int, float)):
            return float(raw) / (1000.0 if raw > 1e12 else 1.0)
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _pnl(row: dict) -> float | None:
    raw = row.get("pnl_usd")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val != val:  # NaN
        return None
    return val


def is_sleeve_close(row: dict) -> bool:
    """A paper Hyperliquid close that belongs to this sleeve.

    Same exclusions as the Predator gate (live rows, other chains, opens,
    missing or exact-zero PnL, restart orphans, exclude_from_metrics), with
    the strategy filter inverted: only rsi_dip_v1 counts.
    """
    if not isinstance(row, dict) or row.get("is_paper") is not True:
        return False
    chain = str(row.get("chain") or "").strip().lower()
    if chain != "hyperliquid":
        return False
    if str(row.get("action") or "").upper() not in _CLOSE_ACTIONS:
        return False
    if str(row.get("strategy") or "") != STRATEGY:
        return False
    if row.get("exclude_from_metrics"):
        return False
    if str(row.get("reason") or "") in _ORPHAN_REASONS:
        return False
    pnl = _pnl(row)
    if pnl is None or abs(pnl) < 1e-9:
        return False
    return True


def load_closes(path: Path | None = None) -> list[dict]:
    """Sleeve closes, oldest first. Empty when the journal is missing."""
    src = Path(path) if path is not None else _trades_path()
    if not src.exists():
        return []
    try:
        raw = json.loads(src.read_text(encoding="utf-8") or "[]")
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    rows = [row for row in raw if is_sleeve_close(row)]
    rows.sort(key=_ts)
    return rows


def _profit_factor(pnls: list[float]) -> float:
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p < 0))
    if gross_loss > 0:
        return gross_win / gross_loss
    if gross_win > 0:
        return 999.0
    return 0.0


def bootstrap_pf_p5(
    pnls: list[float],
    *,
    n: int = 1000,
    seed: int = 7,
) -> float | None:
    """5th percentile of profit factor across resamples of the same trades.

    None when there are fewer than two trades. The seed is fixed so a report
    can be reproduced. This does not change the point-estimate gate.
    """
    rows = [float(p) for p in pnls]
    if len(rows) < 2 or n < 1:
        return None
    rng = random.Random(seed)
    size = len(rows)
    samples = []
    for _ in range(int(n)):
        draw = [rows[rng.randrange(size)] for _ in range(size)]
        samples.append(_profit_factor(draw))
    samples.sort()
    idx = int(0.05 * (len(samples) - 1))
    return round(samples[idx], 4)


def avg_hold_hours(rows: list[dict]) -> float | None:
    """Mean hours from entry_time to the close timestamp. None if neither side is stamped."""
    holds = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("entry_time"):
            continue
        start = _ts({"timestamp": row.get("entry_time")})
        end = _ts(row)
        if start > 0 and end > start:
            holds.append((end - start) / 3600.0)
    if not holds:
        return None
    return round(sum(holds) / len(holds), 2)


def load_backtest_oos(path: Path | None = None) -> dict | None:
    """OOS headline from the backtest file. None when it has not been run.

    The trade list is not copied. applied stays false. A missing or broken
    file does not fail the readiness report.
    """
    src = Path(path) if path is not None else backtest_path()
    if not src.exists():
        return None
    try:
        raw = json.loads(src.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    oos = raw.get("oos")
    if not isinstance(oos, dict):
        return None
    keys = (
        "trades",
        "win_rate",
        "profit_factor",
        "expectancy_usd",
        "expectancy_pct",
        "net_usd",
        "max_drawdown_usd",
        "bootstrap_pf_p5",
        "avg_hold_hours",
        "notional_usd",
    )
    summary = {key: oos.get(key) for key in keys}
    summary["applied"] = False
    summary["edge_note"] = raw.get("edge_note")
    return summary


def confidence_from_closes(rows: list[dict], pnls: list[float]) -> dict:
    """Extra evidence. Not an input to gates.ready."""
    n = len(pnls)
    expectancy = round(sum(pnls) / n, 4) if n else None
    return {
        "expectancy_per_trade": expectancy,
        "bootstrap_pf_p5": bootstrap_pf_p5(pnls),
        "max_drawdown": max_drawdown(pnls),
        "avg_hold_hours": avg_hold_hours(rows),
        "backtest_oos": load_backtest_oos(),
        "note": (
            "Forward paper closes. backtest_oos is the separate full-history "
            "study when output/rsi_dip_backtest.json exists. Report only."
        ),
    }


def max_drawdown(pnls: list[float]) -> float:
    """Largest peak-to-trough drop of cumulative net PnL, in USD (>= 0)."""
    equity = 0.0
    peak = 0.0
    worst = 0.0
    for pnl in pnls:
        equity += float(pnl)
        if equity > peak:
            peak = equity
        drop = equity - peak
        if drop < worst:
            worst = drop
    return round(abs(worst), 2)


def metrics_from_closes(closes: list[dict]) -> dict:
    """Closes, WR, PF, net, max drawdown. WR/PF rounding matches the Predator gate.

    Dict rows are filtered with is_sleeve_close and ordered oldest-first so a
    raw journal slice and a pre-filtered list produce the same curve.
    """
    rows = [row for row in (closes or []) if isinstance(row, dict) and is_sleeve_close(row)]
    rows.sort(key=_ts)
    pnls = []
    for row in rows:
        pnl = _pnl(row)
        if pnl is None or abs(pnl) < 1e-9:
            continue
        pnls.append(pnl)
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins) if wins else 0.0
    gross_loss = abs(sum(losses)) if losses else 0.0
    if gross_loss > 0:
        pf = round(gross_win / gross_loss, 2)
    elif gross_win > 0:
        pf = 999.0
    else:
        pf = 0.0
    wr = round(len(wins) / n, 3) if n else 0.0
    net = round(sum(pnls), 2) if pnls else 0.0
    trades_ok = n >= MIN_CLOSES
    wr_ok = wr >= MIN_WIN_RATE
    pf_ok = pf >= MIN_PROFIT_FACTOR
    return {
        "closes": n,
        "win_rate": wr,
        "profit_factor": pf,
        "net_pnl": net,
        "max_drawdown": max_drawdown(pnls),
        "gates": {
            "min_trades": MIN_CLOSES,
            "min_wr": MIN_WIN_RATE,
            "min_pf": MIN_PROFIT_FACTOR,
            "trades_ok": trades_ok,
            "wr_ok": wr_ok,
            "pf_ok": pf_ok,
            "ready": trades_ok and wr_ok and pf_ok,
        },
    }


def build_report(closes: list[dict] | None = None) -> dict:
    rows = load_closes() if closes is None else list(closes)
    stats = metrics_from_closes(rows)
    ordered = [row for row in rows if isinstance(row, dict) and is_sleeve_close(row)]
    ordered.sort(key=_ts)
    pnls = []
    for row in ordered:
        pnl = _pnl(row)
        if pnl is None or abs(pnl) < 1e-9:
            continue
        pnls.append(pnl)
    return {
        "strategy": STRATEGY,
        "paper_only": True,
        "report_only": True,
        "auto_promote": False,
        "applied": False,
        "changes_applied": False,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **stats,
        "confidence": confidence_from_closes(ordered, pnls),
    }


def _write(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def publish(closes: list[dict] | None = None) -> dict:
    """Write the report. Logs when the bar is met. Does not promote."""
    report = build_report(closes)
    try:
        _write(status_path(), report)
        mirror = _dashboard_path()
        if mirror is not None and mirror != status_path():
            _write(mirror, report)
    except OSError as exc:
        logger.debug(f"[RSI-DIP] readiness write failed: {exc}")
    gates = report["gates"]
    if gates["ready"]:
        logger.warning(
            "[RSI-DIP] readiness bar met closes=%s wr=%s pf=%s net=%s "
            "max_dd=%s — report only, no promote",
            report["closes"],
            report["win_rate"],
            report["profit_factor"],
            report["net_pnl"],
            report["max_drawdown"],
        )
    else:
        logger.info(
            "[RSI-DIP] readiness closes=%s wr=%s pf=%s net=%s max_dd=%s ready=false",
            report["closes"],
            report["win_rate"],
            report["profit_factor"],
            report["net_pnl"],
            report["max_drawdown"],
        )
    return report
