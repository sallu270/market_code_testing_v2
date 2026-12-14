from __future__ import annotations

import atexit
import csv
import io
import json
import logging
import queue
import signal
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
import urllib.error
import urllib.parse
import urllib.request

import os
from pathlib import Path

from candle_builder import OneMinuteCandleBuilder
from config import IST, load_settings
from database import MarketDatabase
from stock_screener import NIFTY_50_STOCKS, StockScreener
from strategy_engine import GapEntryStrategyEngine
from upstox_feed import DualUpstoxFeed, UpstoxFeed

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
LOGGER = logging.getLogger("phase1")

settings = load_settings()
database = MarketDatabase(settings.db_path)
strategy_engine = GapEntryStrategyEngine(
    database=database,
    base_dir=settings.db_path.parent,
    access_token=settings.access_token,
)
strategy_engine.on_alert = lambda a: publish("alert", a)
stock_screener = StockScreener(
    base_dir=settings.db_path.parent,
    access_token=settings.access_token,
)

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.config["TEMPLATES_AUTO_RELOAD"] = True

@app.after_request
def add_cache_headers(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

subscribers: set[queue.Queue[dict[str, Any]]] = set()
subscribers_lock = threading.RLock()
shutdown_event = threading.Event()
_shutdown_lock = threading.Lock()
_shutdown_done = False
shutdown_event = threading.Event()
_shutdown_lock = threading.Lock()
_shutdown_done = False
recent_ticks: deque[dict[str, Any]] = deque(maxlen=settings.ui_tick_limit)
latest_status: dict[str, Any] = {
    "state": "starting",
    "message": "Application is starting.",
    "connected": False,
    "timestamp_ms": int(time.time() * 1000),
}

def publish(event_type: str, payload: dict[str, Any]) -> None:
    event = {
        "type": event_type,
        "payload": payload,
        "server_timestamp_ms": int(time.time() * 1000),
    }

    dead_queues: list[queue.Queue[dict[str, Any]]] = []

    with subscribers_lock:
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(event)
            except queue.Full:
                dead_queues.append(subscriber)

        for subscriber in dead_queues:
            subscribers.discard(subscriber)

def handle_status(status: dict[str, Any]) -> None:
    global latest_status
    latest_status = status
    LOGGER.info("%s: %s", status["state"], status["message"])
    publish("status", status)
    if status.get("state") in ("disconnected", "error") and not status.get("connected") and hasattr(strategy_engine, "add_alert"):
        alert = strategy_engine.add_alert("FEED_LOST", f"Feed disconnected: {status.get('message', 'WebSocket offline')}", level="ERROR")
        publish("alert", alert)

def handle_candle(candle: dict[str, Any]) -> None:
    publish("candle", candle)

candle_builder = OneMinuteCandleBuilder(
    database=database,
    on_candle=handle_candle,
)

def handle_tick(tick: dict[str, Any]) -> None:
    try:
        database.enqueue_tick(tick)
        recent_ticks.appendleft(tick)
        publish("tick", tick)
        candle_builder.process_tick(tick)

        trade = strategy_engine.on_tick(tick)
        if trade:
            publish("strategy_trade", trade)
            publish("strategy_update", {"today_trades": getattr(strategy_engine, "today_trades_count", 0)})
    except Exception:
        LOGGER.exception("Failed to store or aggregate a market tick.")

# Dual/Triple WebSocket Feed (Upstox Plus Plan allows up to 5 concurrent connections, 1,500 full keys/socket):
# Socket 1 (indices-feed): 3 Indices spot/futures + 66 index basket options + dynamic ITM strikes
# Socket 2 & 3 (stocks-feed / stocks-feed-2): 50 NIFTY EQ spots + up to 1,100 stock basket options
initial_index_keys = list(settings.instrument_keys)
initial_stock_keys = [s["key"] for s in NIFTY_50_STOCKS]

feed = DualUpstoxFeed(
    settings=settings,
    on_tick=handle_tick,
    on_status=handle_status,
    classifier=strategy_engine.classify_instrument,
    index_keys=initial_index_keys,
    stock_keys=initial_stock_keys,
)
strategy_engine.set_feed(feed)

def candle_housekeeping() -> None:
    while not shutdown_event.is_set():
        try:
            candle_builder.close_stale_candles()
        except Exception:
            if not shutdown_event.is_set():
                LOGGER.exception("Candle housekeeping failed.")
        if shutdown_event.wait(1.0):
            break

housekeeping_thread = threading.Thread(
    target=candle_housekeeping,
    name="candle-housekeeping",
    daemon=True,
)
housekeeping_thread.start()

def fetch_option_chain_data(
    instrument_key: str, expiry_date: str = ""
) -> tuple[int, Any, float | None, list[dict[str, Any]], str]:
    if not settings.access_token:
        return 400, "UPSTOX_ACCESS_TOKEN is missing", None, [], ""

    encoded_key = urllib.parse.quote(instrument_key, safe="|")
    if not expiry_date:
        try:
            exp_url = f"https://api.upstox.com/v2/option/contract?instrument_key={encoded_key}"
            status, exp_payload = _fetch_upstox_json(exp_url, settings.access_token)
            if status == 200 and isinstance(exp_payload, dict):
                contracts = exp_payload.get("data") or []
                expiries = sorted(list({c["expiry"] for c in contracts if c.get("expiry")}))
                if expiries:
                    expiry_date = expiries[0]
        except Exception:
            pass

    if not expiry_date:
        return 400, "expiry_date is required", None, [], ""

    try:
        url = f"https://api.upstox.com/v2/option/chain?instrument_key={encoded_key}&expiry_date={expiry_date}"
        status, payload = _fetch_upstox_json(url, settings.access_token)
        if status != 200 or not isinstance(payload, dict):
            return status, payload, None, [], expiry_date

        data = payload.get("data") or []
        spot_price = None
        for item in data:
            if item.get("underlying_spot_price"):
                spot_price = item.get("underlying_spot_price")
                break

        return status, payload, spot_price, data, expiry_date
    except Exception as exc:
        return 500, str(exc), None, [], expiry_date

def strategy_schedule_worker() -> None:
    """
    Clock driver and coordinator for Opening Gap Entry Strategy (NIFTY 50).
    Drives schedule checkpoints (09:14:55 lock, 09:15:00 arm, 15:15:00 square-off).
    Preloads option chain once on startup.
    Broadcasts live strategy status to SSE clients.
    """
    LOGGER.info("Opening Gap Entry Strategy schedule worker started.")
    time.sleep(2)
    # Preload contracts once at startup for all 3 indices + 50 NIFTY stocks
    if settings.configured and settings.access_token:
        for ukey in ["NSE_INDEX|Nifty 50", "NSE_INDEX|Nifty Bank", "BSE_INDEX|SENSEX"]:
            try:
                strategy_engine.load_contracts_if_needed(ukey)
            except Exception as exc:
                LOGGER.warning("Startup contract load failed for %s: %s", ukey, exc)
        if hasattr(strategy_engine, "plan_all_stocks"):
            try:
                strategy_engine.plan_all_stocks()
            except Exception as exc:
                LOGGER.warning("Startup stock planning failed: %s", exc)
        LOGGER.info("Gap Entry Strategy contracts preloaded across indices & NIFTY 50 stocks.")

    last_broadcast_ms = 0
    while not shutdown_event.is_set():
        try:
            now_dt = strategy_engine.exchange_now_dt() if hasattr(strategy_engine, "exchange_now_dt") else datetime.now(IST)
            now_time = now_dt.strftime("%H:%M:%S")

            if strategy_engine.enabled:
                # Dynamic planning for indices & 50 stocks before 09:14:55 lock
                if hasattr(strategy_engine, "plan_all_indices"):
                    strategy_engine.plan_all_indices()
                if hasattr(strategy_engine, "plan_all_stocks"):
                    strategy_engine.plan_all_stocks()

                # Lock at 09:14:55
                if "09:14:55" <= now_time < "09:15:00":
                    if hasattr(strategy_engine, "lock_all_indices"):
                        strategy_engine.lock_all_indices()
                    elif strategy_engine.state in ("SETUP", "PLANNING"):
                        strategy_engine.lock_contracts()
                    if hasattr(strategy_engine, "lock_all_stocks"):
                        strategy_engine.lock_all_stocks()

                # Snapshot at 09:15:00–09:15:05: Arm Strategy 1 FIRST (zero contention), then capture Strategy 2 baselines
                elif "09:15:00" <= now_time < "09:15:05":
                    if hasattr(strategy_engine, "arm_all_indices"):
                        strategy_engine.arm_all_indices()
                    elif strategy_engine.state in ("LOCKED", "DATA_COLLECTION", "PLANNING", "SETUP"):
                        strategy_engine.state = "ARMED"
                    if hasattr(strategy_engine, "snapshot_all_indices"):
                        strategy_engine.snapshot_all_indices()
                    elif not getattr(strategy_engine, "snapshot_taken", False):
                        strategy_engine.take_snapshot()
                    if hasattr(strategy_engine, "snapshot_all_stocks"):
                        strategy_engine.snapshot_all_stocks()

                # From 09:15:05: Strategy 2 evaluation window active across all 53 underlyings (1s cadence)
                elif now_time >= getattr(strategy_engine, "entry_start_time", "09:15:05"):
                    if hasattr(strategy_engine, "snapshot_all_indices"):
                        strategy_engine.snapshot_all_indices()
                    elif not getattr(strategy_engine, "snapshot_taken", False):
                        strategy_engine.take_snapshot()
                    if hasattr(strategy_engine, "arm_all_indices"):
                        strategy_engine.arm_all_indices()
                    elif strategy_engine.state in ("LOCKED", "DATA_COLLECTION"):
                        strategy_engine.state = "ARMED"
                    if hasattr(strategy_engine, "snapshot_all_stocks"):
                        strategy_engine.snapshot_all_stocks()
                    if hasattr(strategy_engine, "arm_all_stocks"):
                        strategy_engine.arm_all_stocks()

                    # Periodic evaluation across active underlyings (indices & stocks)
                    if now_time < "15:30:00" and hasattr(strategy_engine, "evaluate_all_active_underlyings"):
                        strategy_engine.evaluate_all_active_underlyings()

                # Phase 3 Alerts: 14:45 Cutoff alert
                if "14:45:00" <= now_time < "14:46:00" and "CUTOFF_1445" not in getattr(strategy_engine, "_alert_flags", set()):
                    strategy_engine._alert_flags.add("CUTOFF_1445")
                    alert = strategy_engine.add_alert("NO_ENTRY_AFTER_1445", "14:45 Cutoff: No new trade entries allowed for today.", level="WARNING")
                    publish("alert", alert)

                # Phase 3 Alerts: 15:10 Warning alert (5 minutes to square-off)
                if "15:10:00" <= now_time < "15:11:00" and "WARNING_1510" not in getattr(strategy_engine, "_alert_flags", set()):
                    strategy_engine._alert_flags.add("WARNING_1510")
                    alert = strategy_engine.add_alert("WARNING_1510", "15:10 Warning: 5 minutes until mandatory 15:15:00 square-off.", level="WARNING")
                    publish("alert", alert)

                # Phase 3 Alerts: Stale data check (> 60 seconds without ticks during market hours)
                if "09:15:00" <= now_time <= "15:30:00" and hasattr(strategy_engine, "last_tick_time"):
                    if time.time() - strategy_engine.last_tick_time > 60:
                        if "STALE_DATA" not in getattr(strategy_engine, "_alert_flags", set()):
                            strategy_engine._alert_flags.add("STALE_DATA")
                            alert = strategy_engine.add_alert("STALE_DATA", "Stale data: No market ticks received for >60s.", level="WARNING")
                            publish("alert", alert)
                    else:
                        if "STALE_DATA" in getattr(strategy_engine, "_alert_flags", set()):
                            strategy_engine._alert_flags.discard("STALE_DATA")

                # Reset daily flags before 09:14:00
                if now_time < "09:14:00":
                    strategy_engine._watchlist_built_today = False
                    strategy_engine._momentum_csv_exported_today = False

                # EOD square-off at 15:15:00 by clock (strictly at live bid)
                if now_time >= "15:15:00":
                    if hasattr(strategy_engine, "squareoff_all_indices_1515"):
                        strategy_engine.squareoff_all_indices_1515()
                    elif strategy_engine.state == "HOLDING":
                        strategy_engine.manual_exit(reason="SQUAREOFF_1515")
                    if hasattr(strategy_engine, "squareoff_all_stocks_1515"):
                        strategy_engine.squareoff_all_stocks_1515()

                    # Auto-export Indices Momentum Log CSV cleanly once all trades are cut at 15:15:00+
                    if not getattr(strategy_engine, "_momentum_csv_exported_today", False) and hasattr(strategy_engine, "export_indices_momentum_csv"):
                        try:
                            csv_out = strategy_engine.export_indices_momentum_csv(trade_date=now_dt.strftime("%Y-%m-%d"))
                            strategy_engine._momentum_csv_exported_today = True
                            if csv_out:
                                LOGGER.info("15:15:00 EOD Auto-Exported Indices Momentum CSV: %s", csv_out)
                        except Exception as exc:
                            LOGGER.warning("Could not auto-export indices momentum CSV: %s", exc)

                    # 3:15 PM EOD Watchlist Build (Dr. Vijay Bhilwade Specification)
                    # Evaluates all 50 constituent stocks and records next day's top 10 stocks
                    if "15:15:00" <= now_time <= "15:30:00" and not getattr(strategy_engine, "_watchlist_built_today", False):
                        try:
                            LOGGER.info("15:15:00 EOD: Scanning all 50 constituent stocks to record tomorrow's Top Watchlist...")
                            wl = stock_screener.build_tomorrow_watchlist()
                            strategy_engine._watchlist_built_today = True
                            if hasattr(strategy_engine, "load_stock_configs"):
                                strategy_engine.load_stock_configs()
                            LOGGER.info(
                                "15:15:00 EOD Tomorrow Watchlist recorded: %d Bullish, %d Bearish",
                                len(wl.get("top_bullish", [])), len(wl.get("top_bearish", []))
                            )
                        except Exception as e:
                            LOGGER.warning("Could not auto-generate watchlist: %s", e)

            # Periodic SSE status broadcast (every 1.5 seconds)
            cur_ms = int(time.time() * 1000)
            if cur_ms - last_broadcast_ms >= 1500:
                publish("strategy_update", strategy_engine.get_status())
                last_broadcast_ms = cur_ms

        except Exception:
            if not shutdown_event.is_set():
                LOGGER.exception("Error in strategy schedule worker loop")
        # High-precision 50ms tick polling around 09:14:50 - 09:15:10 (exchange clock aligned) for instant Strategy 1 arming
        now_hms = (strategy_engine.exchange_now_dt() if hasattr(strategy_engine, "exchange_now_dt") else datetime.now(IST)).strftime("%H:%M:%S")
        if shutdown_event.wait(0.05 if "09:14:50" <= now_hms <= "09:15:10" else 0.5):
            break

strategy_worker_thread = threading.Thread(
    target=strategy_schedule_worker,
    name="strategy-schedule-worker",
    daemon=True,
)
strategy_worker_thread.start()

if settings.configured:
    feed.start()
else:
    handle_status(
        {
            "state": "configuration_required",
            "message": (
                "Add UPSTOX_ACCESS_TOKEN and UPSTOX_INSTRUMENT_KEYS to .env, "
                "then restart the application."
            ),
            "connected": False,
            "timestamp_ms": int(time.time() * 1000),
        }
    )

@app.get("/")
def index() -> Any:
    """Renders the high-performance OI Conditions Dashboard."""
    return render_template("index.html")

@app.get("/api/dashboard-data")
def api_dashboard_data() -> Response:
    """Aggregates all live data required for the OI Conditions Dashboard."""
    st = strategy_engine.get_status()

    # 1. Indices summary
    indices_out = []
    for ukey in ["NSE_INDEX|Nifty 50", "NSE_INDEX|Nifty Bank", "BSE_INDEX|SENSEX"]:
        idx_st = strategy_engine.index_underlyings.get(ukey, {})
        if not idx_st:
            continue
        spot = float(idx_st.get("spot_price") or idx_st.get("open_price") or 0.0)
        prev_c = float(idx_st.get("prev_close") or spot or 1.0)
        net_chg_pct = round(((spot - prev_c) / prev_c) * 100.0, 2) if prev_c > 0 else 0.0

        last_eval = idx_st.get("last_evaluation") or {}
        delta_ce = float(last_eval.get("delta_ce") or 0.0)
        delta_pe = float(last_eval.get("delta_pe") or 0.0)
        ce_price_pct = float(last_eval.get("ce_price_pct") or 0.0)
        pe_price_pct = float(last_eval.get("pe_price_pct") or 0.0)
        ce_type = last_eval.get("ce_type") or "Neutral"
        pe_type = last_eval.get("pe_type") or "Neutral"
        rule_num = last_eval.get("rule")
        stars = last_eval.get("stars", "")
        size = last_eval.get("size", "")
        oi_i = 0.0
        fut_price_pct = 0.0
        fut_oi_pct = 0.0
        fut_bu = "Neutral"
        gate_status = "Pass"

        atm_strike = idx_st.get("atm_strike")
        if not atm_strike and spot > 0:
            step = float(idx_st.get("step") or 50.0)
            atm_strike = round(spot / step) * step

        # Strikes detail
        strikes_data = []
        l_keys = (idx_st.get("ce_basket_keys") or []) + (idx_st.get("pe_basket_keys") or [])
        if not l_keys:
            l_keys = idx_st.get("locked_keys") or []
        hot_cache = strategy_engine.hot_cache
        snap = idx_st.get("snapshot") or {}

        by_strike: dict[float, dict[str, Any]] = {}
        base_prices = idx_st.get("baseline_prices") or {}
        for k in l_keys:
            c = hot_cache.get(k, {})
            stk = float(c.get("strike") or 0.0)
            side = c.get("side")
            if not stk or not side:
                continue
            if stk not in by_strike:
                by_strike[stk] = {"strike": stk}
            ltp = float(c.get("ltp") or 0.0)
            c_snap = snap.get(k, {})
            # Strictly use single unified 09:15 baseline (never prev_close)
            snap_ltp = float(base_prices.get(k) or c_snap.get("ltp") or 0.0)
            p_pct = round(((ltp - snap_ltp) / snap_ltp) * 100.0, 2) if snap_ltp > 0 and ltp > 0 else 0.0

            if side == "CE":
                by_strike[stk]["ce_snap_ltp"] = snap_ltp
                by_strike[stk]["ce_ltp"] = ltp
                by_strike[stk]["ce_price_pct"] = p_pct
            else:
                by_strike[stk]["pe_snap_ltp"] = snap_ltp
                by_strike[stk]["pe_ltp"] = ltp
                by_strike[stk]["pe_price_pct"] = p_pct

        sorted_stks = sorted(by_strike.values(), key=lambda x: x["strike"])

        # Sum Signal metrics
        ce_current_sum = float(idx_st.get("ce_current_sum") or 0.0)
        pe_current_sum = float(idx_st.get("pe_current_sum") or 0.0)
        ce_baseline_sum = float(idx_st.get("ce_baseline_sum") or 0.0)
        pe_baseline_sum = float(idx_st.get("pe_baseline_sum") or 0.0)
        ce_pct = float(idx_st.get("ce_pct") or 0.0)
        pe_pct = float(idx_st.get("pe_pct") or 0.0)
        score = float(idx_st.get("score") or 0.0)
        raw_signal = str(idx_st.get("raw_signal") or "Neutral")
        confirmed_signal = idx_st.get("confirmed_signal")
        hold_elapsed_sec = float(idx_st.get("hold_elapsed_sec") or 0.0)
        whipsaw_sec = float(idx_st.get("whipsaw_sec") or 300.0)

        # Real hold status from engine state (no signal/timer/CONFIRMED until full basket baseline + live sums ready)
        has_open_pos = bool(idx_st.get("current_position") or idx_st.get("path1_position") or idx_st.get("path2_position"))
        is_basket_ready = (
            bool(idx_st.get("baseline_locked"))
            and bool(idx_st.get("basket_complete", False))
            and ce_baseline_sum > 0.0
            and pe_baseline_sum > 0.0
            and ce_current_sum > 0.0
            and pe_current_sum > 0.0
        )
        action = "NO_TRADE"
        if not is_basket_ready:
            decision = "Awaiting Baseline"
            hold_status = "-"
            if has_open_pos:
                action = "EXIT 1/2"
        elif confirmed_signal:
            decision = confirmed_signal
            hold_status = f"CONFIRMED ({int(whipsaw_sec)}s)"
            action = "EXIT 1/2" if has_open_pos else ("ENTER CE" if decision == "CE Buy" else "ENTER PE")
        elif raw_signal != "Neutral":
            decision = f"{raw_signal} (Holding)"
            hold_status = f"{int(hold_elapsed_sec)}s / {int(whipsaw_sec)}s"
            action = "EXIT 1/2" if has_open_pos else "WAIT"
        else:
            decision = "Neutral"
            hold_status = "-"
            if has_open_pos:
                action = "EXIT 1/2"

        indices_out.append({
            "key": ukey,
            "name": idx_st.get("name", ukey),
            "spot_price": spot,
            "atm_strike": atm_strike,
            "net_change_pct": net_chg_pct,
            "ce_current_sum": ce_current_sum,
            "pe_current_sum": pe_current_sum,
            "ce_baseline_sum": ce_baseline_sum,
            "pe_baseline_sum": pe_baseline_sum,
            "baseline_locked": bool(idx_st.get("baseline_locked")),
            "basket_complete": bool(idx_st.get("basket_complete", False)),
            "has_position": has_open_pos,
            "ce_pct": ce_pct,
            "pe_pct": pe_pct,
            "score": score,
            "raw_signal": raw_signal,
            "confirmed_signal": confirmed_signal,
            "hold_elapsed_sec": hold_elapsed_sec,
            "whipsaw_sec": whipsaw_sec,
            "delta_ce": delta_ce,
            "delta_ce_pct": round(delta_ce / 100000.0, 2) if delta_ce else 0.0,
            "ce_price_pct": ce_price_pct,
            "ce_buildup": ce_type,
            "delta_pe": delta_pe,
            "delta_pe_pct": round(delta_pe / 100000.0, 2) if delta_pe else 0.0,
            "pe_price_pct": pe_price_pct,
            "pe_buildup": pe_type,
            "oi_balance_i": oi_i,
            "rule_number": rule_num,
            "decision": decision,
            "futures_price_pct": fut_price_pct,
            "futures_oi_pct": fut_oi_pct,
            "futures_buildup": fut_bu,
            "futures_gate": gate_status,
            "stars": stars,
            "size": size,
            "hold": hold_status,
            "action": action,
            "strikes": sorted_stks,
        })

    # 2. Live 50-Stock Rankings (Score = CE % - PE %) & Confirmed Top Bullish / Bearish
    stock_rankings = list(st.get("stock_rankings") or [])
    top_bullish = list(st.get("top_bullish") or [])
    top_bearish = list(st.get("top_bearish") or [])

    # 3. Alerts
    recent_alerts = strategy_engine.get_alerts(limit=50)

    last_tick_ts = getattr(strategy_engine, "last_tick_time", 0.0)
    last_update_str = datetime.fromtimestamp(last_tick_ts, tz=IST).strftime("%H:%M:%S") if last_tick_ts > 0 else "09:15:00"

    return jsonify({
        "status": "online",
        "feed_connected": feed.connected if feed else False,
        "feed_instruments": len(feed.subscribed_keys) if feed else 0,
        "mode": getattr(strategy_engine, "mode", "paper"),
        "baseline_time": getattr(strategy_engine, "get_baseline_header_status", lambda: "09:15:00")(),
        "last_market_update": last_update_str,
        "today_trades": st.get("today_trades", 0),
        "today_net_pnl": st.get("today_net_pnl_inr", 0.0),
        "stocks_tracked": st.get("stocks_tracked", len(getattr(strategy_engine, "stock_underlyings", {}))),
        "indices": indices_out,
        "stock_rankings": stock_rankings,
        "top_bullish": top_bullish,
        "top_bearish": top_bearish,
        "recent_alerts": recent_alerts,
        "locked_091455": getattr(strategy_engine, "get_locked_091455", lambda: {})(),
        "stocks_first_tick_proof": getattr(strategy_engine, "get_stock_first_tick_summary", lambda: [])(),
        "momentum_feed": getattr(strategy_engine, "get_momentum_history", lambda: [])(limit=50),
        "config": {
            "max_bullish_stocks": getattr(strategy_engine, "max_bullish_stocks", 5),
            "max_bearish_stocks": getattr(strategy_engine, "max_bearish_stocks", 5),
            "stock_lots": getattr(strategy_engine, "stock_lots", 1),
            "stock_max_trades_per_day": getattr(strategy_engine, "stock_max_trades_per_day", 5),
            "entry_itm_depth": getattr(strategy_engine, "entry_itm_depth", 2),
            "min_entry_premium": getattr(strategy_engine, "min_entry_premium", 50.0),
            "max_entry_premium": getattr(strategy_engine, "max_entry_premium", 2500.0),
            "whipsaw_sec": getattr(strategy_engine, "whipsaw_sec", 300.0),
            "allow_double_exposure": getattr(strategy_engine, "allow_double_exposure", False),
            "lots_full": getattr(strategy_engine, "lots_full", 1),
            "lots_normal": getattr(strategy_engine, "lots_normal", 1),
            "lots_scalp": getattr(strategy_engine, "lots_scalp", 1),
            "index_lots": getattr(strategy_engine, "index_lots", {}),
            "index_lot_sizes": getattr(strategy_engine, "index_lot_sizes", {}),
        },
        "timestamp_ist": datetime.now(IST).strftime("%H:%M:%S"),
    })

@app.get("/api/health")
def api_health() -> Response:
    health_data: dict[str, Any] = {
        "application": "upstox-nifty-phase1",
        "configured": settings.configured,
        "feed_running": feed.running,
        "feed_connected": feed.connected,
        "feed_mode": settings.feed_mode,
        "instrument_keys": list(settings.instrument_keys),
        "database": str(settings.db_path),
        "counts": database.counts(),
        "status": latest_status,
        "server_time_ist": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if hasattr(feed, "indices_feed") and hasattr(feed, "stocks_feed"):
        health_data.update({
            "dual_feed": True,
            "both_connected": getattr(feed, "both_connected", False),
            "indices_connected": feed.indices_feed.connected,
            "stocks_connected": feed.stocks_feed.connected,
            "indices_subscribed_count": len(feed.indices_feed.subscribed_keys),
            "stocks_subscribed_count": len(feed.stocks_feed.subscribed_keys),
            "total_subscribed_count": len(feed.subscribed_keys),
        })
    else:
        # Single UpstoxFeed mode (combined)
        health_data.update({
            "dual_feed": False,
            "both_connected": feed.connected,
            "total_subscribed_count": len(feed.subscribed_keys),
        })
    return jsonify(health_data)

@app.get("/api/instruments")
def api_instruments() -> Response:
    insts = set(database.instruments()).union(settings.instrument_keys)
    if hasattr(feed, "subscribed_keys"):
        insts = insts.union(feed.subscribed_keys)
    values = sorted(insts)
    return jsonify({"instruments": values})

@app.get("/api/ticks")
def api_ticks() -> Response:
    limit = request.args.get("limit", default=50, type=int)
    limit = max(1, min(limit or 50, 500))
    instrument_key = request.args.get("instrument_key", "").strip() or None

    if recent_ticks and not instrument_key:
        values = list(recent_ticks)[:limit]
    else:
        values = database.latest_ticks(limit=limit, instrument_key=instrument_key)

    cleaned_values = [
        {key: value for key, value in tick.items() if key != "raw"}
        for tick in values
    ]
    return jsonify({"ticks": cleaned_values})

def _aggregate_candles(candles_1m: list[dict[str, Any]], timeframe: str) -> list[dict[str, Any]]:
    if timeframe == "1m":
        return sorted(candles_1m, key=lambda x: int(x["candle_start_ms"]))

    bucket_ms_map = {
        "3m": 3 * 60 * 1000,
        "5m": 5 * 60 * 1000,
        "15m": 15 * 60 * 1000,
    }
    is_daily = timeframe in ("d", "1d", "day")

    candles_sorted = sorted(candles_1m, key=lambda x: int(x["candle_start_ms"]))
    grouped: dict[Any, dict[str, Any]] = {}
    for c in candles_sorted:
        start_ms = int(c["candle_start_ms"])
        if is_daily:
            dt = datetime.fromtimestamp(start_ms / 1000, tz=IST)
            bucket_key = dt.strftime("%Y-%m-%d")
            midnight_dt = dt.replace(hour=9, minute=15, second=0, microsecond=0)
            bucket_ms = int(midnight_dt.timestamp() * 1000)
        else:
            dur = bucket_ms_map.get(timeframe, 60 * 1000)
            bucket_ms = (start_ms // dur) * dur
            bucket_key = bucket_ms

        if bucket_key not in grouped:
            grouped[bucket_key] = {
                "instrument_key": c.get("instrument_key"),
                "candle_start_ms": bucket_ms,
                "open": c["open"],
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
                "volume": c.get("volume", 0),
                "open_interest": c.get("open_interest"),
                "tick_count": c.get("tick_count", 0),
                "is_closed": c.get("is_closed", 0),
                "updated_at_ms": c.get("updated_at_ms", start_ms),
            }
        else:
            g = grouped[bucket_key]
            g["high"] = max(float(g["high"]), float(c["high"]))
            g["low"] = min(float(g["low"]), float(c["low"]))
            g["close"] = c["close"]
            g["volume"] = float(g.get("volume", 0)) + float(c.get("volume", 0))
            g["tick_count"] = int(g.get("tick_count", 0)) + int(c.get("tick_count", 0))
            g["updated_at_ms"] = max(int(g.get("updated_at_ms", 0)), int(c.get("updated_at_ms", 0)))
            g["is_closed"] = c.get("is_closed", g.get("is_closed", 0))
    return list(grouped.values())

@app.get("/api/candles")
def api_candles() -> Response:
    instrument_key = request.args.get("instrument_key", "").strip() or None
    timeframe = request.args.get("timeframe", "1m").strip().lower()
    limit = request.args.get(
        "limit",
        default=settings.ui_candle_limit,
        type=int,
    )
    limit = max(1, min(limit or settings.ui_candle_limit, 2000))

    multipliers = {
        "1m": 1,
        "3m": 3,
        "5m": 5,
        "15m": 15,
        "d": 400,
        "1d": 400,
    }
    multiplier = multipliers.get(timeframe, 1)
    values = database.latest_candles(
        instrument_key=instrument_key,
        limit=min(limit * multiplier, 3000),
    )

    if timeframe in ("3m", "5m", "15m", "d", "1d"):
        values = _aggregate_candles(values, timeframe)
        if len(values) > limit:
            values = values[-limit:]

    return jsonify({"candles": values})

def _fetch_upstox_json(url: str, token: str) -> tuple[int, dict | str]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "Mozilla/5.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data
    except urllib.error.HTTPError as exc:
        raw_error = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw_error)
        except Exception:
            return exc.code, raw_error
    except Exception as exc:
        return 500, str(exc)

@app.get("/api/option-chain/expiries")
def api_option_expiries() -> Response:
    if not settings.access_token:
        return jsonify({"error": "UPSTOX_ACCESS_TOKEN is missing"}), 400
    # #2 — support dynamic instrument_key query param (default: NIFTY 50)
    instrument_key = request.args.get("instrument_key", "NSE_INDEX|Nifty 50").strip()
    try:
        url = f"https://api.upstox.com/v2/option/contract?instrument_key={urllib.parse.quote(instrument_key, safe='|')}"
        status, payload = _fetch_upstox_json(url, settings.access_token)
        if status != 200 or not isinstance(payload, dict):
            return jsonify({"error": f"Upstox API error: {status}", "detail": payload}), status
        contracts = payload.get("data") or []
        expiries = sorted(list({c["expiry"] for c in contracts if c.get("expiry")}))
        return jsonify({"expiries": expiries})
    except Exception as exc:
        LOGGER.exception("Failed to fetch option expiries")
        return jsonify({"error": str(exc)}), 500

@app.get("/api/option-chain")
def api_option_chain() -> Response:
    if not settings.access_token:
        return jsonify({"error": "UPSTOX_ACCESS_TOKEN is missing"}), 400

    instrument_key = request.args.get("instrument_key", "NSE_INDEX|Nifty 50").strip()
    expiry_date = request.args.get("expiry_date", "").strip()

    status, payload, spot_price, data, resolved_expiry = fetch_option_chain_data(instrument_key, expiry_date)
    if status != 200:
        return jsonify({"error": f"Upstox API error: {status}", "detail": payload}), status

    return jsonify({
        "status": "success",
        "expiry_date": resolved_expiry,
        "spot_price": spot_price,
        "strikes": data,
    })

@app.post("/api/feed/subscribe")
def api_feed_subscribe() -> Response:
    body = request.get_json(silent=True) or {}
    keys = body.get("keys", [])
    if feed and hasattr(feed, "subscribe") and keys:
        feed.subscribe(keys)
    return jsonify({"status": "subscribed", "keys": keys})

@app.get("/api/strategy/status")
def api_strategy_status() -> Response:
    return jsonify(strategy_engine.get_status())

@app.post("/api/strategy/config")
def api_strategy_config() -> Response:
    body = request.get_json(silent=True) or {}
    new_cfg = strategy_engine.update_config(body)
    return jsonify(new_cfg)

@app.route("/api/strategy/exit", methods=["GET", "POST"])
def api_strategy_exit() -> Response:
    """Manual exit trigger for open position.
    Supports:
      - scope="INDICES" or key="INDICES": exits all 3 indices (Nifty, Bank Nifty, Sensex).
      - scope="STOCKS" or key="STOCKS": exits all stock options.
      - scope="ALL" or None: exits all positions.
      - or key for single underlying index/stock.
    """
    body = request.get_json(silent=True) or {}
    scope = (body.get("scope") or request.args.get("scope") or "").strip().upper()
    key = body.get("underlying_key") or body.get("index") or request.args.get("index") or None

    if scope == "INDICES" or (key and str(key).strip().upper() in ("INDICES", "INDEX")):
        closed = strategy_engine.manual_exit_indices(reason="MANUAL")
        publish("strategy_update", strategy_engine.get_status())
        return jsonify({"success": True, "scope": "INDICES", "closed": closed})

    if scope == "STOCKS" or (key and str(key).strip().upper() in ("STOCKS", "STOCK")):
        closed = strategy_engine.manual_exit_stocks(reason="MANUAL")
        publish("strategy_update", strategy_engine.get_status())
        return jsonify({"success": True, "scope": "STOCKS", "closed": closed})

    if key and str(key).strip().upper() in ("ALL", "", "NONE"):
        key = None

    pos = strategy_engine.manual_exit(reason="MANUAL", underlying_key=key)
    publish("strategy_update", strategy_engine.get_status())
    return jsonify({"success": True, "position": pos})

@app.route("/api/strategy/arm-now", methods=["GET", "POST"])
def api_strategy_arm_now() -> Response:
    """Manual trigger: forces immediate planning, locking, snapshot, and arming for an index or stock."""
    body = request.get_json(silent=True) or {}
    key = body.get("underlying_key") or body.get("index") or body.get("symbol") or request.args.get("index") or request.args.get("symbol") or None
    status = strategy_engine.force_arm_now(underlying_key=key)
    publish("strategy_update", status)
    return jsonify({"success": True, "status": status})

@app.route("/api/strategy/manual-enter", methods=["GET", "POST"])
def api_strategy_manual_enter() -> Response:
    """Manual enter trigger: enters a CE or PE trade on demand based on strategy rules."""
    body = request.get_json(silent=True) or {}
    key = body.get("underlying_key") or body.get("index") or body.get("symbol") or request.args.get("index") or request.args.get("symbol") or None
    side = body.get("side") or request.args.get("side") or "CE"
    trade = strategy_engine.manual_enter(underlying_key=key, side=side)
    publish("strategy_update", strategy_engine.get_status())
    return jsonify({"success": bool(trade), "trade": trade})

@app.post("/api/strategy/reset")
def api_strategy_reset() -> Response:
    """Reset strategy state back to PLANNING for testing."""
    status = strategy_engine.reset_state()
    publish("strategy_update", status)
    return jsonify({"success": True, "status": status})

@app.get("/api/strategy/trades")
def api_strategy_trades() -> Response:
    limit = request.args.get("limit", default=200, type=int)
    date_param = request.args.get("date", default=None, type=str)

    # Live today by default: only show trades from today unless specific date requested
    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    trades = database.get_strategy_trades(limit=limit, trade_date=target_date)

    # Merge live MTM P&L for open positions so UI Journal displays ticking live P&L on every tick
    if hasattr(strategy_engine, "get_live_open_positions"):
        try:
            live_map = strategy_engine.get_live_open_positions()
            trade_id_map = {p.get("trade_id"): p for p in live_map.values() if p.get("trade_id")}
            for t in trades:
                if t.get("status") == "OPEN":
                    tid = t.get("trade_id")
                    if tid in trade_id_map:
                        live = trade_id_map[tid]
                        t["net_pnl"] = live.get("net_pnl", 0.0)
                        t["pnl_points"] = live.get("pnl_points", 0.0)
                        t["current_price"] = live.get("current_price", 0.0)
                        t["exit_price"] = live.get("bid_price", 0.0)
                    else:
                        ik = t.get("instrument_key")
                        hc = strategy_engine.hot_cache.get(ik) or {}
                        cur_p = float(hc.get("bid_price") or hc.get("ltp") or 0.0)
                        if cur_p > 0:
                            entry_p = float(t.get("entry_price") or 0.0)
                            qty = int(t.get("lot_size") or 1)
                            pts = round(cur_p - entry_p, 2)
                            t["pnl_points"] = pts
                            t["net_pnl"] = round(pts * qty, 2)
                            t["current_price"] = cur_p
                            t["exit_price"] = cur_p
        except Exception as ex:
            LOGGER.debug("Could not merge live trades PnL: %s", ex)

    return jsonify({
        "trades": trades,
        "date": target_date or "all",
        "today": datetime.now(IST).strftime("%Y-%m-%d"),
        "count": len(trades),
    })

@app.get("/api/strategy/trade-dates")
def api_strategy_trade_dates() -> Response:
    dates = database.get_strategy_trade_dates()
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if today_str not in dates:
        dates.insert(0, today_str)
    return jsonify({"dates": dates, "today": today_str})

@app.get("/api/strategy/trades/export.csv")
def api_strategy_trades_export_csv() -> Response:
    """Exports trades for a given date (or all) as a downloadable CSV spreadsheet."""
    date_param = request.args.get("date", default=None, type=str)
    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    trades = database.get_strategy_trades(limit=5000, trade_date=target_date)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Trade ID", "Strategy", "Trade Date", "Symbol", "Side", "Strike", "Lot Size",
        "Entry Price", "Entry Time (IST ms)", "Exit Price", "Exit Time (IST ms)",
        "PnL Points", "Net PnL (INR)", "Status", "Profit / Exit Type", "Underlying"
    ])
    for t in trades:
        strat_col = t.get("strategy") or ("PATH_1_0915" if "PATH_1" in str(t.get("entry_path", "")) or "PATH_1" in str(t.get("build_up", "")) or "GAP-" in str(t.get("trade_id", "")) or "P1_" in str(t.get("trade_id", "")) else "SUM_SIGNAL")
        writer.writerow([
            t.get("trade_id", ""),
            strat_col,
            t.get("trade_date", ""),
            t.get("symbol", ""),
            t.get("side", ""),
            t.get("strike", ""),
            t.get("lot_size", ""),
            t.get("entry_price", ""),
            t.get("entry_time_ist", ""),
            t.get("exit_price", ""),
            t.get("exit_time_ist", ""),
            t.get("pnl_points", ""),
            t.get("net_pnl", ""),
            t.get("status", ""),
            t.get("exit_reason", ""),
            t.get("underlying_key", ""),
        ])

    csv_data = output.getvalue().encode("utf-8")
    fname = f"trades_{target_date or 'all'}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={fname}",
            "Cache-Control": "no-cache, no-store",
        },
    )

