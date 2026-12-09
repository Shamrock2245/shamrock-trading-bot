"""Full-history rsi_dip_v1 backtest. Report only.

Reuses the live signal, stop, and exit decisions (entry_signal, atr_stop_price,
exit_reason, rsi_path, atr_path) and the same stop-block rule
(stop_block_reason_pure, rsi_rearmed). It does not write cooldown state, does
not edit env, and does not import the promote gate.

Costs match paper: taker fee both sides, 5 bps adverse slippage both sides,
and hourly funding (a long pays a positive rate). Dollar figures use one
position at the live notional cap so a trade's PnL is comparable to a
full-size paper fill. Profit factor does not depend on that notional.

Walk-forward here does not search parameters. The rules are frozen. A trade
is out-of-sample when its entry falls in a test window.
"""
from __future__ import annotations

from typing import Optional

from core.rsi_dip_readiness import bootstrap_pf_p5, max_drawdown
from core.rsi_dip_v1 import (
    ATR_PERIOD,
    EXIT_STOP,
    MAX_CONCURRENT,
    RSI_ENTRY,
    RSI_EXIT,
    SLIPPAGE_PER_SIDE,
    TAKER_FEE_PER_SIDE,
    adverse_entry_price,
    adverse_exit_price,
    atr_path,
    atr_stop_price,
    cooldown_hours,
    entry_signal,
    exit_reason,
    funding_between,
    net_pnl_usd,
    rearm_level,
    rsi_path,
    rsi_rearmed,
    stop_block_reason_pure,
)
from core.walk_forward_tuner import HOUR_MS, iter_folds

# Live per-position notional cap (margin × leverage). PF and win rate are
# invariant to this; expectancy and drawdown are in dollars at this size.
NOTIONAL_USD = 350.0
MIN_COIN_OOS_TRADES = 8
MIN_BARS = 40


def _bars(raw, now_ms: Optional[int]) -> list[dict]:
    out = []
    seen = set()
    for candle in raw or []:
        if not isinstance(candle, dict):
            continue
        try:
            bar = {
                "t": int(candle["t"]),
                "o": float(candle["o"]),
                "h": float(candle["h"]),
                "l": float(candle["l"]),
                "c": float(candle["c"]),
            }
        except (KeyError, TypeError, ValueError):
            continue
        if min(bar["o"], bar["h"], bar["l"], bar["c"]) <= 0 or bar["h"] < bar["l"]:
            continue
        close_ms = candle.get("T")
        try:
            bar["T"] = int(close_ms) if close_ms else bar["t"] + HOUR_MS - 1
        except (TypeError, ValueError):
            bar["T"] = bar["t"] + HOUR_MS - 1
        if bar["T"] <= bar["t"]:
            bar["T"] = bar["t"] + HOUR_MS - 1
        if now_ms is not None and bar["T"] >= int(now_ms):
            continue
        if bar["t"] in seen:
            continue
        seen.add(bar["t"])
        out.append(bar)
    out.sort(key=lambda b: b["t"])
    return out


def _rates(raw) -> list[tuple[int, float]]:
    out = []
    for row in raw or []:
        try:
            if isinstance(row, dict):
                ts = int(row.get("time") or row.get("t"))
                if "funding" in row:
                    rate = float(row["funding"])
                else:
                    rate = float(row["fundingRate"])
            else:
                ts = int(row[0])
                rate = float(row[1])
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        out.append((ts, rate))
    out.sort()
    return out


def _books(candles_by_coin: dict, now_ms: Optional[int]) -> dict:
    books = {}
    for coin, raw in (candles_by_coin or {}).items():
        bars = _bars(raw, now_ms)
        if len(bars) < max(MIN_BARS, ATR_PERIOD + 2):
            continue
        closes = [b["c"] for b in bars]
        books[str(coin).upper()] = {
            "bars": bars,
            "rsi": rsi_path(closes),
            "atr": atr_path([b["h"] for b in bars], [b["l"] for b in bars], closes),
        }
    return books


