# ============================================================
#   ALCOSOFT FINANCIAL SERVICES
#   core/data_fetcher.py — Live Market Data Engine
#   Subscribes to Kotak WebSocket, builds OHLCV candles,
#   stores rolling price history for strategy.py
# ============================================================

import asyncio
import time
import logging
import queue
import threading
from datetime import datetime, time as dt_time, timedelta
from collections import defaultdict, deque
import os

from core.trading_settings import get as cfg
from core.safe_io import atomic_write_json, safe_read_json

logger = logging.getLogger(__name__)

# ── Config ───────────────────────────────────────────────────
_active_client          = None
MAX_CANDLE_HISTORY      = 100          # Keep last 100 candles per stock


def _candle_interval_seconds() -> int:
    return int(cfg("market_data", "candle_interval_seconds", 300))


def _candle_bucket_minutes(now: datetime) -> int:
    mins = max(1, _candle_interval_seconds() // 60)
    return (now.minute // mins) * mins
BRIEFING_PATH           = "data/session_briefing.json"
TOKENS_CACHE_PATH       = "data/instrument_tokens.json"
FEED_STATS_PATH         = "data/feed_stats.json"
_subscribed_symbols = []           # currently subscribed stock list
_reconnect_attempts = 0            # retry counter
_max_reconnect = 10                # max retries
_reconnect_delay = 5               # initial delay seconds
_reconnect_lock = threading.RLock() # avoid simultaneous reconnect/deadlock
_reconnect_timer = None
# Fix D: _reconnect_lock (reentrant) is reused as the single connection mutex for
# ALL connect/subscribe sequences — timer reconnects, the direct restart_live_feed
# path (force_reconnect), and initial startup — so duplicate/concurrent WebSocket
# connections can never be opened. _client_epoch lets callbacks from a replaced
# (stale) client be ignored, so a killed session can't schedule fresh reconnects.
_client_epoch = 0

_sfeed_lock = threading.Lock()
_sfeed_loop = None
_sfeed_ws = None
_sfeed_stop_event = None
_sfeed_thread = None

_quotes_fallback_lock = threading.Lock()
_quotes_fallback_stop: threading.Event | None = None
_quotes_fallback_thread: threading.Thread | None = None


# ── In-Memory Storage ────────────────────────────────────────
# Latest raw tick per symbol
_latest_tick: dict[str, dict] = {}

# Official exchange day-open price per symbol (survives mid-day restarts)
_today_open: dict[str, float] = {}

# Rolling candle history per symbol (deque auto-drops oldest)
_candle_history: dict[str, deque] = defaultdict(
    lambda: deque(maxlen=MAX_CANDLE_HISTORY)
)

# Current building candle per symbol
_current_candle: dict[str, dict] = {}

# Instrument token → symbol mapping (for decoding websocket messages)
_token_to_symbol: dict[str, str] = {}

# Thread lock for safe concurrent access
_lock = threading.Lock()


# Tick stats — surfaced in logs / health checks
_tick_counts: dict[str, int] = defaultdict(int)
_last_tick_log: float = 0.0
_last_stats_publish: float = 0.0
_market_state_date = None

# Single background daemon writer for SQLite candles + throttled feed_stats JSON
_writer_queue: "queue.Queue[tuple[str, dict]]" = queue.Queue(maxsize=2000)
_writer_started: bool = False
_writer_start_lock = threading.Lock()


def _writer_worker():
    while True:
        item = _writer_queue.get()
        try:
            kind, payload = item
            if kind == "candle":
                from core.state_manager import save_historical_candle
                save_historical_candle(**payload)
            elif kind == "stats":
                atomic_write_json(FEED_STATS_PATH, payload, label="feed stats", log=logger)
        except Exception as e:
            logger.error("Feed background writer error (%s): %s", item[0] if item else "unknown", e)
        finally:
            _writer_queue.task_done()


def _ensure_writer_started():
    global _writer_started
    if _writer_started:
        return
    with _writer_start_lock:
        if not _writer_started:
            t = threading.Thread(target=_writer_worker, name="alcosoft-feed-writer", daemon=True)
            t.start()
            _writer_started = True


def _enqueue_candle_persist(payload: dict):
    _ensure_writer_started()
    try:
        _writer_queue.put_nowait(("candle", payload))
    except queue.Full:
        logger.warning("Feed writer queue full — dropping candle persist for %s", payload.get("symbol"))


def _feed_stats_snapshot_locked() -> dict:
    tick_counts = dict(_tick_counts)
    return {
        "updated_at": datetime.now().isoformat(),
        "subscribed": list(_subscribed_symbols),
        "symbols_with_ticks": list(_latest_tick.keys()),
        "tick_counts": tick_counts,
        "tick_total": sum(tick_counts.values()),
        "last_tick_ts": _last_tick_timestamp,
        "candle_counts": {
            s: len(_candle_history[s]) + (1 if s in _current_candle else 0)
            for s in _subscribed_symbols
        },
    }


def _publish_feed_stats(force: bool = False):
    global _last_stats_publish
    now = time.time()
    if not force and now - _last_stats_publish < 5:
        return
    with _lock:
        snapshot = _feed_stats_snapshot_locked()
    if force:
        if atomic_write_json(FEED_STATS_PATH, snapshot, label="feed stats", log=logger):
            _last_stats_publish = now
    else:
        _ensure_writer_started()
        try:
            _writer_queue.put_nowait(("stats", snapshot))
            _last_stats_publish = now
        except queue.Full:
            pass


def get_feed_stats() -> dict:
    """Returns live-feed health: symbols, tick counts, candle counts."""
    with _lock:
        return _feed_stats_snapshot_locked()


def get_last_tick_age_seconds() -> float | None:
    """Seconds since last WebSocket tick arrived, or None if no tick received today."""
    ts = _last_tick_timestamp
    if ts <= 0:
        return None
    return max(0.0, time.time() - ts)


def reset_daily_market_state():
    """Clear prior-day ticks/candles/counts cleanly before market open."""
    global _last_tick_log, _last_stats_publish, _last_tick_timestamp, _reconnect_attempts, _market_state_date
    with _lock:
        _latest_tick.clear()
        _today_open.clear()
        _candle_history.clear()
        _current_candle.clear()
        _tick_counts.clear()
        _last_tick_log = 0.0
        _last_stats_publish = 0.0
        _last_tick_timestamp = 0.0
        _reconnect_attempts = 0
        _market_state_date = datetime.now().date()
    _publish_feed_stats(force=True)
    logger.info("🧹 [DataFetcher] Cleared daily in-memory tick & candle caches.")


def finalize_open_candles():
    """Flush any still-forming today candles (e.g. 15:25 close) into history & SQLite at EOD."""
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    closed = []
    with _lock:
        for sym in list(_current_candle.keys()):
            candle = _current_candle.pop(sym)
            if not str(candle.get("bucket", "")).startswith(today_prefix):
                continue
            if candle.get("end_ttq", 0) > 0 and candle.get("start_ttq", 0) > 0:
                candle["volume"] = max(0.0, candle["end_ttq"] - candle["start_ttq"])
            else:
                candle["volume"] = 0.0
            _candle_history[sym].append(candle)
            closed.append((sym, candle))
    for sym, candle in closed:
        logger.info(
            f"🕯️ EOD Candle finalized: {sym} | {candle['bucket']} | "
            f"O:{candle['open']:.2f} H:{candle['high']:.2f} L:{candle['low']:.2f} C:{candle['close']:.2f}"
        )
        _enqueue_candle_persist({
            "symbol": sym,
            "timeframe": "5m",
            "bucket_time": f"{candle['bucket']}:00",
            "open_price": candle["open"],
            "high_price": candle["high"],
            "low_price": candle["low"],
            "close_price": candle["close"],
            "volume": candle["volume"],
        })
    if closed:
        _publish_feed_stats(force=True)


# ── WebSocket Callbacks ──────────────────────────────────────
def _on_message(message, epoch=None):
    """
    Called every time a price tick arrives from Kotak WebSocket.
    NeoAPI wraps live ticks as {"type": "stock_feed", "data": [ {...}, ... ]}.
    """
    global _reconnect_attempts, _last_tick_log
    if epoch is not None and epoch != _client_epoch:
        return
    _reconnect_attempts = 0
    _reset_keepalive()
    try:
        ticks = _extract_ticks(message)
        for tick in ticks:
            _process_tick(tick)

        # Periodic summary so logs show ALL symbols getting data
        now = time.time()
        if ticks and now - _last_tick_log >= 120:
            _last_tick_log = now
            with _lock:
                active = {s: _tick_counts[s] for s in _subscribed_symbols if _tick_counts.get(s, 0) > 0}
                silent = [s for s in _subscribed_symbols if _tick_counts.get(s, 0) == 0]
            logger.info(
                f"📡 Live feed | ticks received: {len(active)}/{len(_subscribed_symbols)} symbols | "
                f"active={list(active.keys())[:8]}{'...' if len(active) > 8 else ''}"
            )
            if silent:
                logger.warning(f"📡 No ticks yet for: {silent[:10]}{'...' if len(silent) > 10 else ''}")

    except (TypeError, KeyError, ValueError) as e:
        logger.error(
            "Tick parse error (%s): %s",
            type(e).__name__, e,
            exc_info=True,
        )
    except Exception as e:
        logger.critical(
            "Unexpected tick handler error (%s): %s",
            type(e).__name__, e,
            exc_info=True,
        )


def _extract_ticks(message) -> list[dict]:
    """Normalise NeoAPI callback payloads into a list of tick dicts."""
    if message is None:
        return []

    if isinstance(message, str):
        return []

    if isinstance(message, list):
        return [t for t in message if isinstance(t, dict)]

    if isinstance(message, dict):
        msg_type = message.get("type")
        if msg_type == "stock_feed":
            data = message.get("data", [])
            return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []
        if msg_type == "quotes":
            data = message.get("data")
            if isinstance(data, list):
                return [t for t in data if isinstance(t, dict)]
            if isinstance(data, dict):
                return [data]
            return []
        if "tk" in message:
            return [message]

    return []


def _parse_float(value) -> float:
    try:
        if value is None or value == "":
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _process_tick(tick: dict):
    """Processes a single price tick into candle data."""
    token = str(tick.get("tk", "") or tick.get("instrument_token", ""))
    ltp = _parse_float(
        tick.get("ltp")
        or tick.get("last_traded_price")
        or tick.get("last_price")
        or tick.get("iv")  # index feed
    )
    volume = _parse_float(tick.get("v") or tick.get("volume"))
    day_open = _parse_float(tick.get("o") or tick.get("open_price"))

    if not token or ltp <= 0:
        return

    symbol = _token_to_symbol.get(token)
    if not symbol:
        # 🚨 CRITICAL: If token mapping is missing, tick is lost!
        logger.debug(
            f"⚠️  TICK DROPPED: token={token} not in mapping. "
            f"Known tokens: {list(_token_to_symbol.keys())[:5]}..."
        )
        return

    _tick_counts[symbol] += 1

    now = datetime.now()
    if _market_state_date is not None and now.date() != _market_state_date:
        reset_daily_market_state()

    with _lock:
        if day_open > 0 and symbol not in _today_open:
            _today_open[symbol] = day_open

        # Update latest tick
        _latest_tick[symbol] = {
            "symbol":    symbol,
            "ltp":       ltp,
            "volume":    volume,
            "timestamp": now.isoformat(),
        }

        # Build OHLCV candle strictly from tick LTP (day cumulative H/L on quotes contaminate 5m highs/lows)
        _build_candle(symbol, ltp, volume, now)

    _publish_feed_stats()


def _build_candle(
    symbol: str,
    ltp: float,
    volume: float,
    now: datetime,
    tick_open: float = 0,
    tick_high: float = 0,
    tick_low: float = 0,
):
    """
    Aggregates ticks into 5-minute OHLCV candles.
    When a candle period ends, pushes it to history and starts fresh.
    """
    # F024: Don't build candles outside market hours to prevent indicator contamination
    market_open_time = dt_time(9, 15)
    market_close_time = dt_time(15, 30)
    current_time = now.time()
    if current_time < market_open_time or current_time > market_close_time:
        return

    bucket_minute = _candle_bucket_minutes(now)
    bucket_key    = now.strftime(f"%Y-%m-%d %H:{bucket_minute:02d}")


    if symbol not in _current_candle:
        # First tick ever for this symbol
        _current_candle[symbol] = _new_candle(bucket_key, ltp, volume)
        return

    candle = _current_candle[symbol]

    if candle["bucket"] != bucket_key:
        # Finalize volume using TTQ Delta method
        if candle["end_ttq"] > 0 and candle["start_ttq"] > 0:
            candle["volume"] = max(0.0, candle["end_ttq"] - candle["start_ttq"])
        else:
            candle["volume"] = 0.0

        # New 5-min period started — save completed candle to history
        _candle_history[symbol].append(candle)
        logger.info(f"🕯️ Candle closed: {symbol} | {candle['bucket']} | O:{candle['open']:.2f} H:{candle['high']:.2f} L:{candle['low']:.2f} C:{candle['close']:.2f} V:{candle['volume']}")

        # FX10: Persist finalized candle via background writer queue (non-blocking)
        _enqueue_candle_persist({
            "symbol": symbol,
            "timeframe": "5m",
            "bucket_time": f"{candle['bucket']}:00",
            "open_price": candle["open"],
            "high_price": candle["high"],
            "low_price": candle["low"],
            "close_price": candle["close"],
            "volume": candle["volume"],
        })

        # Start fresh candle
        _current_candle[symbol] = _new_candle(bucket_key, ltp, volume)
    else:
        # Update current candle solely from live LTP ticks
        candle["high"]   = max(candle["high"], ltp)
        candle["low"]    = min(candle["low"], ltp)
        candle["close"]  = ltp
        
        # TTQ Volume Updates (Handle partial updates)
        if volume > 0:
            candle["end_ttq"] = volume
            if candle["start_ttq"] == 0:
                candle["start_ttq"] = volume


def _new_candle(bucket_key: str, ltp: float, volume: float) -> dict:
    return {
        "bucket": bucket_key,
        "open":   ltp,
        "high":   ltp,
        "low":    ltp,
        "close":  ltp,
        "volume": 0.0,
        "start_ttq": volume,
        "end_ttq": volume,
    }



# ── WebSocket Keepalive — prevents Kotak 4-min idle disconnect ────────────────
# Kotak closes WebSocket after ~4 minutes of silence.
# We track last tick timestamp; if >3 min silent, we DO NOT send anything (avoid double-subscribe bug)
# Instead, we let Kotak's natural keepalive handle it. If it still dies, reconnect.

_last_tick_timestamp = 0.0  # Track last tick time


def _reset_keepalive():
    """Update last tick timestamp. Don't send explicit keepalive pings."""
    global _last_tick_timestamp
    _last_tick_timestamp = time.time()
    # Removed the Timer-based ping — let Kotak's native keepalive work


def _send_keepalive():
    """DEPRECATED — no longer used. Kept for backward compatibility."""
    pass


def _on_open(message, epoch=None):
    if epoch is not None and epoch != _client_epoch:
        return
    logger.info("✅ WebSocket connection opened.")


def _seconds_until_next_market_open(now: datetime | None = None) -> float:
    from core.market_calendar import MARKET_OPEN, is_trading_day

    now = now or datetime.now()
    candidate = now.date()
    if is_trading_day(candidate) and now.time() < MARKET_OPEN:
        next_open = datetime.combine(candidate, MARKET_OPEN)
    else:
        while True:
            candidate = candidate + timedelta(days=1)
            if is_trading_day(candidate):
                next_open = datetime.combine(candidate, MARKET_OPEN)
                break

    return max(30.0, (next_open - now).total_seconds() + 5)


def _schedule_reconnect_after_market_open():
    global _reconnect_timer
    delay = _seconds_until_next_market_open()
    logger.info(f"Market not open. Scheduling reconnect at next market open (in {delay:.0f}s)")
    with _reconnect_lock:
        if _reconnect_timer:
            _reconnect_timer.cancel()
        _reconnect_timer = threading.Timer(delay, _do_reconnect)
        _reconnect_timer.daemon = True
        _reconnect_timer.start()


def _on_close(message, epoch=None):
    global _subscribed_symbols, _reconnect_attempts, _reconnect_timer
    # Fix D: ignore callbacks from a client we've already replaced. A killed
    # (stale) session must NOT schedule new reconnects — that was the storm.
    if epoch is not None and epoch != _client_epoch:
        logger.debug(
            "Ignoring stale WebSocket close from epoch %s (current %s).",
            epoch, _client_epoch,
        )
        return
    logger.warning(f"⚠️ WebSocket closed: {message}")

    if not _subscribed_symbols:
        logger.info("No symbols to re-subscribe. Skipping reconnect.")
        return

    if not _is_market_open():
        _schedule_reconnect_after_market_open()
        return

    # Market open hai → immediate reconnect attempt
    _schedule_reconnect()


def _on_error(error, epoch=None):
    if epoch is not None and epoch != _client_epoch:
        logger.debug(
            "Ignoring stale WebSocket error from epoch %s (current %s).",
            epoch, _client_epoch,
        )
        return
    logger.error(
        "❌ WebSocket error | type=%s | msg=%s | symbols=%s | attempt=%s",
        type(error).__name__,
        error,
        len(_subscribed_symbols),
        _reconnect_attempts + 1,
        exc_info=not isinstance(error, str),
    )
    if _subscribed_symbols and not (_reconnect_timer and _reconnect_timer.is_alive()):
        _schedule_reconnect()


def _is_market_open():
    """Trading day + regular session (9:15–15:30)."""
    from core.market_calendar import is_market_session_open
    return is_market_session_open()

def _schedule_reconnect():
    global _reconnect_timer, _reconnect_attempts
    if not _is_market_open():
        _schedule_reconnect_after_market_open()
        return

    with _reconnect_lock:
        if _reconnect_timer:
            _reconnect_timer.cancel()               # ← yeh add karo
            _reconnect_timer = None
        if _reconnect_attempts >= _max_reconnect:
            logger.error('Max reconnect attempts reached. Manual restart needed.')
            try:
                from core.alerts import alert_critical
                alert_critical(
                    f'WebSocket feed DEAD after {_max_reconnect} reconnect attempts. '
                    f'Positions are unmonitored by software SL. Manual restart required.'
                )
            except Exception:
                pass
            return
        delay = min(_reconnect_delay * (2 ** _reconnect_attempts), 300)
        logger.info(f"Scheduling reconnect in {delay}s (attempt {_reconnect_attempts+1}/{_max_reconnect})")
        _reconnect_timer = threading.Timer(delay, _do_reconnect)
        _reconnect_timer.daemon = True
        _reconnect_timer.start()

def _do_reconnect():
    global _reconnect_attempts, _subscribed_symbols
    with _reconnect_lock:
        _reconnect_attempts += 1
        attempt_num = _reconnect_attempts   # snapshot inside lock for logging
        try:
            logger.info(
                "Reconnecting WebSocket (attempt %d/%d)...",
                attempt_num, _max_reconnect,
            )
            # F006 FIX: start_live_feed() must NOT reset _reconnect_attempts.
            # It is called here mid-reconnect-sequence; the counter must survive
            # into the except branch so _schedule_reconnect() can correctly
            # evaluate whether max_reconnect has been reached.
            start_live_feed(_subscribed_symbols, _is_reconnect=True)
            # Only reset on confirmed success (subscribe completed without exception)
            _reconnect_attempts = 0
            logger.info("Reconnection successful (attempt %d).", attempt_num)
        except (ConnectionError, OSError, TimeoutError) as e:
            logger.error(
                "WebSocket reconnect network error (attempt %d/%d): %s",
                attempt_num, _max_reconnect, e,
            )
            _schedule_reconnect()
        except Exception as e:
            logger.critical(
                "WebSocket reconnect failed (attempt %d/%d): %s",
                attempt_num, _max_reconnect, e,
                exc_info=True,
            )
            _schedule_reconnect()


# ── Public Interface ─────────────────────────────────────────
def get_latest_tick(symbol: str) -> dict | None:
    """Returns the most recent price tick for a symbol."""
    with _lock:
        return _latest_tick.get(symbol)


def get_forming_open(symbol: str) -> float | None:
    """Returns the open price of today's currently forming candle, or None if stale/missing."""
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    with _lock:
        candle = _current_candle.get(symbol)
        if not candle or not str(candle.get("bucket", "")).startswith(today_prefix):
            return None
        return candle["open"]


def get_today_open(symbol: str) -> float | None:
    """Returns today's official exchange open (from tick feed) if seen, else earliest today candle open."""
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    with _lock:
        official_open = _today_open.get(symbol)
        if official_open and official_open > 0:
            return official_open
        for candle in _candle_history.get(symbol, ()):
            bucket = str(candle.get("bucket", ""))
            if bucket.startswith(today_prefix):
                return candle["open"]
        current = _current_candle.get(symbol)
        if current and str(current.get("bucket", "")).startswith(today_prefix):
            return current["open"]
        return None


def get_candle_history(symbol: str, include_current: bool = True) -> list[dict]:
    """
    Returns list of completed OHLCV candles (oldest → newest).
    strategy.py uses this for RSI/MACD calculations.
    Minimum 26 candles needed for MACD, 14 for RSI.
    """
    with _lock:
        history = list(_candle_history[symbol])
        # Current candle is still forming; callers that need closed candles only
        # should pass include_current=False.
        if include_current and symbol in _current_candle:
            history.append(_current_candle[symbol])
        return history


def get_all_symbols() -> list[str]:
    """Returns all symbols currently being tracked."""
    with _lock:
        return list(_latest_tick.keys())


def has_enough_history(symbol: str, min_candles: int = 26, include_current: bool = True) -> bool:
    """
    Returns True if we have enough candle history for indicators.
    MACD needs 26 candles minimum. RSI needs 14.
    Don't trade until this returns True.
    """
    return len(get_candle_history(symbol, include_current=include_current)) >= min_candles


# ── Instrument Token Resolver ─────────────────────────────────
def fix_briefing_trading_symbols(briefing: dict):
    """Set trading_symbol from instrument token cache (e.g. INFY → INFY-EQ)."""
    if not os.path.exists(TOKENS_CACHE_PATH):
        symbols = []
        for key in ("approved_stocks", "watchlist"):
            symbols.extend(s.get("ticker") for s in briefing.get(key, []) if s.get("ticker"))
        if symbols:
            resolve_instrument_tokens(list(dict.fromkeys(symbols)))

    if not os.path.exists(TOKENS_CACHE_PATH):
        return

    token_cache = safe_read_json(
        TOKENS_CACHE_PATH,
        {},
        expected_type=dict,
        label="instrument token cache",
        log=logger,
    )

    for stock_list_key in ("approved_stocks", "watchlist"):
        for stock in briefing.get(stock_list_key, []):
            sym = stock.get("ticker", "")
            if sym in token_cache:
                ts = token_cache[sym].get("trading_symbol")
                if ts:
                    stock["trading_symbol"] = ts


def purge_invalid_token_cache():
    """Remove wrong series (BL/NC/etc.) from instrument_tokens.json."""
    if not os.path.exists(TOKENS_CACHE_PATH):
        return
    cached = safe_read_json(
        TOKENS_CACHE_PATH,
        {},
        expected_type=dict,
        label="instrument token cache",
        log=logger,
    )
    cleaned = {k: v for k, v in cached.items() if _is_valid_equity_entry(k, v)}
    if len(cleaned) != len(cached):
        os.makedirs("data", exist_ok=True)
        atomic_write_json(TOKENS_CACHE_PATH, cleaned, label="instrument token cache", log=logger)
        logger.info(
            f"Purged {len(cached) - len(cleaned)} invalid token(s) from cache."
        )


def resolve_instrument_tokens(symbols: list[str]) -> list[dict]:
    """
    Converts stock symbols (e.g. 'RELIANCE') to Kotak instrument tokens.
    Caches results to avoid repeated API calls.
    Returns list of {"instrument_token": "...", "exchange_segment": "nse_cm"}
    
    🚨 CRITICAL: If a symbol fails to resolve, its ticks will be SILENTLY DROPPED.
    All requested symbols MUST resolve successfully.
    """
    from core.kotak_client import get_client
    client = get_client()

    # Load cache if exists
    cached = {}
    if os.path.exists(TOKENS_CACHE_PATH):
        cached = safe_read_json(
            TOKENS_CACHE_PATH,
            {},
            expected_type=dict,
            label="instrument token cache",
            log=logger,
        )

    tokens_list = []
    updated     = False
    failed_symbols = []

    for symbol in symbols:
        if symbol in cached and _is_valid_equity_entry(symbol, cached[symbol]):
            token_info = cached[symbol]
        else:
            if symbol in cached:
                logger.warning(
                    f"Invalid cached token for {symbol} "
                    f"({cached[symbol].get('trading_symbol')}). Re-resolving..."
                )
                del cached[symbol]
            logger.info(f"Resolving instrument token for {symbol}...")
            try:
                result = client.search_scrip(
                    exchange_segment="nse_cm",
                    symbol=symbol,
                    expiry="",
                    option_type="",
                    strike_price="",
                )
                # search_scrip returns a list — take the equity match
                scrip = _find_equity_scrip(result, symbol)
                if not scrip:
                    logger.error(
                        f"🚨 CRITICAL: Could not resolve token for {symbol} — "
                        f"ticks for this symbol will be LOST during market!"
                    )
                    failed_symbols.append(symbol)
                    continue

                token_raw = scrip.get("pSymbol") or scrip.get("token") or scrip.get("instrument_token")
                trading_sym = _safe_str(scrip.get("pTrdSymbol")) or f"{symbol}-EQ"
                if not trading_sym.upper().endswith("-EQ"):
                    logger.warning(
                        f"{symbol}: non-EQ trading symbol {trading_sym} — skipping"
                    )
                    failed_symbols.append(symbol)
                    continue

                token_info = {
                    "instrument_token": str(token_raw),
                    "exchange_segment": "nse_cm",
                    "trading_symbol":   trading_sym,
                }
                logger.info(
                    f"  ✅ {symbol} → token={token_info['instrument_token']} "
                    f"| {trading_sym}"
                )
                cached[symbol] = token_info
                updated = True
            except Exception as e:
                logger.error(
                    f"🚨 CRITICAL: Token resolution FAILED for {symbol}: {e} — "
                    f"ticks will be LOST!"
                )
                failed_symbols.append(symbol)
                continue

        tokens_list.append({
            "instrument_token": token_info["instrument_token"],
            "exchange_segment": token_info["exchange_segment"],
        })
        # R2: guard shared _token_to_symbol dict writes.
        with _lock:
            _token_to_symbol[str(token_info["instrument_token"])] = symbol

    # Save updated cache
    if updated:
        os.makedirs("data", exist_ok=True)
        atomic_write_json(TOKENS_CACHE_PATH, cached, label="instrument token cache", log=logger)
        logger.info("Instrument token cache updated.")

    if failed_symbols:
        logger.error(
            f"🚨 RESOLUTION FAILED for {len(failed_symbols)} symbols: {failed_symbols} — "
            f"Emergency squareoff will NOT be able to get prices for these!"
        )
        # F014: Check if any open positions are affected by resolution failure
        try:
            from core.state_manager import get_open_positions
            open_syms = {str(p.get('symbol', '')).upper() for p in get_open_positions()}
            affected = [s for s in failed_symbols if s.upper() in open_syms]
            if affected:
                logger.critical(
                    'OPEN POSITIONS %s have NO live price feed — '
                    'software SL will NOT fire for these symbols!',
                    affected,
                )
                try:
                    from core.alerts import alert_critical
                    alert_critical(
                        f'Open positions {affected} have no live price feed. '
                        f'Only broker-side SL-M protects them.'
                    )
                except Exception:
                    pass
        except Exception:
            pass

    return tokens_list


def _safe_str(value) -> str:
    """Kotak CSV fields are often int/float — never call .upper() on raw values."""
    if value is None:
        return ""
    return str(value).strip()


def _find_equity_scrip(results, symbol: str) -> dict | None:
    """
    Pick NSE cash-market EQ scrip only.
    Kotak master CSV: pSymbolName = RELIANCE, pSymbol = token (int), pTrdSymbol = RELIANCE-EQ.
    """
    if not results:
        return None
    if isinstance(results, dict):
        if "error" in results or "Error" in results:
            logger.warning(f"Scrip search error for {symbol}: {results}")
            return None
        if "data" in results:
            results = results["data"]
        elif "message" in results:
            logger.warning(f"Scrip search: {results.get('message')}")
            return None
    if not isinstance(results, list):
        return None

    sym_upper = symbol.upper()
    candidates = []

    for scrip in results:
        # pSymbol is numeric token — NOT the company name
        name = _safe_str(scrip.get("pSymbolName") or scrip.get("symbol")).upper()
        if name != sym_upper:
            continue

        trading = _safe_str(scrip.get("pTrdSymbol") or scrip.get("trading_symbol"))
        series  = _safe_str(scrip.get("pSeries") or scrip.get("series")).upper()

        if trading.upper().endswith("-EQ") or series == "EQ":
            return scrip
        candidates.append(scrip)

    for scrip in candidates:
        trading = _safe_str(scrip.get("pTrdSymbol")).upper()
        if trading and not any(
            trading.endswith(suffix)
            for suffix in ("-BL", "-BE", "-NC", "-N1", "-N2", "-IL")
        ):
            return scrip

    logger.warning(f"No EQ scrip found for {symbol} in {len(results)} results")
    return None


def _is_valid_equity_entry(symbol: str, entry: dict) -> bool:
    """Reject cached tokens that point to block/bond series."""
    trading = _safe_str(entry.get("trading_symbol")).upper()
    if not trading:
        return False
    if trading.endswith("-EQ"):
        return True
    bad_suffixes = ("-BL", "-BE", "-NC", "-N1", "-N2", "-IL")
    return not any(trading.endswith(s) for s in bad_suffixes)


def _sfeed_msg_to_tick(msg) -> dict | None:
    """Normalize kotakneoapi v3 SFeedScrip / SFeedScripLite objects into canonical tick dicts."""
    if isinstance(msg, dict):
        return msg
    msg_type = getattr(msg, "type", None)
    if msg_type not in ("scrip", "scrip_lite"):
        return None
    token = getattr(msg, "instrument_token", None)
    ltp = getattr(msg, "last_traded_price", None)
    if not token or not ltp:
        return None
    return {
        "tk": str(token),
        "ltp": float(ltp),
        "v": float(getattr(msg, "volume_traded_today", 0.0) or 0.0),
        "o": float(getattr(msg, "open_price", 0.0) or 0.0),
        "c": float(getattr(msg, "close_price", 0.0) or 0.0),
    }


def _quotes_row_to_tick(row: dict) -> dict | None:
    """Normalize Kotak REST quotes() item into canonical LTP + TTQ tick dict."""
    if not isinstance(row, dict):
        return None
    token = row.get("exchange_token") or row.get("instrument_token") or row.get("tk")
    ltp = _parse_float(row.get("ltp") or row.get("last_traded_price"))
    if not token or ltp <= 0:
        return None
    ohlc = row.get("ohlc") if isinstance(row.get("ohlc"), dict) else {}
    return {
        "tk": str(token),
        "ltp": ltp,
        # Prefer cumulative day volume fields over last_volume (which may be last-trade qty)
        "v": _parse_float(
            row.get("volume")
            or row.get("total_volume")
            or row.get("total_traded_volume")
            or row.get("ttq")
            or row.get("v")
            or row.get("last_volume")
        ),
        "o": _parse_float(ohlc.get("open")),
        "c": _parse_float(ohlc.get("close")),
    }


def _poll_quotes_once(client, instrument_tokens: list[dict], epoch: int) -> int:
    """Fetch a single REST quotes snapshot for up to 50 tokens per batch and feed _on_message."""
    if not instrument_tokens or not hasattr(client, "quotes"):
        return 0
    ticks: list[dict] = []
    for i in range(0, len(instrument_tokens), 49):
        batch = instrument_tokens[i:i + 49]
        res = client.quotes(instrument_tokens=batch, quote_type="all")
        rows = res.get("data", []) if isinstance(res, dict) else res
        if isinstance(rows, list):
            for row in rows:
                t = _quotes_row_to_tick(row)
                if t is not None:
                    ticks.append(t)
    if ticks:
        _on_message(ticks, epoch)
    return len(ticks)


def _stop_quotes_fallback():
    global _quotes_fallback_stop, _quotes_fallback_thread
    with _quotes_fallback_lock:
        stop_ev = _quotes_fallback_stop
        thr = _quotes_fallback_thread
        _quotes_fallback_stop = None
        _quotes_fallback_thread = None
    if stop_ev is not None:
        stop_ev.set()
    if thr is not None and thr is not threading.current_thread() and thr.is_alive():
        try:
            thr.join(timeout=3.0)
        except Exception:
            pass


def _start_quotes_fallback(client, instrument_tokens: list[dict], epoch: int):
    """Backup Kotak REST quotes(all) poller if SFeedWebSocket fails or disconnects during market hours."""
    global _quotes_fallback_stop, _quotes_fallback_thread
    _stop_quotes_fallback()
    stop_ev = threading.Event()

    def _poller():
        logger.warning("⚠️ SFeed unavailable — activating Kotak REST quotes fallback (%d symbols).", len(instrument_tokens))
        while not stop_ev.is_set() and epoch == _client_epoch:
            if not _is_market_open():
                break
            try:
                _poll_quotes_once(client, instrument_tokens, epoch)
            except Exception as exc:
                logger.warning("Quotes fallback poll error: %s", exc)
            stop_ev.wait(3.0)
        logger.info("Quotes fallback poller exited cleanly.")

    thr = threading.Thread(target=_poller, name=f"alcosoft-quotes-fallback-{epoch}", daemon=True)
    with _quotes_fallback_lock:
        _quotes_fallback_stop = stop_ev
        _quotes_fallback_thread = thr
    thr.start()


def _close_client_websocket(client):
    """Explicitly close & join any old SFeedWebSocket/NeoWebSocket threads to prevent leaks."""
    global _sfeed_loop, _sfeed_ws, _sfeed_stop_event, _sfeed_thread
    _stop_quotes_fallback()

    with _sfeed_lock:
        loop = _sfeed_loop
        ws = _sfeed_ws
        stop_ev = _sfeed_stop_event
        thr = _sfeed_thread
        _sfeed_loop = None
        _sfeed_ws = None
        _sfeed_stop_event = None
        _sfeed_thread = None

    if loop is not None and not loop.is_closed():
        try:
            async def _safe_close():
                if stop_ev is not None:
                    stop_ev.set()
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception:
                        pass

            loop.call_soon_threadsafe(lambda: asyncio.create_task(_safe_close()))
        except Exception:
            pass
    if thr is not None and thr is not threading.current_thread() and thr.is_alive():
        try:
            thr.join(timeout=5.0)
        except Exception:
            pass

    if client is None:
        return
    try:
        ws_obj = getattr(client, "NeoWebSocket", None)
        if not ws_obj:
            return
        for attr in ("hsWebsocket", "hsiWebsocket"):
            sock = getattr(ws_obj, attr, None)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        current_thr = threading.current_thread()
        for thr_attr in ("hsw_thread", "hsi_thread"):
            t = getattr(ws_obj, thr_attr, None)
            if t is not None and t is not current_thr and t.is_alive():
                try:
                    t.join(timeout=5.0)
                except Exception:
                    pass
        try:
            client.NeoWebSocket = None
        except Exception:
            pass
    except Exception as e:
        logger.debug("WebSocket cleanup error (non-fatal): %s", e)


def _start_sfeed_stream(client, instrument_tokens: list[dict], my_epoch: int):
    """Run kotakneoapi v3 SFeedWebSocket on a dedicated managed asyncio daemon thread."""
    global _sfeed_loop, _sfeed_ws, _sfeed_stop_event, _sfeed_thread
    from neo_api_client.websocket.feed.models import WsToken

    ws_tokens = [
        WsToken(t.get("exchange_segment", "nse_cm"), str(t["instrument_token"]))
        for t in instrument_tokens
    ]
    ready_evt = threading.Event()
    err_box: dict[str, Exception | None] = {"error": None}

    def _runner():
        global _sfeed_ws
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        with _sfeed_lock:
            _sfeed_loop = loop
            _sfeed_stop_event = stop_ev

        async def _consume():
            global _sfeed_ws
            ws = client.create_websocket(
                max_reconnect_attempts=5,
                reconnect_delay=5,
                ping_interval=20,
            )
            with _sfeed_lock:
                _sfeed_ws = ws

            async def _watch_stop():
                await stop_ev.wait()
                try:
                    await ws.close()
                except Exception:
                    pass

            watcher = asyncio.create_task(_watch_stop())
            try:
                async with ws:
                    await ws.subscribe_scrips(ws_tokens)
                    _on_open(f"Kotak SFeed connected ({len(ws_tokens)} symbols)", my_epoch)
                    ready_evt.set()
                    async for msg in ws:
                        if stop_ev.is_set() or my_epoch != _client_epoch:
                            break
                        tick = _sfeed_msg_to_tick(msg)
                        if tick is not None:
                            _stop_quotes_fallback()
                            _on_message([tick], my_epoch)
            finally:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
                with _sfeed_lock:
                    if _sfeed_ws is ws:
                        _sfeed_ws = None

        try:
            loop.run_until_complete(_consume())
            if not stop_ev.is_set() and my_epoch == _client_epoch and _subscribed_symbols:
                _on_close("SFeed stream ended", my_epoch)
        except Exception as exc:
            if not stop_ev.is_set() and my_epoch == _client_epoch:
                err_box["error"] = exc
                ready_evt.set()
                _on_error(exc, my_epoch)
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
            except Exception:
                pass
            with _sfeed_lock:
                if _sfeed_loop is loop:
                    _sfeed_loop = None
                    _sfeed_stop_event = None
                    _sfeed_thread = None

    thr = threading.Thread(target=_runner, name=f"alcosoft-sfeed-{my_epoch}", daemon=True)
    with _sfeed_lock:
        _sfeed_thread = thr
    thr.start()

    ready_evt.wait(timeout=15.0)
    if err_box["error"] is not None:
        if _is_market_open():
            _start_quotes_fallback(client, instrument_tokens, my_epoch)
        raise err_box["error"]
    if not ready_evt.is_set():
        logger.warning("SFeed handshake timed out (>15s); starting quotes fallback.")
        if _is_market_open():
            _start_quotes_fallback(client, instrument_tokens, my_epoch)
    elif _is_market_open():
        try:
            seeded = _poll_quotes_once(client, instrument_tokens, my_epoch)
            logger.info("📡 Seeded initial quotes snapshot for %d/%d symbols.", seeded, len(instrument_tokens))
        except Exception as exc:
            logger.debug("Initial quotes seed skipped: %s", exc)


# ── Startup: Subscribe to Live Feed ──────────────────────────
def start_live_feed(symbols: list[str], _is_reconnect: bool = False):
    """
    Starts (or restarts) WebSocket subscription for price ticks.

    _is_reconnect=True is set by _do_reconnect() to signal that this call is
    part of a reconnect sequence. In that mode, _reconnect_attempts is NOT
    reset here — _do_reconnect() owns the counter and resets it only on
    confirmed success (after this function returns without raising).

    On initial startup (_is_reconnect=False), the counter is reset here
    because no reconnect sequence is in progress.
    """
    global _active_client, _subscribed_symbols, _reconnect_attempts, _tick_counts, _client_epoch, _reconnect_timer

    with _reconnect_lock:
        if _reconnect_timer:
            _reconnect_timer.cancel()
            _reconnect_timer = None

        symbols = list(dict.fromkeys(symbols))  # dedupe, preserve order
        logger.info(f"Starting live feed for {len(symbols)} symbols: {symbols}")
        _tick_counts.clear()

        from core.kotak_client import get_client
        client = get_client()

        # Bump epoch FIRST so old client's close callback during cleanup is ignored
        _client_epoch += 1
        my_epoch = _client_epoch

        with _lock:
            old_client = _active_client
            _active_client = client

            # Register epoch-tagged WebSocket callbacks
            client.on_message = lambda m: _on_message(m, my_epoch)
            client.on_open    = lambda m: _on_open(m, my_epoch)
            client.on_close   = lambda m: _on_close(m, my_epoch)
            client.on_error   = lambda e: _on_error(e, my_epoch)

            _subscribed_symbols = symbols.copy()

        if old_client is not None and old_client is not client:
            _close_client_websocket(old_client)
        elif old_client is client:
            # Close existing NeoWebSocket socket before re-subscribing to prevent duplicate hsw_threads
            _close_client_websocket(client)

        if not _is_reconnect:
            _reconnect_attempts = 0

        _publish_feed_stats(force=True)

        instrument_tokens = resolve_instrument_tokens(symbols)
        if not instrument_tokens:
            logger.error("No instrument tokens resolved. Cannot start feed.")
            _publish_feed_stats(force=True)
            if _is_reconnect:
                raise RuntimeError("No instrument tokens resolved during reconnect")
            return

        logger.info(f"Subscribing to {len(instrument_tokens)} instruments...")
        try:
            if hasattr(client, "create_websocket"):
                _start_sfeed_stream(client, instrument_tokens, my_epoch)
            else:
                client.subscribe(
                    instrument_tokens=instrument_tokens,
                    isIndex=False,
                    isDepth=False,
                )
            logger.info(f"✅ Subscribed to live feed: {[t['instrument_token'] for t in instrument_tokens]}")

            _publish_feed_stats(force=True)

            # Keep the connection alive with keepalive ping
            _reset_keepalive()

        except (ConnectionError, OSError, TimeoutError) as e:
            logger.error(
                "❌ WebSocket subscribe failed (network) | symbols=%s | %s",
                len(instrument_tokens), e,
            )
            if _is_reconnect:
                raise   # F006: let _do_reconnect()'s except branch track the counter
            _schedule_reconnect()
        except Exception as e:
            logger.error(
                "❌ WebSocket subscribe failed | symbols=%s | %s",
                len(instrument_tokens), e,
                exc_info=True,
            )
            if _is_reconnect:
                raise   # F006: let _do_reconnect()'s except branch track the counter
            _schedule_reconnect()


def restart_live_feed():
    """
    R1 FIX: Rebind the WebSocket feed onto the CURRENT broker client.

    Called after core.kotak_client.force_reconnect() creates a fresh session for
    order placement. Without this, the feed keeps its reference to the OLD client
    (_active_client) and silently dies on the invalidated session while orders keep
    working — blinding the software stop-loss / exit checks.

    start_live_feed() re-fetches the client via get_client(), so it binds to the
    new session and re-registers callbacks + re-subscribes.
    """
    global _subscribed_symbols
    syms = list(_subscribed_symbols)
    if not syms:
        logger.info("restart_live_feed: no subscribed symbols yet; nothing to rebind.")
        return
    logger.warning("♻️ Restarting live feed onto refreshed broker session (%d symbols)", len(syms))
    try:
        start_live_feed(syms, _is_reconnect=False)
    except Exception as e:
        logger.error("restart_live_feed failed: %s", e, exc_info=True)
        _schedule_reconnect()



def stop_live_feed(symbols: list[str] | None = None):
    global _active_client, _subscribed_symbols, _reconnect_timer, _client_epoch
    with _reconnect_lock:
        _client_epoch += 1
        if _reconnect_timer:
            _reconnect_timer.cancel()
            _reconnect_timer = None
        with _lock:
            syms = list(symbols) if symbols else list(_subscribed_symbols)
            _subscribed_symbols = []
            client = _active_client
            _active_client = None

    _publish_feed_stats(force=True)

    if client is None:
        logger.warning("No active client to unsubscribe from.")
        logger.info("Live feed stopped.")
        return

    try:
        if syms and not hasattr(client, "create_websocket"):
            instrument_tokens = resolve_instrument_tokens(syms)
            if instrument_tokens:
                client.un_subscribe(
                    instrument_tokens=instrument_tokens,
                    isIndex=False,
                    isDepth=False,
                )
    except Exception as e:
        logger.debug("WebSocket unsubscribe error on stop (non-fatal): %s", e)
    finally:
        _close_client_websocket(client)

    logger.info("Live feed stopped.")