@app.get("/api/strategy/signals")
def api_strategy_signals() -> Response:
    limit = request.args.get("limit", default=100, type=int)
    signals = database.get_strategy_signals(limit=limit)
    return jsonify({"signals": signals})

@app.get("/api/strategy/alerts")
def api_strategy_alerts() -> Response:
    limit = request.args.get("limit", default=500, type=int)
    date_param = request.args.get("date", default=None, type=str)
    level = request.args.get("level", default=None, type=str)

    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    # Query persistent alerts from database
    alerts = database.get_strategy_alerts(limit=limit, alert_date=target_date, level=level)
    
    # If DB has no records for today yet (e.g. fresh startup), fallback to memory alerts
    if not alerts and (target_date == datetime.now(IST).strftime("%Y-%m-%d") or not target_date):
        mem_alerts = strategy_engine.get_alerts(limit=limit) if hasattr(strategy_engine, "get_alerts") else []
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        alerts = [{
            "id": a.get("id", i + 1),
            "alert_date": today_s,
            "timestamp_ist": a.get("timestamp_ist", ""),
            "timestamp_ms": a.get("timestamp_ms", 0),
            "level": a.get("level", "INFO"),
            "alert_type": a.get("type", "GENERAL"),
            "symbol": (a.get("details") or {}).get("underlying") or "",
            "message": a.get("message", ""),
        } for i, a in enumerate(mem_alerts)]

    return jsonify({
        "alerts": alerts,
        "date": target_date or "all",
        "today": datetime.now(IST).strftime("%Y-%m-%d"),
        "count": len(alerts),
    })