def bar_close_ms(bar: dict) -> int:
    """Nominal end of the 1h bar.

    Hyperliquid sets T to t + 1h - 1ms. Holding time uses the hour boundary,
    so a position opened at a bar open reaches 12.0 hours on the bar that
    closes that boundary instead of one bar later.
    """
    start = int(bar["t"])
    boundary = start + HOUR_MS
    try:
        raw = int(bar.get("T") or 0)
    except (TypeError, ValueError):
        raw = 0
    if raw <= start:
        return boundary
    return raw if raw > boundary else boundary


def decide_exit(bar: dict, rsi, pos: dict) -> Optional[tuple[str, float, int]]:
    """Live exit_reason, then the fill. Stop uses the bar low as the mark.

    A gap through the stop fills at the worse of the stop and the open, and
    the exit time is the open (the position did not see this hour's funding
    settlement). An intrabar stop and an RSI or time exit are marked at the
    hour boundary.
    """
    close_ms = bar_close_ms(bar)
    held = (close_ms - int(pos["entry_ms"])) / HOUR_MS
    reason = exit_reason(
        rsi=rsi,
        held_hours=held,
        mark=float(bar["l"]),
        stop=pos.get("stop"),
    )
    if reason is None:
        return None
    if reason == EXIT_STOP:
        stop = float(pos["stop"])
        raw = min(stop, float(bar["o"]))
        fill = adverse_exit_price(raw)
        exit_ms = int(bar["t"]) if float(bar["o"]) <= stop else close_ms
        return reason, fill, exit_ms
    return reason, adverse_exit_price(float(bar["c"])), close_ms


def _close(coin: str, pos: dict, fill: float, reason: str, exit_ms: int, rates, notional: float) -> dict:
    entry_ms = int(pos["entry_ms"])
    fund = funding_between(rates, entry_ms, int(exit_ms))
    costs = net_pnl_usd(float(pos["entry"]), float(fill), notional, fund)
    return {
        "coin": coin,
        "entry_ms": entry_ms,
        "exit_ms": int(exit_ms),
        "entry": float(pos["entry"]),
        "exit": float(fill),
        "reason": reason,
        "ret": costs["net_ret"],
        "pnl_usd": costs["net_usd"],
        "price_usd": costs["price_usd"],
        "fee_usd": costs["fee_usd"],
        "funding_usd": costs["funding_usd"],
        "funding_sum": fund,
        "hold_hours": (int(exit_ms) - entry_ms) / HOUR_MS,
    }


