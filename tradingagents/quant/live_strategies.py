"""Collect daily returns for production strategies (live pipeline)."""

from __future__ import annotations

import os
import time

import pandas as pd

from tradingagents.dataflows.polymarket_gamma import fetch_polymarket_daily_ohlcv
from tradingagents.dataflows.polymarket_whale import (
    DEFAULT_CONDITION_IDS,
    fetch_large_trades_history,
    fetch_market_meta,
)
from tradingagents.quant.alpha_sleeves import (
    cross_sectional_momentum_returns,
    poly_mean_reversion_returns,
    short_term_reversal_returns,
    ts_momentum_meme_returns,
    vol_risk_parity_meme_returns,
)
from tradingagents.quant.pairs_stat_arb import pairs_spread_returns_v2
from tradingagents.quant.rl_sleeve import load_rl_sleeve_returns
from tradingagents.quant.polymarket_strategy import StrategyConfig, load_universe_prices
from tradingagents.quant.whale_monitor import current_roll_log, load_roll_log
from tradingagents.quant.whale_strategy import (
    WhaleStrategyConfig,
    backtest_whale_strategy,
    daily_whale_flow,
    whale_flow_signal_v2,
)

DEFAULT_SLUG = "gta-vi-released-before-june-2026"
POLY_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "polymarket_cache",
)


def live_market_slug() -> str:
    """POLYMARKET_MARKET_SLUG from .env, else dashboard default (GTA)."""
    return os.environ.get("POLYMARKET_MARKET_SLUG", "").strip() or DEFAULT_SLUG


def _max_trades() -> int:
    raw = os.environ.get("LIVE_MAX_TRADES", "8000").strip()
    try:
        return max(500, int(raw))
    except ValueError:
        return 8000


def _prob_from_trades(trades: pd.DataFrame) -> pd.Series:
    if trades.empty:
        return pd.Series(dtype=float)
    df = trades.copy()
    df["date"] = pd.to_datetime(df["timestamp"]).dt.tz_convert(None).dt.normalize()
    yes = df[df["outcome"].str.upper() == "YES"].groupby("date")["price"].last()
    no = df[df["outcome"].str.upper() == "NO"].groupby("date")["price"].last()
    idx = pd.date_range(df["date"].min(), df["date"].max(), freq="D")
    yes = yes.reindex(idx).ffill()
    no = no.reindex(idx).ffill()
    prob = yes.copy()
    prob[prob.isna()] = (1.0 - no[prob.isna()]).clip(0, 1)
    return prob.dropna()


def _load_cached_trades(slug: str) -> pd.DataFrame:
    """Frozen large-trade history for resolved markets (API fallback)."""
    path = os.path.join(POLY_CACHE_DIR, f"{slug}_trades.csv")
    if not os.path.exists(path):
        return pd.DataFrame()
    trades = pd.read_csv(path)
    trades["timestamp"] = pd.to_datetime(trades["timestamp"], utc=True)
    trades["outcome"] = trades["outcome"].fillna("").astype(str)
    return trades


def _clean_returns(out: dict[str, pd.Series]) -> dict[str, pd.Series]:
    cleaned: dict[str, pd.Series] = {}
    for k, s in out.items():
        if s is None or len(s) == 0:
            continue
        s = s.copy()
        s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
        s = s.groupby(s.index).sum()
        if len(s) > 5000:
            s = s.iloc[-5000:]
        cleaned[k] = s.dropna()
    return cleaned