@app.get("/api/strategy/alert-dates")
def api_strategy_alert_dates() -> Response:
    dates = database.get_strategy_alert_dates()
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if today_str not in dates:
        dates.insert(0, today_str)
    return jsonify({"dates": dates, "today": today_str})

@app.get("/api/strategy/alerts/export.csv")
def api_strategy_alerts_export_csv() -> Response:
    """Exports activity alerts for a given date (or all) as a downloadable CSV spreadsheet."""
    date_param = request.args.get("date", default=None, type=str)
    level = request.args.get("level", default=None, type=str)

    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    alerts = database.get_strategy_alerts(limit=5000, alert_date=target_date, level=level)
    if not alerts and (target_date == datetime.now(IST).strftime("%Y-%m-%d") or not target_date):
        mem_alerts = strategy_engine.get_alerts(limit=5000) if hasattr(strategy_engine, "get_alerts") else []
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        alerts = [{
            "id": a.get("id", i + 1),
            "alert_date": today_s,
            "timestamp_ist": a.get("timestamp_ist", ""),
            "level": a.get("level", "INFO"),
            "alert_type": a.get("type", "GENERAL"),
            "symbol": (a.get("details") or {}).get("underlying") or "",
            "message": a.get("message", ""),
        } for i, a in enumerate(mem_alerts)]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Alert ID", "Date", "Timestamp (IST)", "Level", "Event Type", "Symbol / Underlying", "Action / Event Message"
    ])
    for a in alerts:
        writer.writerow([
            a.get("id", ""),
            a.get("alert_date", ""),
            a.get("timestamp_ist", ""),
            a.get("level", ""),
            a.get("alert_type", ""),
            a.get("symbol", ""),
            a.get("message", ""),
        ])

    csv_data = output.getvalue().encode("utf-8")
    fname = f"activity_logs_{target_date or 'all'}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={fname}",
            "Cache-Control": "no-cache, no-store",
        },
    )