def simulate(
    candles_by_coin: dict,
    funding_by_coin: Optional[dict] = None,
    *,
    max_concurrent: int = MAX_CONCURRENT,
    cooldown_h: Optional[float] = None,
    rearm: Optional[float] = None,
    notional: float = NOTIONAL_USD,
    now_ms: Optional[int] = None,
) -> list[dict]:
    """Capped long-only book. Signal on the closed bar, fill the next open.

    At each open the book only knows the previous close. A stop that gaps
    through that open frees a slot before new entries. Intrabar stops, RSI
    exits, and the time stop are known later in the bar, so they do not free
    a slot for another fill at the same open. Does not call note_stop_out.
    Open positions at the end of the series are not forced out.
    """
    if cooldown_h is None:
        cooldown_h = cooldown_hours()
    if rearm is None:
        rearm = rearm_level()
    cool_h = float(cooldown_h)
    rearm_v = float(rearm)
    cap = max(1, int(max_concurrent))
    books = _books(candles_by_coin, now_ms)
    if not books:
        return []
    rates_by_coin = {
        str(coin).upper(): _rates((funding_by_coin or {}).get(coin) or (funding_by_coin or {}).get(str(coin).upper()))
        for coin in books
    }
    # Also accept funding keyed exactly as the candle key before uppercasing.
    for coin in books:
        if rates_by_coin.get(coin):
            continue
        for key, raw in (funding_by_coin or {}).items():
            if str(key).upper() == coin and raw:
                rates_by_coin[coin] = _rates(raw)
                break
    times = sorted({bar["t"] for book in books.values() for bar in book["bars"]})
    loc = {coin: {bar["t"]: i for i, bar in enumerate(book["bars"])} for coin, book in books.items()}
    positions: dict[str, dict] = {}
    blocked: dict[str, dict] = {}
    trades: list[dict] = []

    def _record_exit(coin: str, pos: dict, reason: str, fill: float, exit_ms: int) -> None:
        trades.append(_close(coin, pos, fill, reason, exit_ms, rates_by_coin.get(coin) or [], notional))
        if reason == EXIT_STOP:
            blocked[coin] = {"stopped_at": exit_ms / 1000.0, "rearmed": False}
        del positions[coin]

    for t in times:
        # Rearm from the previous close. That print is known at this open.
        if rearm_v > 0:
            for coin, book in books.items():
                state = blocked.get(coin)
                if not state or state.get("rearmed") or coin in positions:
                    continue
                i = loc[coin].get(t)
                if i is None or i < 1:
                    continue
                prev = book["bars"][i - 1]
                if bar_close_ms(prev) / 1000.0 <= float(state.get("stopped_at") or 0):
                    continue
                if rsi_rearmed(book["rsi"][i - 1], rearm_v):
                    state["rearmed"] = True

        # Stops that gap through this open free the slot before new entries.
        for coin, book in books.items():
            i = loc[coin].get(t)
            pos = positions.get(coin)
            if i is None or pos is None or int(pos["entry_t"]) >= t:
                continue
            bar = book["bars"][i]
            stop = pos.get("stop")
            if stop is None or float(bar["o"]) > float(stop):
                continue
            fill = adverse_exit_price(min(float(stop), float(bar["o"])))
            _record_exit(coin, pos, EXIT_STOP, fill, int(bar["t"]))

        pending = []
        if len(positions) < cap:
            for coin, book in books.items():
                if coin in positions:
                    continue
                i = loc[coin].get(t)
                if i is None or i < 1:
                    continue
                prev = book["bars"][i - 1]
                if t - prev["t"] > int(HOUR_MS * 1.5):
                    continue
                rsi_prev = book["rsi"][i - 1]
                atr_prev = book["atr"][i - 1]
                if not entry_signal(rsi_prev) or atr_prev is None or float(atr_prev) <= 0:
                    continue
                state = blocked.get(coin)
                if stop_block_reason_pure(state, t / 1000.0, cool_h=cool_h, rearm=rearm_v):
                    continue
                if state and not stop_block_reason_pure(state, t / 1000.0, cool_h=cool_h, rearm=rearm_v):
                    blocked.pop(coin, None)
                pending.append((float(rsi_prev), coin, float(atr_prev), i))
            pending.sort()
        for _rsi_prev, coin, atr_prev, i in pending:
            if len(positions) >= cap:
                break
            bar = books[coin]["bars"][i]
            fill = adverse_entry_price(float(bar["o"]))
            stop = atr_stop_price(fill, atr_prev)
            if stop is None:
                continue
            positions[coin] = {
                "entry": fill,
                "stop": stop,
                "entry_t": t,
                "entry_ms": int(bar["t"]),
            }

        # Rest of the bar. These exits cannot admit another entry at this open.
        for coin, book in list(books.items()):
            i = loc[coin].get(t)
            pos = positions.get(coin)
            if i is None or pos is None:
                continue
            bar = book["bars"][i]
            if int(pos["entry_t"]) > t:
                continue
            decided = decide_exit(bar, book["rsi"][i], pos)
            if decided is None:
                continue
            reason, exit_fill, exit_ms = decided
            # A pre-existing gap stop was already filled at this open.
            if int(pos["entry_t"]) < t and reason == EXIT_STOP and exit_ms == int(bar["t"]):
                continue
            _record_exit(coin, pos, reason, exit_fill, exit_ms)

    trades.sort(key=lambda row: (row["exit_ms"], row["entry_ms"], row["coin"]))
    return trades


def span_ms(candles_by_coin: dict, now_ms: Optional[int] = None) -> tuple[int, int]:
    books = _books(candles_by_coin, now_ms)
    stamps = [bar["t"] for book in books.values() for bar in book["bars"]]
    if not stamps:
        return 0, 0
    return min(stamps), max(stamps) + HOUR_MS


