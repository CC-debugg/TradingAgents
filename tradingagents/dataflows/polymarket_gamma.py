"""Polymarket public market data (Gamma + CLOB APIs).

Used as a lightweight fallback when NautilusTrader is not installed.
See: https://docs.polymarket.com/ and Polymarket/agent-skills market-data.md
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated

import pandas as pd
import requests

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
PRICES_HISTORY_URL = "https://data-api.polymarket.com/v2/prices-history"


def _parse_date(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d")


def resolve_market_slug(slug: str) -> dict | None:
    """Return Gamma market metadata for a URL slug (open or resolved)."""
    slug = slug.strip()
    if not slug:
        return None
    # Gamma omits resolved markets unless closed=true is passed explicitly.
    for extra in ({}, {"closed": "true"}):
        try:
            r = requests.get(
                f"{GAMMA_BASE}/markets",
                params={"slug": slug, "limit": 1, **extra},
                timeout=15,
            )
            r.raise_for_status()
            markets = r.json()
            if isinstance(markets, list) and markets:
                return markets[0]
        except Exception:
            continue
    return None


def _parse_clob_token_ids(market: dict) -> list[str]:
    raw = market.get("clobTokenIds")
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            ids = json.loads(raw)
        except json.JSONDecodeError:
            return []
    else:
        ids = raw
    return [str(x) for x in ids] if isinstance(ids, list) else []


def clob_outcome_token_ids(market: dict) -> tuple[str | None, str | None]:
    """Return (yes_token_id, no_token_id) from Gamma market metadata."""
    ids = _parse_clob_token_ids(market)
    if not ids:
        return None, None
    yes_id = ids[0]
    no_id = ids[1] if len(ids) > 1 else None
    return yes_id, no_id


def market_order_options(market: dict) -> dict[str, str | bool]:
    tick = market.get("orderPriceMinTickSize") or market.get("minimum_tick_size") or "0.01"
    return {
        "tick_size": str(tick),
        "neg_risk": bool(market.get("negRisk") or market.get("neg_risk") or False),
    }


def _yes_token_id(market: dict) -> str | None:
    yes_id, _ = clob_outcome_token_ids(market)
    return yes_id


def fetch_polymarket_daily_ohlcv(
    market_slug: Annotated[str, "Polymarket market URL slug"],
    start_date: Annotated[str, "Start date yyyy-mm-dd"],
    end_date: Annotated[str, "End date yyyy-mm-dd"],
) -> pd.DataFrame:
    """Daily OHLCV from Data API v2 price history (Yes outcome, 0–1 probability scale)."""
    _parse_date(start_date)
    _parse_date(end_date)

    market = resolve_market_slug(market_slug)
    if not market:
        return pd.DataFrame()

    token_id = _yes_token_id(market)
    if not token_id:
        return pd.DataFrame()

    # CLOB /prices-history was retired (HTTP 410). Data API v2 caps start/end at 15 days,
    # so pull the full daily series and filter locally.
    params: dict = {"token_id": token_id, "interval": "max", "bucket_seconds": 86400, "limit": 10000}
    history: list = []
    try:
        for _ in range(10):
            r = requests.get(PRICES_HISTORY_URL, params=params, timeout=20)
            r.raise_for_status()
            payload = r.json()
            history.extend(payload.get("data") or [])
            cursor = (payload.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
            params["cursor"] = cursor
    except Exception:
        return pd.DataFrame()
    if not history:
        return pd.DataFrame()

    rows = []
    for pt in history:
        ts = pt.get("timestamp")
        price = pt.get("price")
        if ts is None or price is None:
            continue
        rows.append(
            {
                "Datetime": pd.to_datetime(int(ts), unit="s", utc=True),
                "Price": float(price),
            }
        )
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows).sort_values("Datetime")
    df = df[(df["Datetime"] >= pd.Timestamp(start_date, tz="UTC")) &
            (df["Datetime"] < pd.Timestamp(end_date, tz="UTC") + pd.Timedelta(days=1))]
    if df.empty:
        return pd.DataFrame()

    daily = df.set_index("Datetime").resample("1D").agg(
        Open=("Price", "first"),
        High=("Price", "max"),
        Low=("Price", "min"),
        Close=("Price", "last"),
    ).dropna()
    if daily.empty:
        return daily
    daily.index = daily.index.tz_convert(None)
    return daily.loc[start_date:end_date]


def get_polymarket_data_online(
    symbol: Annotated[str, "POLY:slug or POLYMARKET:slug"],
    start_date: Annotated[str, "Start date yyyy-mm-dd"],
    end_date: Annotated[str, "End date yyyy-mm-dd"],
) -> str:
    """CSV string compatible with other dataflow vendors."""
    upper = symbol.upper()
    if upper.startswith("POLY:") or upper.startswith("POLYMARKET:"):
        slug = symbol.split(":", 1)[1].strip()
    else:
        slug = symbol.strip()

    if not slug:
        return "Invalid Polymarket symbol. Use POLY:<market-slug>."

    ohlcv = fetch_polymarket_daily_ohlcv(slug, start_date, end_date)
    if ohlcv.empty:
        return (
            f"No Polymarket CLOB data for '{slug}' between {start_date} and {end_date}."
        )

    header = f"# Polymarket (Gamma/CLOB) data for {slug}\n"
    header += f"# Total records: {len(ohlcv)}\n"
    header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
    return header + ohlcv.to_csv()