def _build_proof_csv_response(rows: list[dict[str, Any]], filename_prefix: str) -> Response:
    """Serializes pre-market lock, 09:15 first-tick (ms), spread %, and baseline sum proof rows to CSV."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Underlying Key", "Symbol Name", "Spot Price", "ATM Strike", "Lot Size",
        "Instrument Key", "Trading Symbol", "Side", "Strike",
        "09:14:55 Live Lock LTP", "09:14:55 Source",
        "09:15 First Tick LTP", "09:15 First Tick (IST ms)", "First Tick Exch (ms)", "First Tick Status",
        "Bid-Ask Spread %", "09:15:00 Baseline LTP", "Live LTP", "Live Mid Price",
        "% vs 09:15 Baseline", "CE Basket 09:15 Sum", "PE Basket 09:15 Sum",
    ])
    for r in rows:
        writer.writerow([
            r.get("underlying_key", ""),
            r.get("name", ""),
            f"{float(r.get('spot_price') or 0.0):.2f}",
            f"{float(r.get('atm_strike') or 0.0):.2f}",
            int(r.get("lot_size") or 1),
            r.get("instrument_key", ""),
            r.get("symbol", ""),
            r.get("side", ""),
            f"{float(r.get('strike') or 0.0):.2f}",
            f"{float(r.get('locked_091455_ltp') or 0.0):.2f}",
            r.get("locked_091455_source", ""),
            f"{float(r.get('first_tick_ltp') or 0.0):.2f}",
            r.get("first_tick_time_ist", "-"),
            int(r.get("first_tick_time_ms") or 0),
            r.get("first_tick_status", "MISSING"),
            f"{float(r.get('spread_pct') or 0.0):.2f}%",
            f"{float(r.get('baseline_091500_ltp') or 0.0):.2f}",
            f"{float(r.get('live_ltp') or 0.0):.2f}",
            f"{float(r.get('live_mid') or 0.0):.2f}",
            f"{float(r.get('pct_vs_0915') or 0.0):+.2f}%",
            f"{float(r.get('ce_baseline_sum') or 0.0):.2f}",
            f"{float(r.get('pe_baseline_sum') or 0.0):.2f}",
        ])

    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    csv_data = output.getvalue().encode("utf-8")
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={filename_prefix}_{today_str}.csv",
            "Cache-Control": "no-cache, no-store",
        },
    )

@app.get("/api/strategy/baseline-proof.csv")
def api_strategy_baseline_proof_csv() -> Response:
    """Downloads the 09:16 Baseline Proof CSV showing 09:14:55 lock, 09:15 first tick (ms) and baseline per strike."""
    include_stocks = request.args.get("include_stocks", default="1", type=str).strip() != "0"
    only_stocks = request.args.get("scope", default="all", type=str).strip().lower() == "stocks"
    rows = (
        strategy_engine.get_baseline_proof_rows(include_stocks=include_stocks, only_stocks=only_stocks)
        if hasattr(strategy_engine, "get_baseline_proof_rows")
        else []
    )
    return _build_proof_csv_response(rows, "stocks_proof_0916" if only_stocks else "baseline_proof_0916")

@app.get("/api/strategy/stocks-proof.csv")
def api_strategy_stocks_proof_csv() -> Response:
    """Downloads dedicated CSV of all 50 NIFTY stocks' 09:14:55 live lock, 09:15 first-tick (ms) & spread %."""
    rows = (
        strategy_engine.get_baseline_proof_rows(include_stocks=True, only_stocks=True)
        if hasattr(strategy_engine, "get_baseline_proof_rows")
        else []
    )
    return _build_proof_csv_response(rows, "nifty50_stocks_first_tick_proof")