def split_walk_forward(
    trades: list[dict],
    start_ms: int,
    end_ms: int,
    train_days: int,
    test_days: int,
) -> tuple[list[dict], list[dict], list[tuple[int, int, int]]]:
    """OOS = entry inside a test window. Earlier train-only entries are in-sample.

    A trade that sits in a later fold's train window is still OOS if an earlier
    test window already contained it. The tail after the last test window is
    neither.
    """
    folds = list(iter_folds(int(start_ms), int(end_ms), int(train_days), int(test_days)))
    test_windows = [(train_end, test_end) for _start, train_end, test_end in folds]
    train_windows = [(train_start, train_end) for train_start, train_end, _end in folds]
    oos: list[dict] = []
    ins: list[dict] = []
    for trade in trades:
        entry = int(trade["entry_ms"])
        if any(start <= entry < end for start, end in test_windows):
            oos.append(trade)
        elif any(start <= entry < end for start, end in train_windows):
            ins.append(trade)
    return oos, ins, folds


def summarize(trades: list[dict], *, notional: float = NOTIONAL_USD, bootstrap_n: int = 2000) -> dict:
    ordered = sorted(trades, key=lambda row: (int(row["exit_ms"]), str(row["coin"])))
    pnls = [float(row["pnl_usd"]) for row in ordered]
    rets = [float(row["ret"]) for row in ordered]
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        pf = gross_win / gross_loss
    elif gross_win > 0:
        pf = 999.0
    else:
        pf = 0.0
    holds = [float(row["hold_hours"]) for row in ordered]
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / n, 4) if n else 0.0,
        "profit_factor": round(pf, 4),
        "expectancy_usd": round(sum(pnls) / n, 4) if n else 0.0,
        "expectancy_pct": round(sum(rets) / n, 6) if n else 0.0,
        "net_usd": round(sum(pnls), 2) if n else 0.0,
        "max_drawdown_usd": max_drawdown(pnls),
        "bootstrap_pf_p5": bootstrap_pf_p5(pnls, n=bootstrap_n),
        "avg_hold_hours": round(sum(holds) / n, 2) if n else None,
        "notional_usd": notional,
        "funding_usd": round(sum(float(row.get("funding_usd") or 0) for row in ordered), 2),
        "fee_usd": round(sum(float(row.get("fee_usd") or 0) for row in ordered), 2),
    }


def edge_note(oos: dict) -> str:
    """Plain sentence. A point-estimate profit with a sub-1 bootstrap is not robust."""
    n = int(oos.get("trades") or 0)
    if n == 0:
        return "No out-of-sample trades, so there is no evidence of an edge."
    pf = float(oos.get("profit_factor") or 0)
    exp = float(oos.get("expectancy_usd") or 0)
    p5 = oos.get("bootstrap_pf_p5")
    if exp > 0 and pf > 1 and p5 is not None and float(p5) >= 1:
        return (
            "Out-of-sample expectancy is positive after fees, slippage, and funding, "
            "and the bootstrap 5th-percentile profit factor is at least 1."
        )
    if exp > 0 and pf > 1:
        return (
            "The out-of-sample point estimate is profitable after costs, but the "
            "bootstrap 5th-percentile profit factor is under 1, so the edge is not robust."
        )
    return (
        "The out-of-sample edge does not hold after taker fees, slippage, and funding."
    )


