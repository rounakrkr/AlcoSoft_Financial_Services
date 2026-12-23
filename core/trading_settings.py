# ============================================================
#   ALCOSOFT FINANCIAL SERVICES
#   core/trading_settings.py — Runtime trading config (not .env)
#   Loaded from config/trading_settings.json
#   Editable from dashboard; hot-reloads when file changes.
# ============================================================

import copy
import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any

try:
    import fcntl  # POSIX only
except ImportError:
    fcntl = None

from core.safe_io import atomic_write_json, safe_read_json

logger = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_PATH = os.path.join(_ROOT, "config", "trading_settings.json")
_LOCK_PATH = SETTINGS_PATH + ".lock"

_lock = threading.Lock()
_cache: dict | None = None
_mtime: float | None = None
_last_corrupt_alert: float = 0.0


@contextmanager
def _cross_process_lock():
    """P3-5: serialize writers across processes (engine adaptive updater + dashboard)
    so a read-modify-write from one does not silently clobber the other."""
    if fcntl is not None:
        os.makedirs(os.path.dirname(_LOCK_PATH), exist_ok=True)
        f = open(_LOCK_PATH, "w", encoding="utf-8")
        try:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            finally:
                f.close()
        return

    # Windows fallback using msvcrt byte-range lock + in-process mutex
    try:
        import msvcrt
        import time as _t
    except ImportError:
        with _lock:
            yield
        return

    os.makedirs(os.path.dirname(_LOCK_PATH), exist_ok=True)
    f = open(_LOCK_PATH, "a+b")
    try:
        f.seek(0)
        if not f.read(1):
            f.write(b"0")
            f.flush()
        locked = False
        for _ in range(50):
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                _t.sleep(0.05)
        if not locked:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        yield
    finally:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()

DEFAULTS: dict = {
    "risk": {
        "enable_risk_based_position_sizing": True,
        "long_stop_loss_percent": 0.008,
        "long_profit_target_percent": 0.015,
        "short_stop_loss_percent": 0.005,
        "short_profit_target_percent": 0.025,
        "regime_filter_enabled": True,
        "regime_bull_gap_pct": 0.006,
        "regime_bear_gap_pct": -0.006,
        "regime_strong_gap_min_pct": 0.40,
        "regime_bull_breadth_pct": 0.30,
        "regime_bear_breadth_pct": 0.50,
        "regime_min_sample_stocks": 30,
        "long_exclude_gap_threshold": -0.008,
        "short_target_gap_threshold": -0.008,
        "trailing_sl_percent": 0.008,
        "tsl_activation_ratio": 1.4,
        "tsl_mode_after_activation": True,
        "tsl_evaluate_on_candle_close": True,
        "max_risk_per_trade": 0.02,
        "math_risk_per_trade": 0.05,
        "max_daily_loss_percent": 0.05,
        "broker_sl_trigger_buffer_pct": 0.01,
        "broker_sl_limit_offset_pct": 0.0005,
        "paper_capital": 100000,
        "paper_compounding_enabled": True,
        "paper_slippage_pct": 0.0,
        "adaptive_mutations_enabled": False,
        "allow_margin": False,
        "forced_buy_margin": False,
        "adaptive_safety_blocks_execution": False,
        "margin_leverage": 2.0,
        "position_size_margin": 1.0,
        "partial_exit_rsi_enabled": True,
        "long_rsi_exit_threshold": 72.0,
        "short_rsi_exit_threshold": 17.0,
        "partial_exit_fraction": 1.0,
        "partial_exit_mode": "full",
        "disable_once_per_day_rule": True,
        "partial_profit_booking_enabled": True,
        "partial_profit_target_pct": 0.015,
        "partial_profit_fraction": 0.25,
        "long_partial_profit_fraction": 0.75,
        "short_partial_profit_fraction": 1.0,
        "r7_min_hold_candles": 4,
    },
    "strategy": {
        "strategy_type": "INTRADAY",
        "max_open_positions": 2,
        "min_confidence": 70,
        "buy_signal_lookback_candles": 3,
        "sell_signal_lookback_candles": 3,
        "min_ws_candles_for_patterns": 2,
        "loop_interval_sec": 1,
    },
    "screener": {
        "screener_total_stocks": 8,
        "cognition_picks": 8,
    },
    "market_data": {
        "candle_interval_seconds": 300,
        "health_min_ws_candles": 4,
        "scan_log_interval_sec": 90,
    },
    "scheduling": {
        "cognition_cycle_interval_minutes": 30,
        "cognition_agents_enabled": False,
    },
    "strategy_sets": {},
    "adaptive": {
        "last_updated": None,
        "strategy": {
            "signal_confidence_multipliers": {},
            "market_regime_multiplier": 1.0,
        },
        "time_windows": {},
        "symbol_stops": {},
    },
}