@app.get("/api/strategy/stocks/<symbol>/breakdown")
def api_strategy_stock_breakdown(symbol: str) -> Response:
    """Returns per-strike 6 CE + 6 PE breakdown and summed totals for one NIFTY 50 stock."""
    if not hasattr(strategy_engine, "get_stock_strike_breakdown"):
        return jsonify({"error": "Not supported"}), 404
    data = strategy_engine.get_stock_strike_breakdown(symbol)
    if not data:
        return jsonify({"error": f"Stock {symbol} not found"}), 404
    return jsonify(data)

@app.get("/api/raw-ticks/dates")
def api_raw_ticks_dates() -> Response:
    """Returns available trading dates in market_data.db using a separate read-only connection."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    dates: set[str] = {today_str}
    ro_conn: sqlite3.Connection | None = None
    try:
        ro_conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=5)
        for q in (
            "SELECT DISTINCT trade_date FROM strategy_trades WHERE trade_date IS NOT NULL AND trade_date != ''",
            "SELECT DISTINCT date FROM baseline_snapshots WHERE date IS NOT NULL AND date != ''",
        ):
            for row in ro_conn.execute(q).fetchall():
                if row and row[0]:
                    dates.add(str(row[0]))
    except Exception as exc:
        LOGGER.debug("Raw ticks dates lookup warning: %s", exc)
    finally:
        if ro_conn is not None:
            try:
                ro_conn.close()
            except Exception:
                pass
    sorted_dates = sorted(dates, reverse=True)
    return jsonify({"dates": sorted_dates, "today": today_str})

@app.get("/api/raw-ticks/export.csv")
def api_raw_ticks_export_csv() -> Response:
    """Streams raw SQLite ticks for the chosen date & window using a separate ?mode=ro connection (zero strategy impact)."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    date_param = (request.args.get("date", default="today", type=str) or "today").strip()
    window_param = (request.args.get("window", default="full", type=str) or "full").strip().lower()
    target_date = today_str if date_param.lower() == "today" else date_param

    try:
        day_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=IST)
    except ValueError:
        return jsonify({"error": f"Invalid date format: {target_date}. Use YYYY-MM-DD."}), 400

    if window_param == "0915_1s":
        t0_ms = int(day_dt.replace(hour=9, minute=15, second=0, microsecond=0).timestamp() * 1000)
        t1_ms = int(day_dt.replace(hour=9, minute=15, second=1, microsecond=0).timestamp() * 1000)
        use_exch_filter = True
    elif window_param == "0915_1m":
        t0_ms = int(day_dt.replace(hour=9, minute=15, second=0, microsecond=0).timestamp() * 1000)
        t1_ms = int(day_dt.replace(hour=9, minute=16, second=0, microsecond=0).timestamp() * 1000)
        use_exch_filter = True
    else:
        window_param = "full"
        t0_ms = int(day_dt.replace(hour=8, minute=45, second=0, microsecond=0).timestamp() * 1000)
        if target_date == today_str:
            t1_ms = int(datetime.now(IST).timestamp() * 1000)
        else:
            t1_ms = int(day_dt.replace(hour=15, minute=40, second=0, microsecond=0).timestamp() * 1000)
        use_exch_filter = False

    # Build quick read-only symbol map upfront without holding any locks during stream
    sym_map: dict[str, str] = {
        "NSE_INDEX|Nifty 50": "NIFTY 50",
        "NSE_INDEX|Nifty Bank": "BANK NIFTY",
        "BSE_INDEX|SENSEX": "SENSEX",
    }
    for s in NIFTY_50_STOCKS:
        sym_map[s["key"]] = s["symbol"]
    for k, c in list(getattr(strategy_engine, "contracts_by_key", {}).items()):
        sym_map[k] = str(c.get("trading_symbol") or k)

    fname = f"raw_ticks_{target_date}_{window_param}.csv"

    @stream_with_context
    def generate_csv():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Tick ID", "Instrument Key", "Symbol",
            "Exchange Timestamp (IST ms)", "Received Timestamp (IST ms)",
            "Exchange Timestamp ms", "Received Timestamp ms",
            "LTP", "Last Qty", "Average Price", "Volume",
            "Open Interest", "Bid Price", "Bid Qty", "Ask Price", "Ask Qty",
        ])
        yield buf.getvalue()

        ro_conn: sqlite3.Connection | None = None
        try:
            ro_conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
            max_db_row = ro_conn.execute("SELECT MAX(id) FROM ticks").fetchone()
            db_max_id = int(max_db_row[0] or 0) if max_db_row and max_db_row[0] else 0
            if db_max_id <= 0:
                return

            probe_t0 = t0_ms - 300_000
            probe_t1 = t1_ms + 300_000
            r_rng = ro_conn.execute(
                "SELECT MIN(id), MAX(id) FROM ticks WHERE instrument_key = 'NSE_INDEX|Nifty 50' AND exchange_timestamp_ms BETWEEN ? AND ?",
                (probe_t0, probe_t1),
            ).fetchone()

            if r_rng and r_rng[0]:
                start_id = max(1, int(r_rng[0]) - 10000)
                if target_date == today_str and window_param == "full":
                    end_id = db_max_id
                else:
                    end_id = min(db_max_id, int(r_rng[1]) + 15000)
            else:
                # Fallback to broad day probe if window had no Nifty spot ticks
                day_t0 = int(day_dt.replace(hour=8, minute=45, second=0, microsecond=0).timestamp() * 1000)
                day_t1 = int(day_dt.replace(hour=15, minute=40, second=0, microsecond=0).timestamp() * 1000)
                r_day = ro_conn.execute(
                    "SELECT MIN(id), MAX(id) FROM ticks WHERE instrument_key = 'NSE_INDEX|Nifty 50' AND exchange_timestamp_ms BETWEEN ? AND ?",
                    (day_t0, day_t1),
                ).fetchone()
                if r_day and r_day[0]:
                    start_id = max(1, int(r_day[0]) - 10000)
                    end_id = db_max_id if (target_date == today_str and window_param == "full") else min(db_max_id, int(r_day[1]) + 15000)
                else:
                    return

            chunk_size = 5000
            ts_col = "exchange_timestamp_ms" if use_exch_filter else "received_timestamp_ms"
            sql = (
                f"SELECT id, instrument_key, exchange_timestamp_ms, received_timestamp_ms, "
                f"ltp, last_quantity, average_price, volume, open_interest, "
                f"bid_price, bid_quantity, ask_price, ask_quantity "
                f"FROM ticks WHERE id >= ? AND id <= ? AND {ts_col} BETWEEN ? AND ? ORDER BY id ASC"
            )

            cur_id = start_id
            while cur_id <= end_id:
                hi_id = min(end_id, cur_id + chunk_size - 1)
                rows = ro_conn.execute(sql, (cur_id, hi_id, t0_ms, t1_ms)).fetchall()
                if rows:
                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    for r in rows:
                        ex_ms = int(r[2] or 0)
                        rc_ms = int(r[3] or 0)
                        ex_ist = datetime.fromtimestamp(ex_ms / 1000.0, IST).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if ex_ms > 0 else "-"
                        rc_ist = datetime.fromtimestamp(rc_ms / 1000.0, IST).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if rc_ms > 0 else "-"
                        ik = str(r[1] or "")
                        writer.writerow([
                            r[0], ik, sym_map.get(ik, ik), ex_ist, rc_ist, ex_ms, rc_ms,
                            r[4], r[5] if r[5] is not None else "", r[6] if r[6] is not None else "",
                            r[7] if r[7] is not None else "", r[8] if r[8] is not None else "",
                            r[9] if r[9] is not None else "", r[10] if r[10] is not None else "",
                            r[11] if r[11] is not None else "", r[12] if r[12] is not None else "",
                        ])
                    yield buf.getvalue()
                cur_id = hi_id + 1
        except Exception as exc:
            LOGGER.warning("Raw ticks CSV stream error: %s", exc)
        finally:
            if ro_conn is not None:
                try:
                    ro_conn.close()
                except Exception:
                    pass

    return Response(
        generate_csv(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={fname}",
            "Cache-Control": "no-cache, no-store",
        },
    )

