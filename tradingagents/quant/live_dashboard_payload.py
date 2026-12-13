"""JSON payload for interactive live strategy dashboard (browser refreshes on each open)."""

from __future__ import annotations

import os
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from tradingagents.dataflows.macro_news import fetch_macro_news_snapshot
from tradingagents.execution.kraken_spot import kraken_health_check
from tradingagents.execution.polymarket_clob import clob_health_check
from tradingagents.quant.barra_risk_factors import (
    BARRA_FACTOR_META,
    barra_display_name,
    barra_factor_attribution,
    load_barra_factor_returns,
)
from tradingagents.quant.all_weather_regime import (
    WORKFLOW_STEPS,
    build_regime_snapshot,
    transaction_costs_json,
)
from tradingagents.quant.hf_manager import BASE_SLEEVE_IDS, equal_weight_allocation, equal_weight_returns, hf_manager_returns
from tradingagents.quant.live_execution import build_live_execution_snapshot
from tradingagents.quant.live_trade_history import build_trade_history_payload
from tradingagents.quant.news_gate import apply_news_gate
from tradingagents.quant.live_portfolio_sim import portfolio_pnl_snapshot, sim_capital, sim_start_date
from tradingagents.quant.live_strategies import collect_strategy_returns, fetch_live_data_bundle
from tradingagents.quant.regime_allocator import blend_returns, regime_dynamic_weights
from tradingagents.quant.regime_models import build_dual_regime_snapshot
from tradingagents.quant.strategy_audit import build_strategy_audit
from tradingagents.quant.strategy_walk_forward import walk_forward_returns
from tradingagents.quant.strategy_catalog import DASHBOARD_VERSION, STRATEGY_CATALOG, StrategySpec
from tradingagents.quant.trading_costs import ROUND_TRIP_BPS
from tradingagents.quant.whale_monitor import SELECTION_RULE, build_whale_monitor, load_roll_log
from tradingagents.quant.whale_strategy import daily_whale_flow, strategy_metrics

NY = ZoneInfo("America/New_York")
DEFAULT_SLUG = "gta-vi-released-before-june-2026"
MAX_EQUITY_POINTS = 500


def _lookback_days() -> int:
    raw = os.environ.get("LIVE_LOOKBACK_DAYS", "620").strip()
    try:
        return max(60, int(raw))
    except ValueError:
        return 620