# UI schema for dashboard forms
BASE_FIELD_SCHEMA: list[dict] = [
    {"section": "risk", "key": "enable_risk_based_position_sizing", "label": "Enable Risk-Based Position Sizing", "type": "bool", "hint": "When disabled, Rule B (risk-based quantity sizing) is ignored and quantity is calculated using only allocation and available margin limits."},
    {"section": "risk", "key": "long_stop_loss_percent", "label": "🟢 Long Stop Loss (%)", "type": "percent", "min": 0.1, "max": 5.0, "step": 0.1, "hint": "Holy Grail Baseline: 0.8%"},
    {"section": "risk", "key": "long_profit_target_percent", "label": "🟢 Long Profit Target (%)", "type": "percent", "min": 0.1, "max": 10.0, "step": 0.1, "hint": "Holy Grail Baseline: 1.5%"},
    {"section": "risk", "key": "short_stop_loss_percent", "label": "🔴 Short Stop Loss (%)", "type": "percent", "min": 0.1, "max": 5.0, "step": 0.1, "hint": "Holy Grail Baseline: 0.5%"},
    {"section": "risk", "key": "short_profit_target_percent", "label": "🔴 Short Profit Target (%)", "type": "percent", "min": 0.1, "max": 10.0, "step": 0.1, "hint": "Holy Grail Baseline: 2.5%"},
    {"section": "risk", "key": "regime_bull_gap_pct", "label": "🐂 Bull Regime Index Gap (%)", "type": "percent", "min": 0.1, "max": 5.0, "step": 0.1, "hint": "Minimum stock UP gap required. Optimized: 0.6%"},
    {"section": "risk", "key": "regime_bear_gap_pct", "label": "🐻 Bear Regime Index Gap (%)", "type": "percent", "min": -5.0, "max": -0.1, "step": 0.1, "hint": "Minimum stock DOWN gap required. Baseline: -0.6%"},
    {"section": "risk", "key": "regime_bull_breadth_pct", "label": "🐂 Bull Regime Breadth (%)", "type": "percent", "min": 10, "max": 100, "step": 5, "hint": "% of Nifty50 stocks that must gap UP. Optimized: 30%"},
    {"section": "risk", "key": "regime_bear_breadth_pct", "label": "🐻 Bear Regime Breadth (%)", "type": "percent", "min": 10, "max": 100, "step": 5, "hint": "% of Nifty50 stocks that must gap DOWN. Optimized: 50%"},
    {"section": "risk", "key": "regime_min_sample_stocks", "label": "Regime Min Sample Stocks", "type": "int", "min": 10, "max": 50, "step": 1, "hint": "Minimum Nifty50 constituents required to compute gap breadth (default 30)."},
    {"section": "risk", "key": "long_exclude_gap_threshold", "label": "No-Clash Long Exclude (%)", "type": "percent", "min": -5.0, "max": 0, "step": 0.1, "hint": "Long avoids stock if gap <= this. Baseline: -0.8%"},
    {"section": "risk", "key": "short_target_gap_threshold", "label": "No-Clash Short Target (%)", "type": "percent", "min": -5.0, "max": 0, "step": 0.1, "hint": "Short requires stock gap <= this. Baseline: -0.8%"},
    {"section": "risk", "key": "trailing_sl_percent", "label": "Trailing SL (%)", "type": "percent", "min": 0.1, "max": 5, "step": 0.1, "hint": "Trail distance from peak price"},
    {"section": "risk", "key": "max_daily_loss_percent", "label": "Max daily loss (%)", "type": "percent", "min": 1, "max": 20, "step": 0.5, "hint": "Circuit breaker — stops ALL trading if daily P&L falls below this"},
    {"section": "risk", "key": "broker_sl_trigger_buffer_pct", "label": "Broker SL Buffer (%)", "type": "percent", "min": 0.1, "max": 5.0, "step": 0.1, "hint": "Distance from entry for the broker disaster SL trigger."},
    {"section": "risk", "key": "broker_sl_limit_offset_pct", "label": "Broker SL Limit Offset (%)", "type": "percent", "min": 0.01, "max": 2.0, "step": 0.01, "hint": "Distance below trigger for the limit price of the disaster SL."},
    {"section": "risk", "key": "max_risk_per_trade", "label": "AI agent risk / trade (%)", "type": "percent", "min": 0.5, "max": 10, "step": 0.5, "hint": "Max capital % risked per AI agent trade (cognitive signals)"},
    {"section": "risk", "key": "partial_exit_rsi_enabled", "label": "Enable RSI Partial Exits", "type": "bool", "hint": "If true, exits partial position when RSI crosses extreme thresholds."},
    {"section": "risk", "key": "long_rsi_exit_threshold", "label": "🟢 Long RSI Exit Threshold", "type": "float", "min": 50, "max": 95, "step": 1, "hint": "Exit Long if RSI >= this. Holy Grail Baseline: 72.0"},
    {"section": "risk", "key": "short_rsi_exit_threshold", "label": "🔴 Short RSI Exit Threshold", "type": "float", "min": 5, "max": 50, "step": 1, "hint": "Exit Short if RSI <= this. Holy Grail Baseline: 17.0"},
    {"section": "risk", "key": "partial_exit_fraction", "label": "RSI Exit Quantity Fraction", "type": "float", "min": 0.1, "max": 1.0, "step": 0.1, "hint": "Fraction of position to exit (1.0 = Full exit)."},
    {"section": "risk", "key": "partial_exit_mode", "label": "RSI Partial Exit Mode", "type": "text", "hint": "full / half / dynamic"},
    {"section": "risk", "key": "disable_once_per_day_rule", "label": "Disable Once-per-day Rule", "type": "bool", "hint": "Allow multiple trades per day on the same stock if true."},
    {"section": "risk", "key": "partial_profit_booking_enabled", "label": "Enable Partial Profit Targets", "type": "bool", "hint": "If true, exits partial quantity at defined profit percentage."},
    {"section": "risk", "key": "partial_profit_target_pct", "label": "Partial Profit Target (%)", "type": "percent", "min": 0.1, "max": 10.0, "step": 0.1, "hint": "Profit % to trigger partial exit."},
    {"section": "risk", "key": "partial_profit_fraction", "label": "Profit Target Exit Fraction", "type": "float", "min": 0.1, "max": 1.0, "step": 0.05, "hint": "Fallback fraction if directional fraction unset."},
    {"section": "risk", "key": "long_partial_profit_fraction", "label": "🟢 Long Partial Profit Fraction", "type": "float", "min": 0.1, "max": 1.0, "step": 0.05, "hint": "Optimized: 0.75 (book 75% at Long target, trail 25%)."},
    {"section": "risk", "key": "short_partial_profit_fraction", "label": "🔴 Short Partial Profit Fraction", "type": "float", "min": 0.1, "max": 1.0, "step": 0.05, "hint": "Optimized: 1.0 (full exit at Short target)."},
    {"section": "risk", "key": "r7_min_hold_candles", "label": "EMA50 Exit Min Hold (5m candles)", "type": "int", "min": 0, "max": 30, "step": 1, "hint": "Minimum 5-minute candles held before SELL_R7_EMA50_DYN_EXIT can exit."},
    {"section": "risk", "key": "math_risk_per_trade", "label": "Math watchlist risk / trade (%)", "type": "percent", "min": 0.5, "max": 10, "step": 0.5, "hint": "Max capital % risked per math/technical trade (slower orders)"},
    {"section": "risk", "key": "tsl_activation_ratio", "label": "TSL activation ratio", "type": "float", "min": 1.0, "max": 2.0, "step": 0.1, "hint": "TSL activates when profit reaches SL% × this ratio. Example: SL 0.5% + ratio 1.4 = activate at 0.7% profit"},
    {"section": "risk", "key": "paper_capital", "label": "Paper starting capital (₹)", "type": "int", "min": 1000, "max": 10000000, "step": 1000, "hint": "Initial bankroll on Day 1 for PAPER mode"},
    {"section": "risk", "key": "paper_compounding_enabled", "label": "📈 Paper Daily Compounding", "type": "bool", "hint": "Carry forward realized PAPER equity from previous closing day instead of resetting to paper_capital."},
    {"section": "risk", "key": "paper_slippage_pct", "label": "Paper Slippage (%)", "type": "percent", "min": 0.0, "max": 1.0, "step": 0.01, "hint": "Optional simulated adverse execution slippage (0% = exact LTP)."},
    {"section": "risk", "key": "regime_filter_enabled", "label": "Enable Market Regime Filter", "type": "bool-inline", "hint": "If ON, Longs only allowed on Bull days, Shorts only on Bear days."},
    {"section": "risk", "key": "tsl_mode_after_activation", "label": "TSL trailing mode (ON=Trailing, OFF=Locked)", "type": "bool", "hint": "ON: TSL moves up with price (trailing). OFF: TSL locks at breakeven after activation."},
    {"section": "risk", "key": "tsl_evaluate_on_candle_close", "label": "🕯️ Trail TSL on 5m Candle Close", "type": "bool", "hint": "ON matches backtest parity (tightens TSL only on closed 5-minute candles). OFF trails on every tick."},
    {"section": "risk", "key": "adaptive_mutations_enabled", "label": "🔒 Allow Daily Adaptive Setting Mutations", "type": "bool", "hint": "OFF freezes tuned risk/confidence parameters so 15:35 reflection never overwrites them."},
    {"section": "risk", "key": "adaptive_safety_blocks_execution", "label": "Adaptive safety blocks execution", "type": "bool", "hint": "ON lets adaptive safety suppress flagged strategy sets. OFF keeps alerts visible only, without blocking BUY/SELL execution."},
    {"section": "risk", "key": "allow_margin", "label": "🔴 Allow margin", "type": "bool", "hint": "⚠️ Turn this ON to use broker margin. Turn it OFF to trade with real capital only (recommended for safe mode)."},
    {"section": "risk", "key": "forced_buy_margin", "label": "🔥 Force buy with margin", "type": "bool", "hint": "⚠️ AGGRESSIVE: If enabled + Allow margin ON, buys maximum with 100% margin even if risk calc says 0."},
    {"section": "risk", "key": "margin_leverage", "label": "Margin leverage / buying power", "type": "float", "min": 1.0, "max": 5.0, "step": 0.5, "hint": "Choose how much extra buying power to unlock. 2.0 = 2x capital, 3.0 = 3x capital. Values above 5.0 are rejected."},
    {"section": "risk", "key": "position_size_margin", "label": "Margin position size (%)", "type": "percent", "min": 10, "max": 100, "step": 5, "hint": "Choose what percentage of the margin buying power is used per trade. 100% uses all available margin power. Values above 100% are rejected."},
    {"section": "strategy", "key": "max_open_positions", "label": "Max open positions", "type": "int", "min": 1, "max": 10, "step": 1, "hint": "Max simultaneous open positions (affects capital allocation)."},
    {"section": "strategy", "key": "min_confidence", "label": "Min AI confidence", "type": "int", "min": 0, "max": 100, "step": 5, "hint": "Minimum confidence (%) required for AI agent picks."},
    {"section": "strategy", "key": "buy_signal_lookback_candles", "label": "BUY signal lookback (candles)", "type": "int", "min": 1, "max": 10, "step": 1, "hint": "How many past candles to scan for BUY patterns (bullish reversals, breakouts)"},
    {"section": "strategy", "key": "sell_signal_lookback_candles", "label": "SELL signal lookback (candles)", "type": "int", "min": 1, "max": 10, "step": 1, "hint": "How many past candles to scan for SELL patterns (bearish reversals, breakdowns)"},
    {"section": "strategy", "key": "min_ws_candles_for_patterns", "label": "Min live WS candles (patterns)", "type": "int", "min": 1, "max": 10, "step": 1, "hint": "Minimum live websocket candles required to detect patterns."},
    {"section": "strategy", "key": "loop_interval_sec", "label": "Strategy loop interval (sec)", "type": "int", "min": 1, "max": 60, "step": 1, "hint": "Seconds between each strategy loop iteration."},
    {"section": "screener", "key": "screener_total_stocks", "label": "Screener: total stocks", "type": "int", "min": 5, "max": 50, "step": 1, "hint": "Total number of stocks the screener scans each run."},
    {"section": "screener", "key": "cognition_picks", "label": "Screener: cognition picks", "type": "int", "min": 1, "max": 10, "step": 1, "hint": "Number of stocks selected for cognitive analysis each morning."},
    {"section": "market_data", "key": "candle_interval_seconds", "label": "Candle size (seconds)", "type": "int", "min": 60, "max": 900, "step": 60, "hint": "300 = 5 minutes"},
    {"section": "market_data", "key": "health_min_ws_candles", "label": "Health check: min WS candles", "type": "int", "min": 1, "max": 30, "step": 1, "hint": "Minimum websocket candles to consider data healthy."},
    {"section": "market_data", "key": "scan_log_interval_sec", "label": "Full scan log interval (sec)", "type": "int", "min": 30, "max": 600, "step": 10, "hint": "Seconds between writing full scan logs."},
    {"section": "scheduling", "key": "cognition_cycle_interval_minutes", "label": "Cognition cycle interval (min)", "type": "int", "min": 5, "max": 120, "step": 5, "hint": "Minutes between cognition cycles."},
    {"section": "scheduling", "key": "cognition_agents_enabled", "label": "🤖 Enable 15m Cognition LLM Agents", "type": "bool", "hint": "OFF disables 15-minute LLM observation cycles to conserve RAM/API calls."},
]