@app.get("/api/strategy/momentum-logs")
def api_strategy_momentum_logs() -> Response:
    raw_limit = request.args.get("limit", default=500, type=int)
    limit = max(1, min(int(raw_limit or 500), 500))  # Cap UI payload strictly to 500 rows to prevent DOM hang
    date_param = request.args.get("date", default=None, type=str)
    index_param = request.args.get("index", default=None, type=str)

    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    fetch_limit = min(limit * 4, 2000) if (not index_param or index_param.upper() == "ALL") else limit
    logs = database.get_momentum_logs(date=target_date, underlying_key=index_param, limit=fetch_limit)
    if not index_param or index_param.upper() == "ALL":
        idx_keys = set(getattr(strategy_engine, "index_underlyings", {}).keys())
        if idx_keys:
            logs = [r for r in logs if r.get("underlying_key") in idx_keys][:limit]
    if not logs and (target_date == datetime.now(IST).strftime("%Y-%m-%d") or not target_date):
        mem_logs = getattr(strategy_engine, "momentum_history", [])
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        logs = []
        for m in reversed(mem_logs):
            if index_param and index_param.upper() not in ("ALL", ""):
                if m.get("key") != index_param and index_param not in m.get("name", ""):
                    continue
            ce_p = float(m.get("ce_pct", 0.0) or 0.0)
            pe_p = float(m.get("pe_pct", 0.0) or 0.0)
            logs.append({
                "id": m.get("id"),
                "log_date": today_s,
                "timestamp_ist": m.get("time", ""),
                "timestamp_ms": int(time.time() * 1000),
                "underlying_key": m.get("key", ""),
                "index_name": m.get("name", ""),
                "prev_ce_pct": m.get("prev_ce_pct", 0.0),
                "ce_pct": ce_p,
                "delta_ce": m.get("delta_ce", 0.0),
                "prev_pe_pct": m.get("prev_pe_pct", 0.0),
                "pe_pct": pe_p,
                "delta_pe": m.get("delta_pe", 0.0),
                "score": round(float(m.get("score", ce_p - pe_p) or 0.0), 2),
                "raw_signal": m.get("raw_signal", "Neutral"),
                "hold_sec": m.get("hold_sec", 0),
                "confirmed": 1 if m.get("confirmed") else 0,
            })

    return jsonify({
        "logs": logs,
        "date": target_date or "all",
        "index": index_param or "ALL",
        "today": datetime.now(IST).strftime("%Y-%m-%d"),
        "count": len(logs),
    })

