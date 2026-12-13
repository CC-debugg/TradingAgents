"""Tests for sticky whale-monitor roll log."""

from __future__ import annotations

import json

from tradingagents.quant.whale_monitor import ROLL_LOG_PATH, load_roll_log, select_monitor_market


def test_roll_log_starts_with_gta_then_open_monitor():
    log = load_roll_log()
    assert len(log) >= 2
    assert log[0]["slug"] == "gta-vi-released-before-june-2026"
    assert log[0]["end"] == "2026-05-31"
    assert log[-1]["end"] is None
    assert log[-1]["start"] == "2026-06-01"


def test_roll_log_file_is_valid_json():
    raw = json.loads(ROLL_LOG_PATH.read_text())
    assert isinstance(raw, list)
    assert all("slug" in row and "start" in row for row in raw)


def test_select_monitor_market_holds_open_roll_segment():
    log = load_roll_log()
    market = select_monitor_market(force=True)
    assert market is not None
    assert market["slug"] == log[-1]["slug"]