def _strategy_set_fields() -> list[dict]:
    try:
        from core.strategy_sets import load_strategy_sets

        config = load_strategy_sets()
        set_defs = list(config.buy_sets) + list(config.sell_sets)
    except Exception as exc:
        logger.warning("Could not build strategy set settings: %s", exc)
        return []

    return [
        {
            "section": "strategy_sets",
            "key": set_def.name,
            "label": set_def.name,
            "type": "bool",
            "hint": "ON allows this strategy set to trigger normally. OFF disables this set completely.",
        }
        for set_def in set_defs
    ]


def get_field_schema() -> list[dict]:
    return BASE_FIELD_SCHEMA + _strategy_set_fields()


FIELD_SCHEMA: list[dict] = get_field_schema()


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for section, values in override.items():
        if section.startswith("_"):
            out[section] = values
            continue
        if not isinstance(values, dict):
            continue
        out.setdefault(section, {})
        out[section].update(values)
    return out


def load_settings(force: bool = False) -> dict:
    global _cache, _mtime
    path = SETTINGS_PATH

    with _lock:
        try:
            mtime = os.path.getmtime(path) if os.path.exists(path) else None
        except OSError:
            mtime = None

        if not force and _cache is not None and mtime == _mtime:
            return _cache

        data = copy.deepcopy(DEFAULTS)
        if os.path.exists(path):
            raw = safe_read_json(
                path,
                {},
                expected_type=dict,
                label="trading settings",
                log=logger,
            )
            # P2-5 FIX: a present-but-unreadable/corrupt file makes safe_read_json return
            # {}, which silently reverts the ENTIRE risk profile to DEFAULTS (margin off,
            # regime on, min-confidence 70…). Detect and ALERT instead of failing silent.
            if not raw:
                global _last_corrupt_alert
                import time as _t
                logger.error(
                    "🚨 trading_settings.json exists but read as EMPTY/corrupt — "
                    "reverting to DEFAULTS (a DIFFERENT risk profile). Fix the file!"
                )
                if _t.time() - _last_corrupt_alert > 300:
                    _last_corrupt_alert = _t.time()
                    try:
                        from core.alerts import alert_critical
                        alert_critical(
                            "trading_settings.json is corrupt/empty — system reverted to "
                            "DEFAULT risk settings. Verify config immediately."
                        )
                    except Exception:
                        pass
            data = _deep_merge(data, raw)

        data["_meta"] = {
            **data.get("_meta", {}),
            "loaded_at": datetime.now().isoformat(),
            "path": path,
        }
        data.setdefault("strategy_sets", {})
        for field in _strategy_set_fields():
            data["strategy_sets"].setdefault(field["key"], True)

        _cache = data
        _mtime = mtime
        return _cache