@app.get("/api/strategy/momentum-dates")
def api_strategy_momentum_dates() -> Response:
    dates = database.get_momentum_dates()
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if today_str not in dates:
        dates.insert(0, today_str)
    return jsonify({"dates": dates, "today": today_str})

@app.get("/api/strategy/momentum/export.csv")
def api_strategy_momentum_export_csv() -> Response:
    """Exports second-by-second momentum progression logs as CSV.
    Supports index filtering: NIFTY, BANK NIFTY, SENSEX, or ALL."""
    date_param = request.args.get("date", default=None, type=str)
    index_param = request.args.get("index", default=None, type=str)

    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    logs = database.get_momentum_logs(date=target_date, underlying_key=index_param, limit=200000)
    if not index_param or index_param.upper() == "ALL":
        idx_keys = set(getattr(strategy_engine, "index_underlyings", {}).keys())
        if idx_keys:
            logs = [r for r in logs if r.get("underlying_key") in idx_keys]
    if not logs and (target_date == datetime.now(IST).strftime("%Y-%m-%d") or not target_date):
        mem_logs = getattr(strategy_engine, "momentum_history", [])
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        logs = []
        for m in reversed(mem_logs):
            if index_param and index_param.upper() not in ("ALL", ""):
                if m.get("key") != index_param and index_param not in m.get("name", ""):
                    continue
            ce_p = float(m.get("ce_pct", 0.0) or 0.0)
            pe_p = float(m.get("pe_pct", 0.0) or 0.0)
            logs.append({
                "log_date": today_s,
                "timestamp_ist": m.get("time", ""),
                "index_name": m.get("name", ""),
                "prev_ce_pct": m.get("prev_ce_pct", 0.0),
                "ce_pct": ce_p,
                "delta_ce": m.get("delta_ce", 0.0),
                "prev_pe_pct": m.get("prev_pe_pct", 0.0),
                "pe_pct": pe_p,
                "delta_pe": m.get("delta_pe", 0.0),
                "score": round(float(m.get("score", ce_p - pe_p) or 0.0), 2),
                "raw_signal": m.get("raw_signal", "Neutral"),
                "hold_sec": m.get("hold_sec", 0),
                "confirmed": 1 if m.get("confirmed") else 0,
            })

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Date", "Time (IST)", "Underlying", "Prev CE %", "Live CE %", "Delta CE %",
        "Prev PE %", "Live PE %", "Delta PE %", "Score (CE%-PE%)", "Signal", "Whipsaw Hold (Sec)", "Confirmed"
    ])
    for l in logs:
        ce_p = float(l.get('ce_pct') or 0.0)
        pe_p = float(l.get('pe_pct') or 0.0)
        sc = float(l.get('score') if l.get('score') is not None else (ce_p - pe_p))
        writer.writerow([
            l.get("log_date", ""),
            l.get("timestamp_ist", ""),
            l.get("index_name", ""),
            f"{float(l.get('prev_ce_pct') or 0.0):+.2f}%",
            f"{ce_p:+.2f}%",
            f"{float(l.get('delta_ce') or 0.0):+.2f}%",
            f"{float(l.get('prev_pe_pct') or 0.0):+.2f}%",
            f"{pe_p:+.2f}%",
            f"{float(l.get('delta_pe') or 0.0):+.2f}%",
            f"{sc:+.2f}",
            l.get("raw_signal", ""),
            l.get("hold_sec", 0),
            "YES" if l.get("confirmed") else "NO",
        ])

    csv_data = output.getvalue().encode("utf-8")
    idx_slug = "all"
    if index_param:
        clean_p = index_param.replace("NSE_INDEX|", "").replace("BSE_INDEX|", "").replace(" ", "_").lower()
        idx_slug = clean_p if clean_p else "all"

    fname = f"momentum_{idx_slug}_{target_date or 'all'}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={fname}",
            "Cache-Control": "no-cache, no-store",
        },
    )

# -------------------------------------------------------------------------
# Release 2: NIFTY 50 Stock Screener & Selection Endpoints
# -------------------------------------------------------------------------

@app.get("/api/stocks/screener")
def api_stocks_screener() -> Response:
    """Fetch live screener data for all 50 NIFTY stocks with Volume and Build-up."""
    stocks = stock_screener.fetch_quotes()
    return jsonify({"stocks": stocks, "count": len(stocks)})

@app.get("/api/stocks/config")
def api_stocks_config_get() -> Response:
    """Get top N stocks configuration (top_n, lots, enabled)."""
    top_n = request.args.get("top_n", default=None, type=int)
    cfg = stock_screener.get_top_stocks_config(top_n=top_n)
    return jsonify(cfg)

@app.post("/api/stocks/config")
def api_stocks_config_save() -> Response:
    """Save top N stocks configuration (top_n, lots, enabled)."""
    body = request.get_json(silent=True) or {}
    saved = stock_screener.save_top_stocks_config(body)
    if hasattr(strategy_engine, "load_stock_configs"):
        strategy_engine.load_stock_configs()
    publish("strategy_update", strategy_engine.get_status())
    return jsonify({"success": True, "config": saved})

