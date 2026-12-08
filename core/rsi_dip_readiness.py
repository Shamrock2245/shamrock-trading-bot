"""Paper readiness report for the rsi_dip_v1 sleeve. Report only.

Computes closes, win rate, profit factor, net, and max drawdown from the
sleeve's own forward paper trades and writes output/rsi_dip_v1_readiness.json
(and a dashboard copy). The bar matches the Predator promote gate
(>=50 closes, WR>=50%, PF>=1.30) but this module does not import the
promoter, does not change any gate threshold, and does not flip mode.

A ready report is a log line. Nothing here promotes or places an order.
"""
from __future__ import annotations

import json
import logging
import os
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
    return {
        "strategy": STRATEGY,
        "paper_only": True,
        "report_only": True,
        "auto_promote": False,
        "applied": False,
        "changes_applied": False,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **stats,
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
