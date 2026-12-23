# -*- coding: utf-8 -*-
"""
core/regime_filter.py
─────────────────────
Market Regime Filter — Dual Engine Edition

Dynamically pulls parameters from trading_settings.json
Calculates both Bull and Bear regimes based on Nifty 50 gap breadth.
"""

import logging
import time as _time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dt_time
from typing import Optional

from core import trading_settings
from core.market_calendar import is_trading_day

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# Module-level cache (persists for the trading day)
# ─────────────────────────────────────────────────────────────
_cache_date: Optional[date] = None
_cache_bull: bool = False
_cache_bear: bool = False
_last_attempt_ts: float = 0.0
_RETRY_COOLDOWN_SEC = 5.0


def reset_regime_cache():
    """Clear daily cached regime state (called on new trading day reset)."""
    global _cache_date, _cache_bull, _cache_bear, _last_attempt_ts
    _cache_date = None
    _cache_bull = False
    _cache_bear = False
    _last_attempt_ts = 0.0


def is_bull_day() -> bool:
    """Returns True if today qualifies as a strong-gap bull day."""
    _ensure_computed()
    return _cache_bull


def is_bear_day() -> bool:
    """Returns True if today qualifies as a strong-gap bear day."""
    _ensure_computed()
    return _cache_bear


def _ensure_computed():
    global _cache_date, _cache_bull, _cache_bear, _last_attempt_ts
    today = date.today()
    if _cache_date == today:
        return

    if not is_trading_day(today):
        return

    now_ts = _time.time()
    if now_ts - _last_attempt_ts < _RETRY_COOLDOWN_SEC:
        return
    _last_attempt_ts = now_ts

    bull_res, bear_res, is_final = _compute_regimes()
    _cache_bull = bull_res
    _cache_bear = bear_res
    if not is_final:
        return

    _cache_date = today

    # Send alerts only once final regime is determined for today
    try:
        from core.alerts import NotificationService
        today_str = datetime.now().strftime("%d %b %Y")

        if bull_res:
            msg = f"🟢 <b>BULL REGIME CONFIRMED — {today_str}</b>\nUniverse gap up threshold met. Long Engine ENABLED."
            logger.info("[RegimeFilter] BULL REGIME CONFIRMED — Long Engine ENABLED.")
            NotificationService.broadcast(msg, priority="HIGH")
        elif bear_res:
            msg = f"🔴 <b>BEAR REGIME CONFIRMED — {today_str}</b>\nUniverse gap down threshold met. Short Engine ENABLED."
            logger.info("[RegimeFilter] BEAR REGIME CONFIRMED — Short Engine ENABLED.")
            NotificationService.broadcast(msg, priority="HIGH")
        else:
            msg = f"⚪ <b>NO REGIME — {today_str}</b>\nMarket is sideways. Both engines BLOCKED."
            logger.info("[RegimeFilter] NO REGIME — Market is sideways. Both engines BLOCKED.")
            NotificationService.broadcast(msg, priority="HIGH")
    except Exception as e:
        logger.warning(f"[RegimeFilter] Telegram alert failed: {e}")


