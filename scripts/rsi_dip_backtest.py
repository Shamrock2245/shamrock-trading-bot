#!/usr/bin/env python3
"""Full-history rsi_dip_v1 backtest. Writes a report and stops.

    python3 scripts/rsi_dip_backtest.py
    python3 scripts/rsi_dip_backtest.py --max-coins 3   # smoke fetch

Pulls public Hyperliquid 1h candles (candleSnapshot, up to ~5000 bars) and
fundingHistory for every listed perp, caches them under data/candles (gitignored),
and runs the live rsi_dip_v1 rules. The JSON recommendation has applied=false.
This does not edit .env, MODE, or the promote gate, and it does not trade.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest.hl_data import (  # noqa: E402
    fetch_candles,
    fetch_funding_history,
    read_cache,
    write_cache,
    list_perp_coins,
)
from core.rsi_dip_backtest import NOTIONAL_USD, build_report  # noqa: E402

HOUR_MS = 3_600_000
MAX_BARS = 5000


def _funding_path(cache: Path, name: str) -> Path:
    safe = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "-"))
    return cache / f"{safe}_funding.json"


def _load_funding(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "[]")
    except (OSError, json.JSONDecodeError):
        return []
    return raw if isinstance(raw, list) else []


def _save_funding(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows), encoding="utf-8")
    tmp.replace(path)


def _enough(rows: list[dict], start_ms: int) -> bool:
    if len(rows) < 40:
        return False
    try:
        newest = max(int(row["t"]) for row in rows)
    except (KeyError, TypeError, ValueError):
        return False
    return newest >= start_ms and len(rows) >= 500


def load_market(cache: Path, *, refresh: bool, max_coins: int | None) -> tuple[dict, dict, list[str]]:
    """Return (candles by UPPER coin, funding by UPPER coin, api failures)."""
    listed = list_perp_coins()
    if max_coins is not None:
        listed = listed[: max(0, int(max_coins))]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - MAX_BARS * HOUR_MS
    candles: dict[str, list] = {}
    funding: dict[str, list] = {}
    funding_unknown: list[str] = []
    failed: list[str] = []
    cache.mkdir(parents=True, exist_ok=True)
    for i, row in enumerate(listed, start=1):
        coin = row["coin"]
        name = row["name"]
        cached = read_cache(name, "1h", cache)
        if not cached and name != coin:
            cached = read_cache(coin, "1h", cache)
        use_cache = cached and not refresh and _enough(cached, start_ms)
        try:
            if use_cache:
                bars = cached
            else:
                fresh = fetch_candles(name, "1h", start_ms, now_ms, pause=0.15)
                bars = fresh or cached
                if fresh:
                    write_cache(name, "1h", fresh, cache)
        except Exception as exc:
            print(f"[rsi-dip-backtest] candles {name} failed: {exc}", flush=True)
            failed.append(name)
            bars = cached
        if bars:
            candles[coin] = [b for b in bars if int(b.get("t") or 0) >= start_ms - HOUR_MS]
        fpath = _funding_path(cache, name)
        cached_f = _load_funding(fpath)
        try:
            if cached_f and not refresh and len(cached_f) >= 24:
                rates = cached_f
            else:
                rates = fetch_funding_history(name, start_ms, now_ms, pause=0.15)
                if rates:
                    _save_funding(fpath, rates)
                elif cached_f:
                    rates = cached_f
        except Exception as exc:
            print(f"[rsi-dip-backtest] funding {name} failed: {exc}", flush=True)
            failed.append(f"FUNDING {name}")
            rates = cached_f if cached_f else None
        if rates is None:
            # No cache and the lookup failed. Do not treat that as zero funding.
            funding_unknown.append(coin)
        else:
            funding[coin] = rates
        if i % 10 == 0 or i == len(listed):
            print(
                f"[rsi-dip-backtest] {i}/{len(listed)} {name} "
                f"bars={len(candles.get(coin) or [])} funding={len(funding.get(coin) or [])}",
                flush=True,
            )
    return candles, funding, funding_unknown, failed


def main() -> int:
    parser = argparse.ArgumentParser(description="rsi_dip_v1 full-history backtest (report only)")
    parser.add_argument("--out", default="output/rsi_dip_backtest.json")
    parser.add_argument("--cache", default="data/candles")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--max-coins", type=int, default=None)
    args = parser.parse_args()
    candles, funding, funding_unknown, failed = load_market(
        Path(args.cache), refresh=args.refresh, max_coins=args.max_coins,
    )
    from core.predator_v1 import allowlist, hard_ban
    report = build_report(
        candles,
        funding,
        ban=hard_ban(),
        allow=allowlist(),
        notional=NOTIONAL_USD,
        now_ms=int(time.time() * 1000),
        funding_unknown=set(funding_unknown),
    )
    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    report["fetch_failures"] = failed
    report["coins_fetched"] = sorted(candles)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    tmp.replace(out)
    oos = report["oos"]
    print(report["edge_note"], flush=True)
    print(
        f"OOS trades={oos['trades']} WR={oos['win_rate']} PF={oos['profit_factor']} "
        f"expectancy=${oos['expectancy_usd']} bootstrap_p5={oos['bootstrap_pf_p5']} "
        f"maxDD=${oos['max_drawdown_usd']}",
        flush=True,
    )
    rec = report["recommendation"]
    print(f"recommended ({len(rec['coins'])}, applied={rec['applied']}): {rec['env_value']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