def save_settings(updates: dict) -> dict:
    """Merge section updates and write JSON file."""
    # P3-5: hold a cross-process lock across read-merge-write so concurrent writers
    # (dashboard + engine adaptive updater) cannot clobber each other.
    with _cross_process_lock():
        current = load_settings(force=True)
        merged = _deep_merge(current, updates)
        merged["_meta"] = {
            "version": 1,
            "updated_at": datetime.now().isoformat(),
            "updated_via": updates.get("_meta", {}).get("updated_via", "dashboard")
            if isinstance(updates.get("_meta"), dict) else "dashboard",
        }

        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        if not atomic_write_json(SETTINGS_PATH, merged, label="trading settings", log=logger):
            raise OSError(f"Failed to save {SETTINGS_PATH}")

        global _cache, _mtime
        with _lock:
            _cache = merged
            try:
                _mtime = os.path.getmtime(SETTINGS_PATH)
            except OSError:
                _mtime = None

    logger.info("Trading settings saved to %s", SETTINGS_PATH)
    return merged


def get(section: str, key: str, default: Any = None) -> Any:
    return load_settings().get(section, {}).get(key, default)


def get_section(section: str) -> dict:
    return dict(load_settings().get(section, {}))


def validate_updates(updates: dict) -> tuple[dict, list[str]]:
    """Validate and coerce dashboard POST body → sectioned dict."""
    errors: list[str] = []
    cleaned: dict = {}

    field_map = {(f["section"], f["key"]): f for f in get_field_schema()}

    for section, values in updates.items():
        if section.startswith("_") or not isinstance(values, dict):
            continue
        cleaned[section] = {}
        for key, raw in values.items():
            spec = field_map.get((section, key))
            if not spec:
                continue
            try:
                cleaned[section][key] = _coerce(spec, raw)
            except ValueError as e:
                errors.append(str(e))

    return cleaned, errors


def _coerce(spec: dict, raw: Any) -> Any:
    t = spec["type"]
    if t == "text":
        return str(raw).strip()

    if t == "bool" or t == "bool-inline":
        if isinstance(raw, bool):
            return raw
        return str(raw).lower() in ("1", "true", "yes", "on")

    if t == "int":
        v = int(float(raw))
        _range_check(spec, v)
        return v

    if t == "percent":
        v = float(raw)
        if v > 1 or v < -1:
            v = v / 100.0
        _range_check(spec, v * 100.0)
        return round(v, 6)

    if t == "float":
        v = float(raw)
        _range_check(spec, v)
        return round(v, 6)

    return raw


def _range_check(spec: dict, v: float):
    lo, hi = spec.get("min"), spec.get("max")
    if lo is not None and v < lo:
        raise ValueError(f"{spec['label']}: min {lo}")
    if hi is not None and v > hi:
        raise ValueError(f"{spec['label']}: max {hi}")