def _coin_rows(
    candles_by_coin: dict,
    funding_by_coin: dict,
    *,
    start: int,
    end: int,
    train_days: int,
    test_days: int,
    ban: set[str],
    notional: float,
    now_ms: Optional[int],
    cooldown_h: float,
    rearm: float,
) -> list[dict]:
    """One-coin books, so a name is scored on its own signals rather than the queue."""
    rows = []
    for coin in sorted(candles_by_coin):
        trades = simulate(
            {coin: candles_by_coin[coin]},
            funding_by_coin,
            max_concurrent=1,
            cooldown_h=cooldown_h,
            rearm=rearm,
            notional=notional,
            now_ms=now_ms,
        )
        oos, _ins, _folds = split_walk_forward(trades, start, end, train_days, test_days)
        stats = summarize(oos, notional=notional, bootstrap_n=200)
        rows.append({
            "coin": str(coin).upper(),
            "hard_banned": str(coin).upper() in ban,
            "oos_trades": stats["trades"],
            "win_rate": stats["win_rate"],
            "profit_factor": stats["profit_factor"],
            "expectancy_usd": stats["expectancy_usd"],
            "expectancy_pct": stats["expectancy_pct"],
            "net_usd": stats["net_usd"],
            "max_drawdown_usd": stats["max_drawdown_usd"],
            "avg_hold_hours": stats["avg_hold_hours"],
        })
    rows.sort(key=lambda row: (-float(row["expectancy_usd"]), row["coin"]))
    return rows


def recommend(per_coin: list[dict], *, min_trades: int = MIN_COIN_OOS_TRADES) -> dict:
    """Coins with enough independent OOS trades and positive OOS expectancy.

    Hard-banned names are excluded even when they would qualify. applied is
    false: nothing writes RSI_DIP_UNIVERSE.
    """
    picked = [
        row for row in per_coin
        if not row.get("hard_banned")
        and int(row.get("oos_trades") or 0) >= int(min_trades)
        and float(row.get("expectancy_usd") or 0) > 0
    ]
    picked.sort(key=lambda row: (-float(row["expectancy_usd"]), row["coin"]))
    coins = [row["coin"] for row in picked]
    return {
        "applied": False,
        "changes_applied": False,
        "auto_promote": False,
        "coins": coins,
        "env_value": ",".join(coins),
        "min_oos_trades": int(min_trades),
        "rule": (
            "Independent of the 5-name cap: out-of-sample trades >= min_oos_trades "
            "and expectancy_usd > 0 after taker fees, slippage, and funding. "
            "Hard-banned coins are excluded."
        ),
    }