def fetch_live_data_bundle(
    start: str,
    end: str,
    slug: str | None = None,
) -> dict:
    """Single network pass shared by strategy tabs and execution snapshot."""
    slug = slug or live_market_slug()
    errors: dict[str, str] = {}
    cfg = StrategyConfig(start=start, end=end)

    prices: dict[str, pd.Series] = {}
    try:
        prices = load_universe_prices(cfg)
        for sym in ("DOGE", "WIF"):
            if sym not in prices:
                errors[sym] = "price fetch failed (Yahoo/CoinGecko/Kraken); retry refresh"
    except Exception as exc:
        errors["prices"] = str(exc)

    meta: dict = {}
    try:
        meta = fetch_market_meta(slug) or {}
    except Exception as exc:
        errors["market_meta"] = str(exc)

    cid = meta.get("conditionId") or DEFAULT_CONDITION_IDS.get(slug, "")
    trades = pd.DataFrame()
    try:
        trades = fetch_large_trades_history(
            min_cash_usd=500,
            market_slug=slug,
            condition_id=cid or None,
            max_trades=_max_trades(),
        )
    except Exception as exc:
        errors["trades"] = str(exc)

    resolved = bool(meta.get("closed"))
    if trades.empty:
        cached = _load_cached_trades(slug)
        if len(cached):
            trades = cached
            resolved = True
            errors.pop("trades", None)

    poly = pd.Series(dtype=float)
    # Resolved markets: CLOB mids collapse to sub-cent ticks near expiry, so price the
    # sleeve off ≥$500 executed trades instead (the series all published metrics use).
    if not resolved:
        try:
            ohlcv = fetch_polymarket_daily_ohlcv(slug, start, end)
            poly = ohlcv["Close"].dropna() if not ohlcv.empty else pd.Series(dtype=float)
        except Exception as exc:
            errors["ohlcv"] = str(exc)

    if poly.empty and not trades.empty:
        try:
            poly = _prob_from_trades(trades)
        except Exception as exc:
            errors["poly_from_trades"] = str(exc)

    if len(poly):
        poly.index = pd.to_datetime(poly.index).tz_localize(None).normalize()

    flow = pd.DataFrame()
    if len(trades) and len(poly):
        try:
            flow = daily_whale_flow(trades).reindex(poly.index).fillna(0)
        except Exception as exc:
            errors["whale_flow"] = str(exc)

    return {
        "prices": prices,
        "trades": trades,
        "poly": poly,
        "flow": flow,
        "errors": errors,
        "resolved": resolved,
        "slug": slug,
        "start": start,
        "end": end,
    }


ROLL_WARMUP_DAYS = 60
ROLL_MAX_TRADES = 20000
_roll_segment_cache: dict[tuple[str, str], tuple[float, pd.Series]] = {}


def _roll_segment_returns(slug: str, seg_start: str, seg_end: str) -> pd.Series:
    """Whale v2 returns on one roll-log market, flat before seg_start (entry pays TC)."""
    key = (slug, seg_end)
    hit = _roll_segment_cache.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    meta = fetch_market_meta(slug) or {}
    trades = fetch_large_trades_history(
        min_cash_usd=500,
        market_slug=slug,
        condition_id=meta.get("conditionId") or None,
        max_trades=ROLL_MAX_TRADES,
    )
    if meta.get("closed") and len(trades):
        prob = _prob_from_trades(trades)
    else:
        warm = (pd.Timestamp(seg_start) - pd.Timedelta(days=ROLL_WARMUP_DAYS)).strftime("%Y-%m-%d")
        ohlcv = fetch_polymarket_daily_ohlcv(slug, warm, seg_end)
        prob = ohlcv["Close"].dropna() if not ohlcv.empty else pd.Series(dtype=float)
    if prob.empty or trades.empty:
        return pd.Series(dtype=float)
    prob.index = pd.to_datetime(prob.index).tz_localize(None).normalize()
    prob = prob.groupby(level=0).last().sort_index()
    cfg = WhaleStrategyConfig()
    flow = daily_whale_flow(trades).reindex(prob.index).fillna(0)
    sig = whale_flow_signal_v2(flow, prob, cfg)
    sig[sig.index < pd.Timestamp(seg_start)] = 0.0
    ret, _ = backtest_whale_strategy(prob, sig, fee_bps=cfg.fee_bps)
    ret = ret.loc[seg_start:seg_end].fillna(0.0)
    _roll_segment_cache[key] = (time.time(), ret)
    return ret


def rolled_whale_returns(research: pd.Series, end: str) -> tuple[pd.Series, list[dict]]:
    """
    Book-level whale sleeve: research-market returns through its roll-log end,
    then whale v2 on each subsequent monitor market (whale_roll_log.json).
    """
    log = current_roll_log()
    if len(log) < 2 or research.empty:
        return research, log
    parts = [research.loc[: log[0]["end"]]]
    for seg in log[1:]:
        seg_end = seg.get("end") or end
        if pd.Timestamp(seg["start"]) > pd.Timestamp(end):
            break
        try:
            parts.append(_roll_segment_returns(seg["slug"], seg["start"], min(seg_end, end)))
        except Exception:
            continue
    rolled = pd.concat([p for p in parts if len(p)]).sort_index()
    return rolled[~rolled.index.duplicated(keep="last")], log