def _compute_regimes() -> tuple[bool, bool, bool]:
    """
    Check today's open vs yesterday's close for all Midcap 50 stocks.

    today_open  → Today's WebSocket first tick (data_fetcher.get_today_open)
    prev_close  → Upstox daily candle API (last completed prior-day close)

    Returns (is_bull, is_bear, is_final). If ticks are not ready yet before
    09:18 IST, returns (False, False, False) so the next loop retries without
    permanently locking NO REGIME or freezing the event loop.
    """
    try:
        now = datetime.now()
        today = now.date()

        # Wait non-blockingly for market open stabilization (9:15:15 IST)
        if now.time() < dt_time(9, 15, 15):
            logger.debug("[RegimeFilter] Waiting for 09:15:15 tick stabilization before locking regime.")
            return False, False, False

        bull_gap_pct     = float(trading_settings.get("risk", "regime_bull_gap_pct",      0.006))
        bear_gap_pct     = float(trading_settings.get("risk", "regime_bear_gap_pct",     -0.006))
        bull_breadth_pct = float(trading_settings.get("risk", "regime_bull_breadth_pct", 0.30))
        bear_breadth_pct = float(trading_settings.get("risk", "regime_bear_breadth_pct", 0.50))
        min_sample_size  = int(trading_settings.get("risk", "regime_min_sample_stocks",   30))

        from screener.morning_screener import MIDCAP_50, _fetch_yahoo_history
        from core import data_fetcher

        get_open_fn = getattr(data_fetcher, "get_today_open", data_fetcher.get_forming_open)

        open_prices: dict[str, float] = {}
        skipped_no_tick = 0
        for symbol in MIDCAP_50:
            today_open = get_open_fn(symbol)
            if today_open is None or today_open <= 0:
                skipped_no_tick += 1
            else:
                open_prices[symbol] = float(today_open)

        if not open_prices:
            if now.time() < dt_time(9, 18, 0):
                logger.info("[RegimeFilter] 0 today ticks arrived yet — retrying shortly.")
                return False, False, False
            logger.warning("[RegimeFilter] No today ticks received by 09:18 — failing CLOSED (NO REGIME).")
            return False, False, True

        def _fetch_prev_close(symbol: str) -> tuple[str, float | None]:
            try:
                df = _fetch_yahoo_history(symbol, period="5d", interval="1d", timeout=5.0)
                if df is None or df.empty:
                    return symbol, None
                df = df.copy()
                df.columns = [c.lower() for c in df.columns]
                df.dropna(subset=["close"], inplace=True)
                # Ensure prev_close is strictly from prior trading days (< today)
                try:
                    df = df[df.index.date < today]
                except Exception:
                    pass
                if df.empty:
                    return symbol, None
                prev_close = float(df["close"].iloc[-1])
                return symbol, (prev_close if prev_close > 0 else None)
            except Exception:
                return symbol, None

        prev_closes: dict[str, float] = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_fetch_prev_close, sym) for sym in open_prices]
            for fut in as_completed(futures):
                sym, prev_close = fut.result()
                if prev_close is not None:
                    prev_closes[sym] = prev_close

        bull_count = 0
        bear_count = 0
        total_count = 0
        for symbol, today_open in open_prices.items():
            prev_close = prev_closes.get(symbol)
            if not prev_close:
                continue
            gap_pct = (today_open - prev_close) / prev_close
            total_count += 1
            if gap_pct >= bull_gap_pct:
                bull_count += 1
            elif gap_pct <= bear_gap_pct:
                bear_count += 1

        if skipped_no_tick > 0:
            logger.info(f"[RegimeFilter] Skipped {skipped_no_tick} stocks (no today WebSocket tick yet)")

        effective_min = min(min_sample_size, len(MIDCAP_50))
        if total_count < effective_min and now.time() < dt_time(9, 18, 0):
            logger.info(
                f"[RegimeFilter] Only {total_count}/{effective_min} stocks ready — retrying until 09:18."
            )
            return False, False, False

        if total_count == 0:
            logger.warning("[RegimeFilter] No valid prev_close pairs — failing CLOSED (NO REGIME, both engines blocked).")
            return False, False, True

        bull_ratio = bull_count / total_count
        bear_ratio = bear_count / total_count

        logger.info(
            f"[RegimeFilter] Bull Breadth: {bull_ratio*100:.1f}% (need {bull_breadth_pct*100:.0f}%), "
            f"Bear Breadth: {bear_ratio*100:.1f}% (need {bear_breadth_pct*100:.0f}%) "
            f"[{total_count} stocks sampled, {skipped_no_tick} skipped]"
        )

        is_bull = bull_ratio >= bull_breadth_pct
        is_bear = bear_ratio >= bear_breadth_pct

        # Can't be both. If somehow both meet threshold, prefer bear (safer).
        if is_bull and is_bear:
            is_bull = False

        return is_bull, is_bear, True

    except Exception as e:
        logger.error(f"[RegimeFilter] Computation error: {e} — failing CLOSED (NO REGIME).")
        return False, False, True


def force_bull(value: bool = True):
    global _cache_date, _cache_bull, _cache_bear
    _cache_date = date.today()
    _cache_bull = value
    _cache_bear = False
    logger.warning(f"[RegimeFilter] MANUAL OVERRIDE: bull forced to {value}")

def force_bear(value: bool = True):
    global _cache_date, _cache_bull, _cache_bear
    _cache_date = date.today()
    _cache_bull = False
    _cache_bear = value
    logger.warning(f"[RegimeFilter] MANUAL OVERRIDE: bear forced to {value}")