def build_report(
    candles_by_coin: dict,
    funding_by_coin: Optional[dict] = None,
    *,
    ban: Optional[set[str]] = None,
    allow: Optional[set[str]] = None,
    train_days: int = 60,
    test_days: int = 20,
    max_concurrent: int = MAX_CONCURRENT,
    min_coin_oos: int = MIN_COIN_OOS_TRADES,
    notional: float = NOTIONAL_USD,
    now_ms: Optional[int] = None,
    cooldown_h: Optional[float] = None,
    rearm: Optional[float] = None,
    funding_unknown: Optional[set[str]] = None,
) -> dict:
    """Headline OOS is the capped book on every non-banned coin with candles.

    The current allowlist is scored separately. The recommendation uses
    per-coin books so the concurrent cap does not decide which names look good.
    Coins in funding_unknown are left out of every scored book. An empty
    funding list is a successful lookup with no prints, which is a real zero.
    """
    ban_set = {str(c).upper() for c in (ban or set())}
    allow_set = {str(c).upper() for c in (allow or set())}
    unknown = {str(c).upper() for c in (funding_unknown or set())}
    funding = funding_by_coin or {}
    if cooldown_h is None:
        cooldown_h = cooldown_hours()
    if rearm is None:
        rearm = rearm_level()
    scored_candles = {
        str(coin).upper(): candles
        for coin, candles in (candles_by_coin or {}).items()
        if str(coin).upper() not in unknown
    }
    tradable = {
        coin: candles
        for coin, candles in scored_candles.items()
        if coin not in ban_set
    }
    start, end = span_ms(tradable, now_ms)
    portfolio = simulate(
        tradable, funding,
        max_concurrent=max_concurrent,
        cooldown_h=cooldown_h,
        rearm=rearm,
        notional=notional,
        now_ms=now_ms,
    )
    oos, ins, folds = split_walk_forward(portfolio, start, end, train_days, test_days)
    oos_stats = summarize(oos, notional=notional)
    allow_candles = {coin: tradable[coin] for coin in allow_set if coin in tradable}
    allow_trades = simulate(
        allow_candles, funding,
        max_concurrent=max_concurrent,
        cooldown_h=cooldown_h,
        rearm=rearm,
        notional=notional,
        now_ms=now_ms,
    )
    allow_oos, _allow_is, _allow_folds = split_walk_forward(
        allow_trades, start, end, train_days, test_days,
    )
    per_coin = _coin_rows(
        {**tradable, **{
            coin: candles
            for coin, candles in scored_candles.items()
            if coin in ban_set
        }},
        funding,
        start=start,
        end=end,
        train_days=train_days,
        test_days=test_days,
        ban=ban_set,
        notional=notional,
        now_ms=now_ms,
        cooldown_h=float(cooldown_h),
        rearm=float(rearm),
    )
    # Portfolio breakdown (the capped book) so the headline trades add up.
    by_coin: dict[str, list] = {}
    for trade in oos:
        by_coin.setdefault(trade["coin"], []).append(trade)
    portfolio_by_coin = []
    for coin, rows in sorted(by_coin.items()):
        stats = summarize(rows, notional=notional, bootstrap_n=200)
        portfolio_by_coin.append({
            "coin": coin,
            "oos_trades": stats["trades"],
            "win_rate": stats["win_rate"],
            "profit_factor": stats["profit_factor"],
            "expectancy_usd": stats["expectancy_usd"],
            "net_usd": stats["net_usd"],
        })
    recommendation = recommend(per_coin, min_trades=min_coin_oos)
    picked = {
        coin: tradable[coin] for coin in recommendation["coins"] if coin in tradable
    }
    picked_trades = simulate(
        picked, funding,
        max_concurrent=max_concurrent,
        cooldown_h=cooldown_h,
        rearm=rearm,
        notional=notional,
        now_ms=now_ms,
    ) if picked else []
    picked_oos, _picked_is, _picked_folds = split_walk_forward(
        picked_trades, start, end, train_days, test_days,
    )
    note = edge_note(oos_stats)
    return {
        "strategy": "rsi_dip_v1",
        "applied": False,
        "changes_applied": False,
        "auto_promote": False,
        "paper_only": True,
        "report_only": True,
        "edge_note": note,
        "costs": {
            "taker_fee_per_side": TAKER_FEE_PER_SIDE,
            "slippage_per_side": SLIPPAGE_PER_SIDE,
            "funding": "fundingHistory hourly rate summed while the long is open; positive rate is a cost",
            "funding_complete": not unknown,
        },
        "funding_unavailable": sorted(unknown),
        "rules": {
            "rsi_entry": RSI_ENTRY,
            "rsi_exit": RSI_EXIT,
            "atr_mult": 3.0,
            "max_hold_hours": 12.0,
            "cooldown_hours": float(cooldown_h),
            "rearm_rsi": float(rearm),
            "max_concurrent": int(max_concurrent),
            "notional_usd": notional,
        },
        "folds": {
            "train_days": int(train_days),
            "test_days": int(test_days),
            "n_folds": len(folds),
            "start_ms": start,
            "end_ms": end,
        },
        "universe": {
            "coins_with_candles": len(_books(candles_by_coin, now_ms)),
            "coins_scored": len(_books(scored_candles, now_ms)),
            "headline_excludes_hard_ban": True,
            "funding_unavailable_excluded": True,
            "hard_banned_with_candles": sorted(
                str(c).upper() for c in (candles_by_coin or {}) if str(c).upper() in ban_set
            ),
        },
        "oos": oos_stats,
        "in_sample": summarize(ins, notional=notional, bootstrap_n=400),
        "oos_current_allowlist": summarize(allow_oos, notional=notional, bootstrap_n=400),
        "oos_recommended_book": summarize(picked_oos, notional=notional, bootstrap_n=400),
        "oos_recommended_book_note": (
            "Coins were chosen for a positive expectancy on this same out-of-sample "
            "window. The capped book replays that window. It is not a fresh test of the selection."
        ),
        "per_coin_portfolio": portfolio_by_coin,
        "per_coin": per_coin,
        "recommendation": recommendation,
    }
