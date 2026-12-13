"""Live whale-flow monitor on an active Polymarket market.

The whale_flow backtest stays on its (resolved) research market; this module
picks a still-trading market by a fixed, performance-blind rule, holds it until
it resolves (data/polymarket_cache/whale_roll_log.json), and reports the same v2
signal plus the latest large trades on every dashboard refresh.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

from tradingagents.dataflows.polymarket_gamma import (
    GAMMA_BASE,
    fetch_polymarket_daily_ohlcv,
    resolve_market_slug,
)
from tradingagents.dataflows.polymarket_whale import fetch_large_trades_history
from tradingagents.quant.whale_strategy import (
    WhaleStrategyConfig,
    daily_whale_flow,
    whale_execution_detail,
)

MIN_DAYS_TO_RESOLUTION = 90
PROB_BAND = (0.05, 0.95)
SELECTION_CACHE_SECONDS = 3600
PRICE_LOOKBACK_DAYS = 60
MAX_RECENT_TRADES = 25
MIN_TRADE_USD = 500.0

SELECTION_RULE = (
    f"Highest lifetime volume among active Yes/No markets resolving ≥{MIN_DAYS_TO_RESOLUTION} days out "
    f"with Yes priced {PROB_BAND[0]:.0%}–{PROB_BAND[1]:.0%}; held until it resolves, then rolls to the next pick."
)

ROLL_LOG_PATH = Path(__file__).resolve().parents[2] / "data" / "polymarket_cache" / "whale_roll_log.json"

_selection_cache: dict = {"at": 0.0, "market": None}
_roll_cache: dict = {"at": 0.0, "log": None}


def _yes_price(market: dict) -> float | None:
    try:
        outcomes = json.loads(market.get("outcomes") or "[]")
        prices = [float(x) for x in json.loads(market.get("outcomePrices") or "[]")]
    except (TypeError, ValueError):
        return None
    if outcomes != ["Yes", "No"] or not prices:
        return None
    return prices[0]


def _eligible(market: dict) -> bool:
    yes = _yes_price(market)
    if yes is None or not (PROB_BAND[0] <= yes <= PROB_BAND[1]):
        return False
    return bool(market.get("clobTokenIds") and market.get("conditionId"))


def _pick_by_rule(exclude: set[str] | None = None) -> dict | None:
    """Raw SELECTION_RULE pick from Gamma (no stickiness), skipping excluded slugs."""
    exclude = exclude or set()
    end_min = (datetime.now(timezone.utc) + timedelta(days=MIN_DAYS_TO_RESOLUTION)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"active": "true", "closed": "false", "limit": 100, "order": "volumeNum",
              "ascending": "false", "end_date_min": end_min}
    for offset in (0, 100, 200):
        try:
            r = requests.get(f"{GAMMA_BASE}/markets", params={**params, "offset": offset}, timeout=15)
            r.raise_for_status()
            batch = r.json()
        except Exception:
            return None
        if not isinstance(batch, list) or not batch:
            return None
        picked = next((m for m in batch if m.get("slug") not in exclude and _eligible(m)), None)
        if picked:
            return picked
    return None


def load_roll_log() -> list[dict]:
    try:
        return json.loads(ROLL_LOG_PATH.read_text())
    except (OSError, ValueError):
        return []


def _market_resolved(market: dict | None) -> bool:
    if not market:
        return False
    if market.get("closed"):
        return True
    end = str(market.get("endDate") or "")[:10]
    return bool(end) and pd.Timestamp(end) < pd.Timestamp(datetime.now(timezone.utc).date())


def current_roll_log(force: bool = False) -> list[dict]:
    """Roll log with the open segment checked for resolution (hourly); rolls forward when needed."""
    now = time.time()
    if not force and _roll_cache["log"] is not None and now - _roll_cache["at"] < SELECTION_CACHE_SECONDS:
        return _roll_cache["log"]
    log = load_roll_log()
    if log and log[-1].get("end") is None:
        open_seg = log[-1]
        meta = resolve_market_slug(open_seg["slug"])
        if _market_resolved(meta):
            closed_on = str((meta or {}).get("closedTime") or (meta or {}).get("endDate") or "")[:10]
            last_day = pd.Timestamp(closed_on or datetime.now(timezone.utc).date()) - pd.Timedelta(days=1)
            open_seg["end"] = last_day.strftime("%Y-%m-%d")
            nxt = _pick_by_rule(exclude={seg["slug"] for seg in log})
            if nxt:
                log.append(
                    {
                        "slug": nxt["slug"],
                        "start": (last_day + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                        "end": None,
                        "note": "Monitor-rule pick after previous market resolved; held until it resolves.",
                    }
                )
            try:
                ROLL_LOG_PATH.write_text(json.dumps(log, indent=2) + "\n")
            except OSError:
                pass
    _roll_cache.update({"at": now, "log": log})
    return log


def select_monitor_market(force: bool = False) -> dict | None:
    """Open roll-log market (or POLYMARKET_MONITOR_SLUG override), else SELECTION_RULE; cached an hour."""
    override = os.environ.get("POLYMARKET_MONITOR_SLUG", "").strip()
    now = time.time()
    cached = _selection_cache.get("market")
    if not force and cached and now - _selection_cache["at"] < SELECTION_CACHE_SECONDS:
        if not override or cached.get("slug") == override:
            return cached

    if not override:
        log = current_roll_log(force=force)
        if log and log[-1].get("end") is None:
            held = resolve_market_slug(log[-1]["slug"])
            if held and not _market_resolved(held):
                _selection_cache.update({"at": now, "market": held})
                return held

    end_min = (datetime.now(timezone.utc) + timedelta(days=MIN_DAYS_TO_RESOLUTION)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params: dict = {"active": "true", "closed": "false", "limit": 100}
    if override:
        params["slug"] = override
    else:
        params.update({"order": "volumeNum", "ascending": "false", "end_date_min": end_min})

    picked = None
    for offset in (0, 100, 200):
        try:
            r = requests.get(f"{GAMMA_BASE}/markets", params={**params, "offset": offset}, timeout=15)
            r.raise_for_status()
            batch = r.json()
        except Exception:
            break
        if not isinstance(batch, list) or not batch:
            break
        picked = next((m for m in batch if override or _eligible(m)), None)
        if picked or override:
            break

    if picked:
        _selection_cache.update({"at": now, "market": picked})
        return picked
    return cached


def _recent_trade_rows(trades: pd.DataFrame, limit: int = MAX_RECENT_TRADES) -> list[dict]:
    if trades.empty:
        return []
    rows = []
    for _, t in trades.sort_values("timestamp", ascending=False).head(limit).iterrows():
        wallet = str(t.get("wallet") or "")
        rows.append(
            {
                "time_utc": pd.Timestamp(t["timestamp"]).strftime("%Y-%m-%d %H:%M"),
                "side": t.get("side", ""),
                "outcome": t.get("outcome", ""),
                "price": round(float(t.get("price", 0) or 0), 4),
                "cash_usd": round(float(t.get("cash_usd", 0) or 0), 0),
                "trader": (t.get("name") or "") or (wallet[:6] + "…" + wallet[-4:] if len(wallet) > 10 else wallet),
            }
        )
    return rows


def build_whale_monitor(max_trades: int = 2000) -> dict:
    """Current v2 whale signal, daily flow and latest large trades on the monitor market."""
    market = select_monitor_market()
    if not market:
        return {"ok": False, "error": "no eligible active market", "selection_rule": SELECTION_RULE}

    slug = market["slug"]
    today = pd.Timestamp(datetime.now(timezone.utc).date())
    start = (today - pd.Timedelta(days=PRICE_LOOKBACK_DAYS)).strftime("%Y-%m-%d")

    trades = fetch_large_trades_history(
        min_cash_usd=MIN_TRADE_USD,
        market_slug=slug,
        condition_id=market.get("conditionId"),
        max_trades=max_trades,
    )
    ohlcv = fetch_polymarket_daily_ohlcv(slug, start, today.strftime("%Y-%m-%d"))
    prob = ohlcv["Close"].dropna() if not ohlcv.empty else pd.Series(dtype=float)
    if len(prob):
        idx = pd.to_datetime(prob.index)
        prob.index = (idx.tz_convert(None) if idx.tz is not None else idx).normalize()
    yes_now = _yes_price(market)
    if yes_now is not None:
        prob.loc[today] = yes_now
    if prob.empty:
        return {"ok": False, "error": "no price history", "slug": slug, "selection_rule": SELECTION_RULE}
    prob = prob.groupby(level=0).last().sort_index()
    prob = prob.reindex(pd.date_range(prob.index.min(), today, freq="D")).ffill()

    flow = daily_whale_flow(trades).reindex(prob.index).fillna(0) if not trades.empty else pd.DataFrame()
    detail = whale_execution_detail(flow, prob, trades, WhaleStrategyConfig())

    end_date = str(market.get("endDate") or "")[:10]
    days_left = (pd.Timestamp(end_date) - today).days if end_date else None
    return {
        "ok": True,
        "slug": slug,
        "question": market.get("question"),
        "url": f"https://polymarket.com/market/{slug}",
        "end_date": end_date,
        "days_to_resolution": days_left,
        "volume_usd": round(float(market.get("volumeNum") or market.get("volume") or 0), 0),
        "volume_24h_usd": round(float(market.get("volume24hr") or 0), 0),
        "yes_prob": yes_now,
        "as_of_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "selection_rule": SELECTION_RULE,
        "min_trade_usd": MIN_TRADE_USD,
        "detail": detail,
        "recent_trades": _recent_trade_rows(trades),
    }