def _downsample_equity(cum: pd.Series, max_points: int = MAX_EQUITY_POINTS) -> list[dict]:
    if cum.empty:
        return []
    if len(cum) > max_points:
        step = max(1, len(cum) // max_points)
        cum = cum.iloc[::step]
    out = []
    for dt, v in cum.items():
        ts = pd.Timestamp(dt)
        out.append({"t": ts.strftime("%Y-%m-%d"), "v": round(float(v), 6)})
    return out


def _attribution_rows(attr: pd.DataFrame, top_n: int = 12) -> list[dict]:
    if attr.empty:
        return []
    sub = attr[attr["factor"] != "ALPHA"].tail(top_n)
    rows = []
    for _, row in sub.iterrows():
        fid = str(row["factor"])
        rows.append(
            {
                "factor": fid,
                "label": barra_display_name(fid),
                "beta": round(float(row["beta"]), 4),
            }
        )
    return rows


def _tab_from_returns(spec: StrategySpec, r: pd.Series, barra: pd.DataFrame) -> dict:
    r = r.dropna()
    m = strategy_metrics(r)
    attr = barra_factor_attribution(r, barra) if not barra.empty else pd.DataFrame()
    r2 = float(attr.attrs.get("r_squared", 0)) if not attr.empty else 0.0
    cum = (1 + r.fillna(0)).cumprod()
    return {
        "spec": spec,
        "data_ok": True,
        "data_error": None,
        "returns": r,
        "metrics": m,
        "attribution": attr,
        "r2": r2,
        "equity": _downsample_equity(cum),
        "factors": _attribution_rows(attr),
    }


def _placeholder_tab(spec: StrategySpec, error: str | None) -> dict:
    return {
        "spec": spec,
        "data_ok": False,
        "data_error": error or "data unavailable",
        "returns": pd.Series(dtype=float),
        "metrics": strategy_metrics(pd.Series(dtype=float)),
        "attribution": pd.DataFrame(),
        "r2": 0.0,
        "equity": [],
        "factors": [],
    }


def _apply_dynamic_composite(
    returns_map: dict[str, pd.Series],
    barra: pd.DataFrame,
) -> tuple[dict[str, pd.Series], dict[str, float], dict, dict[str, float]]:
    dual = build_dual_regime_snapshot(barra)
    merged_tilt = dual.get("merged_sleeve_tilt", {})
    # Official books keep the GTA research whale sleeve (stable resume / paper PnL).
    # whale_flow_rolled is research-only — see its own tab.
    # Production book: whale + pairs only (matches v2.1 positive PROD metrics).
    prod_weights = regime_dynamic_weights(returns_map, merged_tilt, production_only=True)
    comp = blend_returns(returns_map, prod_weights, min_sleeves=2)
    research_weights = regime_dynamic_weights(returns_map, merged_tilt, production_only=False)
    out = dict(returns_map)
    if len(comp):
        out["live_composite"] = comp

    eq_ret = equal_weight_returns(out)
    if len(eq_ret):
        out["multi_strategy_index"] = eq_ret
    hf_ret, hf_weights = hf_manager_returns(out, merged_tilt)
    if len(hf_ret):
        out["hf_manager_book"] = hf_ret

    return out, prod_weights, dual, research_weights, hf_weights


def _correlation_json(returns_map: dict[str, pd.Series], ids: list[str]) -> dict:
    cols = {k: returns_map[k] for k in ids if k in returns_map and len(returns_map[k])}
    if len(cols) < 2:
        return {}
    df = pd.DataFrame(cols).dropna(how="all").fillna(0)
    if len(df) < 20:
        return {}
    corr = df.corr().fillna(0.0)
    return {a: {b: round(float(corr.loc[a, b]), 3) for b in df.columns} for a in df.columns}


def build_strategy_tab_results(
    start: str,
    end: str,
    slug: str = DEFAULT_SLUG,
    bundle: dict | None = None,
) -> tuple[list[dict], pd.DataFrame, dict[str, str], dict[str, pd.Series], dict[str, float], dict[str, float]]:
    """Build one tab per catalog entry; placeholders when a leg fails."""
    if bundle is None:
        bundle = fetch_live_data_bundle(start, end, slug)
    returns_map, errors = collect_strategy_returns(start, end, slug, bundle=bundle)
    barra = load_barra_factor_returns(start, end)
    returns_map, prod_weights, _dual, research_weights, hf_weights = _apply_dynamic_composite(
        returns_map, barra
    )
    results: list[dict] = []
    for spec in STRATEGY_CATALOG:
        if not spec.runnable:
            continue
        r = returns_map.get(spec.id)
        if r is None or r.dropna().empty:
            err = errors.get(spec.id) or errors.get("whale_flow") or errors.get("pairs_stat_arb")
            results.append(_placeholder_tab(spec, err))
            continue
        results.append(_tab_from_returns(spec, r, barra))
    return results, barra, errors, returns_map, prod_weights, research_weights, hf_weights


def _spot_snapshot(series: pd.Series | None, unit: str = "USD") -> dict:
    if series is None or series.empty:
        return {"price": None, "as_of": None, "chg_1d_pct": None, "unit": unit}
    s = series.dropna().sort_index()
    chg = None
    if len(s) >= 2:
        chg = round(float((s.iloc[-1] / s.iloc[-2] - 1) * 100), 2)
    return {
        "price": round(float(s.iloc[-1]), 6),
        "as_of": str(s.index[-1].date()),
        "chg_1d_pct": chg,
        "unit": unit,
    }


def _safe_whale_monitor() -> dict:
    try:
        return build_whale_monitor()
    except Exception as exc:
        return {"ok": False, "error": str(exc), "selection_rule": SELECTION_RULE}


def _backtest_market_note(bundle: dict, slug: str) -> dict:
    poly = bundle.get("poly", pd.Series(dtype=float))
    trades = bundle.get("trades", pd.DataFrame())
    return {
        "slug": slug,
        "resolved": bool(bundle.get("resolved")),
        "history_start": str(poly.index.min().date()) if len(poly) else None,
        "history_end": str(poly.index.max().date()) if len(poly) else None,
        "n_large_trades": int(len(trades)),
    }


def _monitor_asset_card(monitor: dict, gate: dict, status_fn) -> dict:
    detail = monitor.get("detail") or {}
    raw_sig = float(detail.get("signal") or 0.0)
    gated_sig, reason = apply_news_gate(raw_sig, gate)
    blocks = [c["label"] for c in detail.get("checks", []) if not c.get("ok")]
    yes = monitor.get("yes_prob")
    daily = detail.get("daily_flow") or []
    return {
        "id": "POLY_LIVE",
        "name": monitor.get("question") or monitor.get("slug"),
        "venue": "Polymarket CLOB · live whale monitor",
        "slug": monitor.get("slug"),
        "price": yes,
        "price_pct": round(yes * 100, 2) if yes is not None else None,
        "price_label": "Yes implied prob",
        "as_of": monitor.get("as_of_utc"),
        "chg_1d_pct": None,
        "signal_raw": raw_sig,
        "signal_gated": gated_sig,
        "gate_reason": reason,
        "sleeve": "whale_flow v2 (live monitor)",
        "trade_when": "7d net whale flow ≥ $12k, ≥4 large trades, EMA trend agrees",
        "status": status_fn(raw_sig, gated_sig, blocks),
        "blocking": blocks,
        "data_through": detail.get("trades_through") or (daily[-1]["date"] if daily else None),
    }


def _build_assets_live(
    bundle: dict,
    exec_snap: dict,
    slug: str,
    whale_monitor: dict | None = None,
) -> list[dict]:
    """Per-asset live prices, signals, and when-we-trade hints."""
    poly = bundle.get("poly", pd.Series(dtype=float))
    doge = bundle.get("prices", {}).get("DOGE")
    wif = bundle.get("prices", {}).get("WIF")
    whale = exec_snap.get("whale") or {}
    pairs = exec_snap.get("pairs") or {}
    sig = exec_snap.get("signals") or {}
    raw = exec_snap.get("signals_raw") or {}
    reasons = exec_snap.get("gate_reason") or {}
    gate = exec_snap.get("news_gate") or {}

    poly_snap = _spot_snapshot(poly, "prob")
    if poly_snap["price"] is not None:
        poly_snap["price_pct"] = round(poly_snap["price"] * 100, 2)

    whale_blocks = [c["label"] for c in whale.get("checks", []) if not c.get("ok")]
    pairs_blocks = [c["label"] for c in pairs.get("checks", []) if not c.get("ok")]

    def _status(raw_sig: float, gated_sig: float, blocks: list[str]) -> str:
        if not gate.get("allow_new_trades", True):
            return "blocked_macro"
        if abs(gated_sig) > 0.01:
            return "trade"
        if abs(raw_sig) > 0.01 and abs(gated_sig) < 0.01:
            return "gated"
        if blocks:
            return "wait"
        return "flat"

    resolved = bool(bundle.get("resolved"))
    if whale_monitor and whale_monitor.get("ok"):
        poly_card = _monitor_asset_card(whale_monitor, gate, _status)
    else:
        poly_card = {
            "id": "POLY_GTA",
            "name": "Polymarket GTA" + (" · resolved (backtest market)" if resolved else ""),
            "venue": "Polymarket CLOB",
            "slug": slug,
            "price": poly_snap.get("price"),
            "price_pct": poly_snap.get("price_pct"),
            "price_label": "Yes implied prob",
            "as_of": poly_snap.get("as_of") or whale.get("prob_as_of"),
            "chg_1d_pct": poly_snap.get("chg_1d_pct"),
            "signal_raw": raw.get("POLY_GTA", 0),
            "signal_gated": sig.get("POLY_GTA", 0),
            "gate_reason": reasons.get("POLY_GTA", ""),
            "sleeve": "whale_flow v2",
            "trade_when": "7d net whale flow ≥ $12k, ≥4 large trades, EMA trend agrees",
            "status": "resolved" if resolved else _status(
                float(raw.get("POLY_GTA", 0)), float(sig.get("POLY_GTA", 0)), whale_blocks
            ),
            "blocking": [] if resolved else whale_blocks,
            "data_through": whale.get("trades_through") or poly_snap.get("as_of"),
        }

    return [
        poly_card,
        {
            "id": "DOGE",
            "name": "Dogecoin",
            "venue": "Spot (Yahoo / Kraken / CoinGecko)",
            "price": pairs.get("doge_price"),
            "price_label": "USD",
            "as_of": pairs.get("doge_as_of"),
            "chg_1d_pct": pairs.get("doge_chg_1d_pct"),
            "signal_raw": raw.get("DOGE", 0),
            "signal_gated": sig.get("DOGE", 0),
            "gate_reason": reasons.get("DOGE", ""),
            "sleeve": "pairs_stat_arb v2",
            "trade_when": "Pairs: |z|>2 → long DOGE / short WIF (or opposite)",
            "status": _status(float(raw.get("DOGE", 0)), float(sig.get("DOGE", 0)), pairs_blocks),
            "blocking": pairs_blocks,
            "spread_z": pairs.get("spread_z"),
        },
        {
            "id": "WIF",
            "name": "dogwifhat",
            "venue": "Spot (Yahoo / Kraken / CoinGecko)",
            "price": pairs.get("wif_price"),
            "price_label": "USD",
            "as_of": pairs.get("wif_as_of"),
            "chg_1d_pct": pairs.get("wif_chg_1d_pct"),
            "signal_raw": raw.get("WIF", 0),
            "signal_gated": sig.get("WIF", 0),
            "gate_reason": reasons.get("WIF", ""),
            "sleeve": "pairs_stat_arb v2",
            "trade_when": "Pairs: |z|>2 → hedge leg vs DOGE",
            "status": _status(float(raw.get("WIF", 0)), float(sig.get("WIF", 0)), pairs_blocks),
            "blocking": pairs_blocks,
            "spread_z": pairs.get("spread_z"),
        },
    ]


def _spec_json(spec: StrategySpec) -> dict:
    return {
        "id": spec.id,
        "name": spec.name,
        "category": spec.category,
        "description": spec.description,
        "runnable": spec.runnable,
        "live_production": spec.live_production,
        "reference": spec.reference,
    }


def build_live_payload(
    lookback_days: int | None = None,
    slug: str = DEFAULT_SLUG,
) -> dict:
    if lookback_days is None:
        lookback_days = _lookback_days()
    now = datetime.now(NY)
    end = now.strftime("%Y-%m-%d")
    start = (now - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    as_of = now.strftime("%Y-%m-%d %H:%M %Z")

    bundle = fetch_live_data_bundle(start, end, slug)
    tab_results, barra, fetch_errors, returns_map, prod_weights, research_weights, hf_weights = build_strategy_tab_results(
        start, end, slug, bundle=bundle
    )
    regime_snap = {**build_regime_snapshot(barra), **build_dual_regime_snapshot(barra)}
    strategy_audit = build_strategy_audit(returns_map)
    equal_weights = equal_weight_allocation(returns_map)
    n_base = len(BASE_SLEEVE_IDS)
    eq_frac = round(1.0 / n_base, 4) if n_base else 0.0

    exec_snap = build_live_execution_snapshot(
        bundle["flow"],
        bundle["poly"],
        bundle["prices"].get("DOGE"),
        bundle["prices"].get("WIF"),
        notional_usd=100.0,
        trades=bundle.get("trades"),
    )
    whale_monitor = _safe_whale_monitor()
    assets_live = _build_assets_live(bundle, exec_snap, slug, whale_monitor)
    trade_history = build_trade_history_payload(bundle, exec_snap, as_of, persist=True)
    sig = exec_snap["signals"]
    intents = exec_snap["clob_intents"]
    news_gate = exec_snap["news_gate"]

    news = fetch_macro_news_snapshot()
    ecb_df = news.get("ecb_headlines", pd.DataFrame())
    ecb = ecb_df.to_dict(orient="records") if not ecb_df.empty else []
    fred_rows = []
    for key in ("fred_fed_funds", "fred_cpi"):
        row = news.get(key)
        if row:
            fred_rows.append(row)

    strategies = []
    for res in tab_results:
        spec: StrategySpec = res["spec"]
        m = res["metrics"]
        audit_entry = (strategy_audit.get("entries") or {}).get(spec.id, {})
        audit_m = audit_entry.get("metrics") or {}
        data_ok = bool(res.get("data_ok", True))
        entry = {
            **_spec_json(spec),
            "data_ok": data_ok,
            "data_error": res.get("data_error"),
            "metrics": {
                "win_rate": round(float(m.get("win_rate", 0)), 4),
                "sharpe": round(float(m.get("sharpe", 0)), 4),
                "cagr": round(float(m.get("cagr", 0)), 4),
                "total_return": round(float(m.get("total_return", 0)), 4),
                "max_dd": round(float(m.get("max_dd", 0)), 4),
                "vol_ann": round(float(audit_m.get("vol_ann", 0)), 4),
                "n_trades": int(audit_m.get("n_trades", m.get("n_trades", 0))),
                "turnover": round(float(audit_m.get("turnover", 0)), 4),
                "tc_drag_bps": round(float(audit_m.get("tc_drag_bps", 0)), 1),
            },
            "r2_barra": round(float(res.get("r2", 0)), 4),
            "equity": res["equity"],
            "factors": res["factors"],
        }
        if data_ok and len(res["returns"]):
            entry["start"] = str(res["returns"].index.min().date())
            entry["end"] = str(res["returns"].index.max().date())
            entry["n_days"] = int(len(res["returns"]))
            entry["walk_forward"] = walk_forward_returns(res["returns"])
            entry["sim_pnl"] = portfolio_pnl_snapshot(res["returns"])
        else:
            entry["start"] = None
            entry["end"] = None
            entry["n_days"] = 0
            entry["walk_forward"] = {}
            entry["sim_pnl"] = portfolio_pnl_snapshot(pd.Series(dtype=float))
        strategies.append(entry)

    index_returns = returns_map.get("multi_strategy_index", pd.Series(dtype=float))
    hf_returns = returns_map.get("hf_manager_book", pd.Series(dtype=float))
    portfolio_sim = portfolio_pnl_snapshot(
        index_returns,
        start=sim_start_date(),
        capital=sim_capital(),
    )
    hf_manager_sim = portfolio_pnl_snapshot(
        hf_returns,
        start=sim_start_date(),
        capital=sim_capital(),
    )

    return {
        "dashboard_version": DASHBOARD_VERSION,
        "as_of_ny": as_of,
        "universe": ["POLY_GTA", "DOGE", "WIF"],
        "slug": slug,
        "lookback_start": start,
        "lookback_end": end,
        "lookback_days": lookback_days,
        "metrics_note": (
            f"Tab metrics = backtest over last {lookback_days} calendar days "
            f"({start} → {end}), recomputed on each refresh — not tick-level live PnL."
        ),
        "transaction_costs": transaction_costs_json(),
        "macro_regime": regime_snap,
        "dynamic_weights": prod_weights,
        "dynamic_weights_research": research_weights,
        "allocation": {
            "equal": equal_weights,
            "hf_manager": hf_weights,
            "prod": prod_weights,
            "n_base_sleeves": n_base,
            "equal_weight_fraction": eq_frac,
            "equal_weight_label": f"1/{n_base}",
        },
        "strategy_audit": strategy_audit,
        "strategy_correlation": strategy_audit.get("correlation") or _correlation_json(
            returns_map, list(equal_weights.keys())
        ),
        "portfolio_sim": portfolio_sim,
        "hf_manager_sim": hf_manager_sim,
        "sim_config": {
            "start": sim_start_date(),
            "capital_usd": sim_capital(),
            "note": (
                "Paper book PnL from sim start using Equal-Weight Multi-Strategy Index "
                f"(1/{n_base} per sleeve, {ROUND_TRIP_BPS:.0f} bps RT TC included)."
            ),
        },
        "research_refs": [
            {
                "id": "ab2002",
                "cite": "Ang & Bekaert (2002) JFE — International Asset Allocation with Regime Shifts",
                "pdf": "Markov Regimes - How Regimes Affect Asset Allocation - By Ang and Bekaert.pdf",
                "use": "2-state AB bull/bear → beta scaling",
            },
            {
                "id": "jpm_regime",
                "cite": "JPMorgan AM — Regime-based investing",
                "pdf": "Markov Regimes - JPM Regime-based investing.pdf",
                "use": "4-quadrant growth×inflation sleeve rotation",
            },
            {
                "id": "biz_cycle",
                "cite": "Macro Regimes — Dynamic asset allocation through the business cycle",
                "pdf": "Macro Regimes - Dynamic_Asset_Allocation_Through_the_Business_Cycle.pdf",
                "use": "Stagflation / Goldilocks quadrant tilts",
            },
            {
                "id": "wq101_cs",
                "cite": "Kakushadze (2016) — 101 Formulaic Alphas (WorldQuant)",
                "pdf": "Paper - 101 Alphas - WorldQuant World Quant.pdf",
                "use": "cs_momentum_rank sleeve",
            },
            {
                "id": "wq101_rev",
                "cite": "Lehmann (1990) + WorldQuant Alpha #12 reversal family",
                "pdf": "Paper - 101 Alphas - WorldQuant World Quant.pdf",
                "use": "short_term_reversal sleeve (uncorrelated to 20d TS mom)",
            },
            {
                "id": "moskowitz2012",
                "cite": "Moskowitz, Ooi & Pedersen (2012) — Time series momentum",
                "pdf": "Journal of Financial Economics",
                "use": "ts_momentum_meme sleeve",
            },
            {
                "id": "ang_smart_beta",
                "cite": "Andrew Ang — Smart Beta (BlackRock guide)",
                "pdf": "Smart Beta - Blackrock Guide by Andrew Ang.pdf",
                "use": "vol_risk_parity inverse-vol weights",
            },
            {
                "id": "kelly_xiu_2023",
                "cite": "Kelly & Xiu — Financial Machine Learning (SSRN 4501707)",
                "pdf": "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4501707",
                "use": "ML methodology survey · rl_tensortrade research sleeve",
            },
            {
                "id": "tensortrade",
                "cite": "TensorTrade — open-source RL trading framework (Apache 2.0)",
                "pdf": "https://github.com/tensortrade-org/tensortrade",
                "use": "rl_tensortrade offline training env (py3.12, research only)",
            },
            {
                "id": "lopez_de_prado_afml",
                "cite": "Lopez de Prado — Advances in Financial ML ch.7 (purged CV)",
                "pdf": "MLFinLab methods re-implemented (library is closed-source)",
                "use": "strategy_audit purged walk-forward with embargo",
            },
            {
                "id": "fincept",
                "cite": "Fincept Terminal — 100+ market/macro data connectors (AGPL-3.0)",
                "pdf": "https://github.com/Fincept-Corporation/FinceptTerminal",
                "use": "connector catalog reference for macro regime inputs (not vendored)",
            },
        ],
        "workflow": WORKFLOW_STEPS,
        "assets_live": assets_live,
        "catalog_ids": [s.id for s in STRATEGY_CATALOG if s.runnable],
        "strategies": strategies,
        "fetch_errors": {k: v for k, v in fetch_errors.items() if v},
        "signals": {k: float(v) for k, v in sig.items()},
        "signals_raw": {k: float(v) for k, v in exec_snap["signals_raw"].items()},
        "whale_live": exec_snap["whale"],
        "whale_monitor": whale_monitor,
        "whale_roll_log": load_roll_log(),
        "whale_backtest_market": _backtest_market_note(bundle, slug),
        "pairs_live": exec_snap["pairs"],
        "news_gate": news_gate,
        "gate_reason": exec_snap["gate_reason"],
        "production_strategies": exec_snap["production_strategies"],
        "clob_intents": [asdict(i) for i in intents],
        "sleeve_intents": exec_snap.get("sleeve_intents") or {},
        "sleeve_signals": exec_snap.get("sleeve_signals") or {},
        "notional_per_sleeve_usd": exec_snap.get("notional_per_sleeve_usd"),
        "alpha_sleeves_live": exec_snap.get("alpha_sleeves_live", False),
        "all_intents": [asdict(i) for i in (exec_snap.get("all_intents") or intents)],
        "trade_history": trade_history,
        "clob_health": clob_health_check(),
        "kraken_health": kraken_health_check(),
        "news": {
            "fred_api_configured": bool(news.get("fred_api_configured")),
            "ecb": ecb,
            "fred": fred_rows,
        },
        "barra_factor_meta": {
            k: {"title": v["title"], "proxy": v["proxy"], "group": v["group"]}
            for k, v in BARRA_FACTOR_META.items()
        },
    }