@app.post("/api/stocks/select")
def api_stocks_select() -> Response:
    """Save selected stocks and lot quantities."""
    body = request.get_json(silent=True) or {}
    selections = body.get("selections") or {}
    stock_screener.save_selected_stocks(selections)
    if hasattr(strategy_engine, "load_stock_configs"):
        strategy_engine.load_stock_configs()
    return jsonify({"success": True, "selections": selections})

@app.get("/api/stocks/watchlist")
def api_stocks_watchlist_get() -> Response:
    """Get Tomorrow Watchlist (3:15 PM EOD scoring: Top 5 Bullish, Top 5 Bearish)."""
    wl = stock_screener.get_tomorrow_watchlist()
    return jsonify(wl)

@app.post("/api/stocks/watchlist/build")
def api_stocks_watchlist_build() -> Response:
    """Trigger manual re-calculation of Tomorrow Watchlist."""
    wl = stock_screener.build_tomorrow_watchlist()
    if hasattr(strategy_engine, "load_stock_configs"):
        strategy_engine.load_stock_configs()
    publish("strategy_update", strategy_engine.get_status())
    return jsonify({"success": True, "watchlist": wl})

@app.get("/api/stocks/plan/<symbol>")
def api_stocks_plan(symbol: str) -> Response:
    """Fetch and plan 8 ITM Option contracts for a constituent NIFTY stock."""
    spot = request.args.get("spot", default=0.0, type=float)
    plan = stock_screener.plan_stock_itm_contracts(symbol=symbol, spot=spot)
    return jsonify(plan)

@app.get("/api/strategy/export")
def api_strategy_export() -> Response:
    date_param = request.args.get("date", default=None, type=str)
    if not date_param or date_param.strip().lower() == "today":
        target_date = datetime.now(IST).strftime("%Y-%m-%d")
    elif date_param.strip().lower() == "all":
        target_date = None
    else:
        target_date = date_param.strip()

    trades = database.get_strategy_trades(limit=2000, trade_date=target_date)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Trade ID", "Trade Date", "Side", "Symbol", "Strike", "Lot Size",
        "Entry Time (IST)", "Entry Price", "Exit Time (IST)", "Exit Price",
        "Exit Reason", "P&L Points", "Net P&L (INR)", "Status",
        "Spot at Entry", "ATM at Entry",
        "Build-up", "Bot Latency (ms)", "Network Latency (ms)",
    ])
    for t in trades:
        writer.writerow([
            t.get("trade_id", ""),
            t.get("trade_date", ""),
            t.get("side", ""),
            t.get("symbol", ""),
            t.get("strike", ""),
            t.get("lot_size", 65),
            t.get("entry_time_ist", ""),
            t.get("entry_price", ""),
            t.get("exit_time_ist", ""),
            t.get("exit_price", ""),
            t.get("exit_reason", ""),
            t.get("pnl_points", ""),
            t.get("net_pnl", ""),
            t.get("status", ""),
            t.get("spot_price", ""),
            t.get("atm_strike", ""),
            t.get("build_up", "Neutral"),
            t.get("bot_latency_ms", ""),
            t.get("network_latency_ms", ""),
        ])
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=paper_trades.csv"},
    )

@app.get("/api/strategy/export-signals")
def api_strategy_export_signals() -> Response:
    signals = database.get_strategy_signals(limit=2000)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Timestamp (IST)", "Timestamp (ms)", "Instrument", "Side", "Strike", "Contract Key",
        "LTP", "Prev LTP", "Qty Delta", "Value (Lakhs)", "Day High", "Prev Close",
        "Bid Price", "Ask Price", "Spread %", "OI Change", "Confidence", "Action Taken",
    ])
    for s in signals:
        inst = s.get("instrument_name") or ("SENSEX" if (s.get("strike") or 0) >= 70000 else "BANKNIFTY" if (s.get("strike") or 0) >= 45000 else "NIFTY")
        writer.writerow([
            s.get("timestamp_ist", ""),
            s.get("timestamp_ms", ""),
            inst,
            s.get("side", ""),
            s.get("strike", ""),
            s.get("contract_key", ""),
            s.get("ltp", ""),
            s.get("prev_ltp", ""),
            s.get("qty_delta", ""),
            s.get("val_lakhs", ""),
            s.get("day_high", ""),
            s.get("prev_close", ""),
            s.get("bid_price", ""),
            s.get("ask_price", ""),
            s.get("spread_pct", ""),
            s.get("oi_change", ""),
            s.get("confidence", ""),
            s.get("action_taken", ""),
        ])
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=strategy_signals.csv"},
    )

@app.get("/api/strategy/export-ticks")
def api_strategy_export_ticks() -> Response:
    limit = request.args.get("limit", default=5000, type=int)
    ticks = database.latest_ticks(limit=limit)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Instrument Key", "Exchange Time (ms)", "Received Time (ms)",
        "LTP", "Last Qty", "Avg Price", "Volume", "OI",
        "Bid Price", "Bid Qty", "Ask Price", "Ask Qty",
    ])
    for t in ticks:
        writer.writerow([
            t.get("instrument_key", ""),
            t.get("exchange_timestamp_ms", ""),
            t.get("received_timestamp_ms", ""),
            t.get("ltp", ""),
            t.get("last_quantity", ""),
            t.get("average_price", ""),
            t.get("volume", ""),
            t.get("open_interest", ""),
            t.get("bid_price", ""),
            t.get("bid_quantity", ""),
            t.get("ask_price", ""),
            t.get("ask_quantity", ""),
        ])
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=today_ticks.csv"},
    )

@app.get("/api/database/stats")
def api_database_stats() -> Response:
    """Get database size, row counts, and health stats."""
    return jsonify(database.get_db_stats())

@app.post("/api/database/prune")
def api_database_prune() -> Response:
    """Prune raw ticks older than N days (default 3) to reclaim disk space."""
    body = request.get_json(silent=True) or {}
    days = int(body.get("days_to_keep", 3))
    run_vac = bool(body.get("run_vacuum", False))
    res = database.prune_old_ticks(days_to_keep=days, run_vacuum=run_vac)
    return jsonify({"success": True, "stats": res})

@app.post("/api/system/shutdown")
def api_system_shutdown() -> Response:
    """Gracefully stops feeds, flushes SQLite queues, exports today's indices CSV if needed, and stops the bot."""
    LOGGER.info("Graceful shutdown requested via Dashboard Stop Bot button.")

    def _delayed_exit() -> None:
        time.sleep(0.35)
        try:
            if hasattr(strategy_engine, "export_indices_momentum_csv") and not getattr(strategy_engine, "_momentum_csv_exported_today", False):
                strategy_engine.export_indices_momentum_csv()
                strategy_engine._momentum_csv_exported_today = True
        except Exception:
            pass
        shutdown()
        os._exit(0)

    threading.Thread(target=_delayed_exit, name="ui-graceful-shutdown", daemon=True).start()
    return jsonify({"success": True, "message": "Shutting down feeds and flushing SQLite cleanly..."})

@app.get("/api/stream")
def api_stream() -> Response:
    subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=500)

    with subscribers_lock:
        subscribers.add(subscriber)

    @stream_with_context
    def event_stream():
        try:
            initial_event = {
                "type": "status",
                "payload": latest_status,
                "server_timestamp_ms": int(time.time() * 1000),
            }
            yield f"data: {json.dumps(initial_event)}\n\n"

            while not shutdown_event.is_set():
                try:
                    event = subscriber.get(timeout=5)
                    yield f"data: {json.dumps(event, default=str)}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            with subscribers_lock:
                subscribers.discard(subscriber)

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )

def shutdown() -> None:
    global _shutdown_done
    with _shutdown_lock:
        if _shutdown_done:
            return
        _shutdown_done = True

    shutdown_event.set()
    try:
        feed.stop()
    except Exception:
        pass
    # Give background housekeeping/schedule loops a moment to observe shutdown_event
    time.sleep(0.25)
    try:
        database.close()
    except Exception:
        pass

atexit.register(shutdown)

def handle_shutdown_signal(signum: int, frame: Any) -> None:
    LOGGER.info("Received shutdown signal %s.", signum)
    shutdown()
    raise SystemExit(0)

signal.signal(signal.SIGINT, handle_shutdown_signal)
if hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, handle_shutdown_signal)

if __name__ == "__main__":
    import sys
    import socket

    # Test if port is already in use by another instance
    _test_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _test_sock.bind(("127.0.0.1", settings.port))
        _test_sock.close()
    except OSError:
        print(f"ERROR: Port {settings.port} is already in use by another running engine instance. Exiting to prevent port/feed collision.")
        sys.exit(1)

    print("=" * 68)
    print("Upstox NIFTY Phase 1 — live data collector")
    print(f"Dashboard: http://{settings.host}:{settings.port}")
    print(f"Database:  {settings.db_path}")
    print(f"Configured: {'yes' if settings.configured else 'no'}")
    print("=" * 68)

    app.run(
        host=settings.host,
        port=settings.port,
        debug=settings.debug,
        threaded=True,
        use_reloader=False,
    )