def collect_strategy_returns(
    start: str,
    end: str,
    slug: str | None = None,
    bundle: dict | None = None,
) -> tuple[dict[str, pd.Series], dict[str, str]]:
    slug = slug or live_market_slug()
    if bundle is None:
        bundle = fetch_live_data_bundle(start, end, slug)

    errors = dict(bundle.get("errors", {}))
    prices = bundle["prices"]
    poly = bundle["poly"]
    trades = bundle["trades"]
    flow = bundle["flow"]
    out: dict[str, pd.Series] = {}

    if len(trades) and len(poly) and not flow.empty:
        try:
            v2_cfg = WhaleStrategyConfig()
            sig_v2 = whale_flow_signal_v2(flow, poly, v2_cfg)
            wr_v2, _ = backtest_whale_strategy(poly, sig_v2, fee_bps=v2_cfg.fee_bps)
            out["whale_flow"] = wr_v2
        except Exception as exc:
            errors["whale_flow"] = str(exc)
        log = load_roll_log()
        if "whale_flow" in out and log and log[0]["slug"] == slug:
            try:
                out["whale_flow_rolled"], _ = rolled_whale_returns(out["whale_flow"], end)
            except Exception as exc:
                errors["whale_flow_rolled"] = str(exc)
    else:
        errors.setdefault("whale_flow", "missing Polymarket trades or price series")

    doge = prices.get("DOGE")
    wif = prices.get("WIF")
    if doge is not None and wif is not None:
        try:
            out["pairs_stat_arb"] = pairs_spread_returns_v2(doge, wif)
        except Exception as exc:
            errors["pairs_stat_arb"] = str(exc)
        try:
            out["ts_momentum_meme"] = ts_momentum_meme_returns(doge, wif)
        except Exception as exc:
            errors["ts_momentum_meme"] = str(exc)
        try:
            out["vol_risk_parity"] = vol_risk_parity_meme_returns(doge, wif)
        except Exception as exc:
            errors["vol_risk_parity"] = str(exc)
        try:
            out["cs_momentum_rank"] = cross_sectional_momentum_returns(doge, wif)
        except Exception as exc:
            errors["cs_momentum_rank"] = str(exc)
        try:
            out["short_term_reversal"] = short_term_reversal_returns(doge, wif)
        except Exception as exc:
            errors["short_term_reversal"] = str(exc)
    else:
        errors.setdefault("pairs_stat_arb", "missing DOGE or WIF prices")

    if len(poly):
        try:
            out["poly_mean_reversion"] = poly_mean_reversion_returns(poly)
        except Exception as exc:
            errors["poly_mean_reversion"] = str(exc)

    # Offline-trained RL research sleeve (TensorTrade track) — research tab only,
    # never joins the Equal Index or PROD book (not in BASE_SLEEVE_IDS).
    rl = load_rl_sleeve_returns(start, end)
    if len(rl):
        out["rl_tensortrade"] = rl
    else:
        errors.setdefault(
            "rl_tensortrade",
            "RL sleeve not trained yet — run integrations/rl_tensortrade/train_rl_sleeve.py (py3.12 env)",
        )

    return _clean_returns(out), errors


def latest_signals(cfg: StrategyConfig, prices: dict[str, pd.Series], poly: pd.Series) -> dict[str, float]:
    from tradingagents.quant.live_execution import build_live_execution_snapshot

    slug = live_market_slug()
    meta = fetch_market_meta(slug) or {}
    cid = meta.get("conditionId") or DEFAULT_CONDITION_IDS.get(slug, "")
    trades = fetch_large_trades_history(
        min_cash_usd=500, market_slug=slug, condition_id=cid or None, max_trades=_max_trades()
    )
    flow = daily_whale_flow(trades) if not trades.empty else pd.DataFrame()
    if not poly.empty and not flow.empty:
        flow = flow.reindex(pd.to_datetime(poly.index).normalize()).fillna(0)
    snap = build_live_execution_snapshot(flow, poly, prices.get("DOGE"), prices.get("WIF"))
    return snap["signals"]
