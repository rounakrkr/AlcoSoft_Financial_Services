import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from core.safe_io import atomic_write_json, safe_float, safe_int, safe_read_json


logger = logging.getLogger(__name__)

_lock = threading.RLock()
_wal_enabled = False
_last_stale_briefing_alert_ts = 0.0

DB_PATH = "data/alcosoft.db"
POSITIONS_PATH = "data/positions.json"
BRIEFING_PATH = "data/session_briefing.json"
TRADING_SESSION_STATE_PATH = "data/trading_session_state.json"
LEGACY_AGENT_TABLE = "war" + "_room_log"
TRADING_STATES = {"ACTIVE", "LIQUIDATING", "FLAT_LOCKED", "HALTED"}

FALLBACK_BRIEFING = {
    "generated_at": None,
    "session_type": "SAFE_FALLBACK",
    "market_bias": "NEUTRAL",
    "approved_stocks": [],
    "watchlist": [],
    "avoid_list": [],
}

os.makedirs("data", exist_ok=True)


@contextmanager
def _get_conn():
    global _wal_enabled
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        if not _wal_enabled:
            conn.execute("PRAGMA journal_mode = WAL")
            _wal_enabled = True
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_historical_candle(symbol: str, timeframe: str, bucket_time: str, open_price: float, high_price: float, low_price: float, close_price: float, volume: float):
    """
    Passively persists finalized OHLCV candles to the local historical database.
    Uses UPSERT to overwrite any partial candle writes from mid-crash states.
    """
    _lock.acquire()
    try:
        with _get_conn() as conn:
            conn.execute('''
                INSERT INTO historical_candles 
                (symbol, timeframe, bucket_time, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, timeframe, bucket_time) DO UPDATE SET
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    close=excluded.close,
                    volume=excluded.volume
            ''', (symbol, timeframe, bucket_time, open_price, high_price, low_price, close_price, volume))
    except Exception as e:
        logger.error(f"Failed to persist historical candle for {symbol}: {e}")
    finally:
        _lock.release()


def _add_column_if_missing(conn, table: str, column: str, col_type: str):
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            logger.warning("Column migration skipped for %s.%s: %s", table, column, exc)


def _table_exists(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _migrate_agent_decision_log(conn):
    if not _table_exists(conn, LEGACY_AGENT_TABLE):
        return

    try:
        existing = conn.execute("SELECT COUNT(*) FROM agent_decision_log").fetchone()[0]
        if existing == 0:
            conn.execute(f"""
                INSERT INTO agent_decision_log
                (timestamp, round_number, agent, symbol, verdict, confidence, reasons, concern)
                SELECT timestamp, round_number, agent, symbol, verdict, confidence, reasons, concern
                FROM {LEGACY_AGENT_TABLE}
            """)
        conn.execute(f"DROP TABLE {LEGACY_AGENT_TABLE}")
        logger.info("Legacy agent decision table migrated.")
    except sqlite3.DatabaseError as exc:
        logger.warning("Legacy agent decision migration skipped: %s", exc)


def _repair_invalid_open_positions(conn) -> int:
    now = datetime.now().isoformat()
    cursor = conn.execute("""
        UPDATE trades
        SET status = 'INVALID',
            exit_time = COALESCE(exit_time, ?),
            notes = CASE
                WHEN notes IS NULL OR notes = ''
                    THEN 'INVALID_NON_POSITIVE_QUANTITY'
                ELSE notes || '|INVALID_NON_POSITIVE_QUANTITY'
            END
        WHERE status = 'OPEN' AND quantity <= 0
    """, (now,))
    repaired = cursor.rowcount or 0
    if repaired:
        logger.error("Repaired %d invalid OPEN position(s) with non-positive quantity.", repaired)
    return repaired


def initialize_db():
    with _get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS trades (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                date                TEXT NOT NULL,
                symbol              TEXT NOT NULL,
                trading_symbol      TEXT,
                action              TEXT NOT NULL,
                quantity            INTEGER NOT NULL,
                entry_price         REAL,
                exit_price          REAL,
                stop_loss           REAL,
                trailing_sl         REAL,
                target_price        REAL,
                kotak_order_id      TEXT,
                kotak_sl_order_id   TEXT,
                pnl                 REAL,
                status              TEXT NOT NULL,
                strategy            TEXT,
                confidence          INTEGER,
                trading_mode        TEXT,
                entry_time          TEXT,
                exit_time           TEXT,
                notes               TEXT
            );

            CREATE TABLE IF NOT EXISTS daily_stats (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                date            TEXT UNIQUE NOT NULL,
                total_trades    INTEGER DEFAULT 0,
                winning_trades  INTEGER DEFAULT 0,
                losing_trades   INTEGER DEFAULT 0,
                gross_pnl       REAL DEFAULT 0.0,
                capital_start   REAL,
                capital_end     REAL,
                agent_decision_calls INTEGER DEFAULT 0,
                notes           TEXT
            );

            CREATE TABLE IF NOT EXISTS agent_decision_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp    TEXT NOT NULL,
                round_number INTEGER,
                agent        TEXT,
                symbol       TEXT,
                verdict      TEXT,
                confidence   INTEGER,
                reasons      TEXT,
                concern      TEXT
            );

            CREATE TABLE IF NOT EXISTS historical_candles (
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                bucket_time TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume REAL,
                UNIQUE(symbol, timeframe, bucket_time)
            );
        """)

        _add_column_if_missing(conn, "trades", "trading_symbol", "TEXT")
        _add_column_if_missing(conn, "trades", "trailing_sl", "REAL")
        _add_column_if_missing(conn, "trades", "target_price", "REAL")
        _add_column_if_missing(conn, "trades", "kotak_sl_order_id", "TEXT")
        _add_column_if_missing(conn, "trades", "exit_price_source", "TEXT")
        _add_column_if_missing(conn, "trades", "reconciliation_status", "TEXT")
        _add_column_if_missing(conn, "trades", "tsl_activated", "BOOLEAN DEFAULT 0")
        _add_column_if_missing(conn, "trades", "tsl_activation_price", "REAL")
        _add_column_if_missing(conn, "trades", "tsl_mode", "TEXT DEFAULT 'trailing'")
        _add_column_if_missing(conn, "trades", "entry_ws_candles", "INTEGER DEFAULT 0")
        _add_column_if_missing(conn, "daily_stats", "agent_decision_calls", "INTEGER DEFAULT 0")
        _add_column_if_missing(conn, "daily_stats", "broker_buying_power", "REAL")
        _add_column_if_missing(conn, "daily_stats", "realized_equity", "REAL")
        _add_column_if_missing(conn, "daily_stats", "unrealized_pnl", "REAL")
        _add_column_if_missing(conn, "daily_stats", "estimated_total_equity", "REAL")

        # Performance indexes for high-frequency loop, dashboard, and reflection queries
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_trades_status_qty ON trades(status, quantity);
            CREATE INDEX IF NOT EXISTS idx_trades_date_status ON trades(date, status);
            CREATE INDEX IF NOT EXISTS idx_trades_symbol_date_status ON trades(symbol, date, status);
            CREATE INDEX IF NOT EXISTS idx_agent_log_ts ON agent_decision_log(timestamp);
            CREATE INDEX IF NOT EXISTS idx_cand_sym_tf_time ON historical_candles(symbol, timeframe, bucket_time);
        """)

        _migrate_agent_decision_log(conn)
        _repair_invalid_open_positions(conn)

    logger.info("Database initialized.")


def prune_old_historical_candles(keep_days: int = 45, run_vacuum: bool = False) -> int:
    """Prune old intraday historical_candles rows beyond `keep_days` to keep DB compact."""
    cutoff = (datetime.now() - timedelta(days=max(7, int(keep_days)))).strftime("%Y-%m-%d")
    deleted = 0
    with _lock:
        try:
            with _get_conn() as conn:
                cur = conn.execute(
                    "DELETE FROM historical_candles WHERE substr(bucket_time, 1, 10) < ?",
                    (cutoff,),
                )
                deleted = cur.rowcount or 0
            if run_vacuum and deleted > 0:
                vconn = sqlite3.connect(DB_PATH, timeout=30)
                try:
                    vconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    vconn.execute("VACUUM")
                finally:
                    vconn.close()
        except Exception as exc:
            logger.warning("Failed pruning old historical_candles: %s", exc)
    return deleted


def expire_stale_paper_open_positions() -> int:
    """Close/expire orphaned prior-day PAPER INTRADAY open positions after crashes."""
    mode = os.getenv("TRADING_MODE", "PAPER").strip().upper()
    strategy_type = os.getenv("STRATEGY_TYPE", "INTRADAY").strip().upper()
    if mode != "PAPER" or strategy_type != "INTRADAY":
        return 0
    today = datetime.now().strftime("%Y-%m-%d")
    now = datetime.now().isoformat()
    with _lock:
        with _get_conn() as conn:
            cur = conn.execute("""
                UPDATE trades
                SET status = 'CLOSED',
                    exit_price = COALESCE(exit_price, entry_price),
                    pnl = COALESCE(pnl, 0.0),
                    exit_time = COALESCE(exit_time, ?),
                    exit_price_source = COALESCE(exit_price_source, 'stale_paper_recovery'),
                    notes = CASE
                        WHEN notes IS NULL OR notes = '' THEN 'STALE_PRIOR_DAY_RECOVERY'
                        ELSE notes || '|STALE_PRIOR_DAY_RECOVERY'
                    END
                WHERE status = 'OPEN' AND date < ? AND UPPER(COALESCE(trading_mode, 'PAPER')) = 'PAPER'
            """, (now, today))
            cnt = cur.rowcount or 0
    if cnt:
        _update_positions_json()
        logger.warning("Recovered %d stale prior-day PAPER OPEN position(s).", cnt)
    return cnt


def initialize_daily_capital(require_trading_day: bool = False):
    """
    Daily Capital Re-Anchoring:
    Initializes capital_start before trading begins and supports true multi-day PAPER compounding.
    """
    now = datetime.now()
    if require_trading_day:
        from core.market_calendar import is_trading_day
        if not is_trading_day(now.date()):
            return

    today = now.strftime("%Y-%m-%d")
    mode = os.getenv("TRADING_MODE", "PAPER").strip().upper()
    with _lock:
        with _get_conn() as conn:
            row = conn.execute("SELECT capital_start FROM daily_stats WHERE date = ?", (today,)).fetchone()
            if row and row["capital_start"] is not None:
                return  # Already locked in

            open_cnt = conn.execute(
                "SELECT COUNT(*) FROM trades WHERE status = 'OPEN' AND quantity > 0"
            ).fetchone()[0]
            if open_cnt > 0:
                logger.warning("Skipping capital_start initialization: positions are open.")
                return

            capital_start = None
            try:
                if mode == "PAPER":
                    from core.trading_settings import get as cfg
                    base_paper = float(cfg("risk", "paper_capital", 100000))
                    compounding = bool(cfg("risk", "paper_compounding_enabled", True))
                    if compounding:
                        # Prefer true closing realized_equity (unaffected by intraday margin or NULL gaps)
                        prev = conn.execute("""
                            SELECT realized_equity, capital_end, capital_start
                            FROM daily_stats
                            WHERE date < ? AND (realized_equity IS NOT NULL OR capital_end IS NOT NULL)
                            ORDER BY date DESC LIMIT 1
                        """, (today,)).fetchone()
                        if prev:
                            if prev["realized_equity"] is not None:
                                capital_start = float(prev["realized_equity"])
                            elif prev["capital_end"] is not None:
                                capital_start = float(prev["capital_end"])
                            if capital_start is not None:
                                logger.info("Re-anchored PAPER capital to previous closing equity: ₹%.2f", capital_start)
                    if capital_start is None:
                        capital_start = base_paper
                        logger.info("Initialized PAPER capital from config: ₹%.2f", capital_start)
                else:
                    # LIVE mode
                    from core.market_calendar import is_trading_day
                    from datetime import time as dt_time
                    t = now.time()
                    if not is_trading_day(now.date()) or not (dt_time(8, 45) <= t <= dt_time(15, 30)):
                        return

                    from core.order_executor import _get_available_capital, is_capital_fresh
                    avail = _get_available_capital(force_refresh=True)
                    if not is_capital_fresh() or avail <= 0:
                        logger.warning(
                            "Skipping LIVE capital_start init: broker capital not fresh "
                            "(avail=₹%.2f). Will retry next cycle.", avail
                        )
                        return
                    gross_row = conn.execute(
                        "SELECT gross_pnl FROM daily_stats WHERE date = ?", (today,)
                    ).fetchone()
                    gross = safe_float(gross_row["gross_pnl"], 0.0) if gross_row else 0.0
                    capital_start = avail - gross
                    logger.info("Initialized LIVE capital from broker API: ₹%.2f", capital_start)

                if capital_start is not None:
                    cap_end = capital_start if mode == "PAPER" else None
                    real_eq = capital_start if mode == "PAPER" else None
                    est_eq = capital_start if mode == "PAPER" else None
                    conn.execute("""
                        INSERT INTO daily_stats (
                            date, capital_start, capital_end, realized_equity, estimated_total_equity
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(date) DO UPDATE SET
                            capital_start = excluded.capital_start,
                            capital_end = COALESCE(daily_stats.capital_end, excluded.capital_end),
                            realized_equity = COALESCE(daily_stats.realized_equity, excluded.realized_equity),
                            estimated_total_equity = COALESCE(daily_stats.estimated_total_equity, excluded.estimated_total_equity)
                    """, (today, capital_start, cap_end, real_eq, est_eq))
            except Exception as e:
                logger.critical("Failed to initialize capital_start. Left NULL. Err: %s", e)


def _sanitize_position(row: sqlite3.Row | dict) -> dict:
    data = dict(row)
    data["symbol"] = str(data.get("symbol", "")).strip().upper()
    data["trading_symbol"] = data.get("trading_symbol") or data["symbol"]
    data["quantity"] = safe_int(data.get("quantity"), 0)
    for key in ("entry_price", "exit_price", "stop_loss", "trailing_sl", "target_price", "pnl"):
        if key in data and data.get(key) is not None:
            data[key] = safe_float(data.get(key), 0.0)
    data["confidence"] = safe_int(data.get("confidence"), 0)
    return data


def _default_trading_session_state() -> dict:
    now = datetime.now().isoformat()
    return {
        "state": "ACTIVE",
        "entries_enabled": True,
        "reason": "BOOT_DEFAULT",
        "updated_at": now,
        "locked_at": None,
        "resumed_at": now,
    }


def _normalize_trading_session_state(raw: dict | None) -> dict:
    state = _default_trading_session_state()
    if isinstance(raw, dict):
        state.update(raw)

    state["state"] = str(state.get("state") or "ACTIVE").strip().upper()
    if state["state"] not in TRADING_STATES:
        state["state"] = "ACTIVE"

    state["entries_enabled"] = bool(state.get("entries_enabled")) and state["state"] == "ACTIVE"
    state["reason"] = str(state.get("reason") or "")
    return state


def get_trading_session_state() -> dict:
    raw = safe_read_json(
        TRADING_SESSION_STATE_PATH,
        _default_trading_session_state(),
        expected_type=dict,
        label="trading session state",
        log=logger,
    )
    state = _normalize_trading_session_state(raw)
    if state != raw:
        atomic_write_json(TRADING_SESSION_STATE_PATH, state, label="trading session state", log=logger)
    return state


def set_trading_session_state(state: str, reason: str = "") -> dict:
    normalized_state = str(state or "").strip().upper()
    if normalized_state not in TRADING_STATES:
        raise ValueError(f"Invalid trading session state: {state}")

    now = datetime.now().isoformat()
    current = get_trading_session_state()
    current.update({
        "state": normalized_state,
        "entries_enabled": normalized_state == "ACTIVE",
        "reason": str(reason or normalized_state),
        "updated_at": now,
    })
    if normalized_state in {"LIQUIDATING", "FLAT_LOCKED", "HALTED"}:
        current["locked_at"] = current.get("locked_at") or now
    if normalized_state == "ACTIVE":
        current["resumed_at"] = now
        current["locked_at"] = None

    atomic_write_json(TRADING_SESSION_STATE_PATH, current, label="trading session state", log=logger)
    logger.warning(
        "Trading session state set to %s | entries_enabled=%s | reason=%s",
        current["state"],
        current["entries_enabled"],
        current["reason"],
    )
    return current


def lock_entries(reason: str = "ENTRIES_LOCKED") -> dict:
    return set_trading_session_state("FLAT_LOCKED", reason)


def mark_liquidating(reason: str = "LIQUIDATING") -> dict:
    return set_trading_session_state("LIQUIDATING", reason)


def resume_entries(reason: str = "RESUME_TRADING") -> dict:
    return set_trading_session_state("ACTIVE", reason)


def entries_are_enabled() -> bool:
    state = get_trading_session_state()
    return state.get("state") == "ACTIVE" and bool(state.get("entries_enabled"))


def reset_daily_trading_session_state(reason: str = "NEW_TRADING_DAY_RESET") -> dict:
    """Reset prior-day FLAT_LOCKED/HALTED locks so the new trading day starts ACTIVE."""
    return set_trading_session_state("ACTIVE", reason)


def save_open_position(trade_data: dict):
    now = datetime.now().isoformat()
    symbol = str(trade_data.get("symbol", "")).strip().upper()
    if not symbol:
        logger.error("Cannot save open position without symbol: %s", trade_data)
        return

    quantity = safe_int(trade_data.get("quantity"), 0)
    if quantity <= 0:
        logger.error("Refusing to save invalid open position for %s: quantity=%r", symbol, trade_data.get("quantity"))
        return
    entry_price = safe_float(trade_data.get("entry_price"), 0.0)
    stop_loss = safe_float(trade_data.get("stop_loss"), 0.0)
    trailing_sl = safe_float(trade_data.get("trailing_sl", stop_loss), stop_loss)
    target_price = safe_float(trade_data.get("target_price"), 0.0)
    entry_ws_candles = safe_int(trade_data.get("entry_ws_candles"), 0)
    reconciliation_status = trade_data.get("reconciliation_status")
    mode = os.getenv("TRADING_MODE", "PAPER").strip().upper() or "PAPER"

    with _lock:
        with _get_conn() as conn:
            existing = conn.execute("""
                SELECT id FROM trades
                WHERE symbol = ? AND status = 'OPEN'
                ORDER BY id DESC LIMIT 1
            """, (symbol,)).fetchone()

            if existing:
                conn.execute("""
                    UPDATE trades
                    SET trading_symbol = ?, quantity = ?, entry_price = ?,
                        stop_loss = ?, trailing_sl = ?, target_price = ?,
                        strategy = ?, confidence = ?, trading_mode = ?,
                        kotak_order_id = ?, kotak_sl_order_id = ?, notes = ?,
                        entry_ws_candles = ?, reconciliation_status = ?
                    WHERE id = ?
                """, (
                    trade_data.get("trading_symbol", symbol),
                    quantity,
                    entry_price,
                    stop_loss,
                    trailing_sl,
                    target_price,
                    trade_data.get("strategy", ""),
                    safe_int(trade_data.get("confidence"), 0),
                    mode,
                    trade_data.get("order_id", ""),
                    trade_data.get("sl_order_id", ""),
                    trade_data.get("notes", ""),
                    entry_ws_candles,
                    reconciliation_status,
                    existing["id"],
                ))
                trade_data["db_id"] = existing["id"]
            else:
                cursor = conn.execute("""
                    INSERT INTO trades (
                        date, symbol, trading_symbol, action, quantity,
                        entry_price, stop_loss, trailing_sl, target_price,
                        status, strategy, confidence, trading_mode,
                        kotak_order_id, kotak_sl_order_id, entry_time, notes,
                        entry_ws_candles, reconciliation_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    datetime.now().strftime("%Y-%m-%d"),
                    symbol,
                    trade_data.get("trading_symbol", symbol),
                    trade_data.get("action", "LONG"),
                    quantity,
                    entry_price,
                    stop_loss,
                    trailing_sl,
                    target_price,
                    "OPEN",
                    trade_data.get("strategy", ""),
                    safe_int(trade_data.get("confidence"), 0),
                    mode,
                    trade_data.get("order_id", ""),
                    trade_data.get("sl_order_id", ""),
                    now,
                    trade_data.get("notes", ""),
                    entry_ws_candles,
                    reconciliation_status,
                ))
                trade_data["db_id"] = cursor.lastrowid

    _update_positions_json()
    logger.info("Position saved: %s x%s | Target: %s | SL: %s", symbol, quantity, target_price, stop_loss)


def recover_open_position(trade_data: dict) -> bool:
    trade = dict(trade_data)
    trade.setdefault("order_id", "BROKER-RECOVERED")
    trade.setdefault("notes", "Recovered from broker reconciliation")
    save_open_position(trade)
    return True


def update_open_position_from_broker(symbol: str, updates: dict) -> bool:
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        return False

    allowed = {
        "trading_symbol": str,
        "quantity": int,
        "entry_price": float,
        "stop_loss": float,
        "trailing_sl": float,
        "target_price": float,
        "strategy": str,
        "kotak_order_id": str,
        "kotak_sl_order_id": str,
        "notes": str,
    }
    fields = []
    values = []
    for key, caster in allowed.items():
        if key not in updates:
            continue
        value = updates[key]
        if caster is int:
            value = safe_int(value, 0)
        elif caster is float:
            value = safe_float(value, 0.0)
        else:
            value = str(value or "")
        fields.append(f"{key} = ?")
        values.append(value)

    if not fields:
        return False

    values.append(symbol)
    with _get_conn() as conn:
        cursor = conn.execute(
            f"UPDATE trades SET {', '.join(fields)} WHERE symbol = ? AND status = 'OPEN'",
            tuple(values),
        )

    _update_positions_json()
    return cursor.rowcount > 0


def mark_position_reconciled_closed(symbol: str, exit_price: float, reason: str) -> bool:
    return close_position(symbol, exit_price, reason)


def mark_position_reconciliation_pending(
    symbol: str,
    reason: str,
    detail: str = "",
    exit_price_source: str = "missing_quote",
) -> bool:
    now = datetime.now().isoformat()
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        return False

    note = reason if not detail else f"{reason}:{detail}"
    with _get_conn() as conn:
        cursor = conn.execute("""
            UPDATE trades
            SET reconciliation_status = 'RECONCILIATION_PENDING',
                exit_price_source = ?,
                notes = CASE
                    WHEN notes IS NULL OR notes = '' THEN ?
                    ELSE notes || '|' || ?
                END
            WHERE symbol = ? AND status = 'OPEN'
        """, (exit_price_source, note, note, symbol))

    _update_positions_json()
    logger.error(
        "Position reconciliation pending: %s | %s | source=%s | %s",
        symbol,
        reason,
        exit_price_source,
        detail,
    )
    return (cursor.rowcount or 0) > 0


def calculate_transaction_costs(
    entry_price: float,
    exit_price: float,
    quantity: int,
    direction: str = "LONG",
) -> float:
    """
    Accurate Indian Equity Intraday Transaction Costs (Kotak API / Zero Brokerage).
    Breakdown:
      - STT:        0.025% on sell side only (exit for LONG, entry for SHORT)
      - NSE Txn:    0.00297% on total turnover
      - SEBI:       0.0001% on total turnover
      - GST:        18% on (NSE Txn + SEBI)
      - Stamp Duty: 0.003% on buy side only (entry for LONG, exit for SHORT)
    """
    is_short = str(direction or "LONG").strip().upper() == "SHORT"
    buy_val  = (exit_price if is_short else entry_price) * quantity
    sell_val = (entry_price if is_short else exit_price) * quantity
    turnover = buy_val + sell_val

    stt      = sell_val  * 0.00025    # STT: sell side only
    nse_txn  = turnover  * 0.0000297  # NSE transaction charge
    sebi     = turnover  * 0.000001   # SEBI charges
    gst      = (nse_txn + sebi) * 0.18  # GST on regulatory charges
    stamp    = buy_val   * 0.00003    # Stamp duty: buy side only

    return stt + nse_txn + sebi + gst + stamp


def close_position(
    symbol: str,
    exit_price: float,
    reason: str = "SIGNAL",
    exit_price_source: str = "unknown",
    reconciliation_status: str | None = None
) -> bool:
    now = datetime.now().isoformat()
    symbol = str(symbol or "").strip().upper()
    exit_price = safe_float(exit_price, 0.0)
    if not symbol:
        return False

    with _lock:
        with _get_conn() as conn:
            row = conn.execute("""
                SELECT * FROM trades
                WHERE symbol = ? AND status = 'OPEN'
                ORDER BY id DESC LIMIT 1
            """, (symbol,)).fetchone()

            if not row:
                logger.warning("No open position for %s", symbol)
                return False

            row_dict = dict(row)
            entry_price = safe_float(row_dict.get("entry_price"), 0.0)
            quantity = safe_int(row_dict.get("quantity"), 0)
            direction = str(row_dict.get("action") or "LONG").strip().upper()
            
            gross_pnl = (exit_price - entry_price) * quantity if direction == "LONG" else (entry_price - exit_price) * quantity
            txn_costs = calculate_transaction_costs(entry_price, exit_price, quantity, direction=direction)
            pnl = gross_pnl - txn_costs
            
            logger.info(f"FX12 Txn Costs applied for {symbol}: Gross=₹{gross_pnl:.2f}, Costs=₹{txn_costs:.2f}, Net=₹{pnl:.2f}")

            status = "CLOSED"
            conn.execute("""
                UPDATE trades
                SET exit_price = ?, pnl = ?, status = ?,
                    exit_time = ?, notes = ?,
                    exit_price_source = ?,
                    reconciliation_status = ?
                WHERE id = ?
            """, (
                exit_price,
                pnl,
                status,
                now,
                reason,
                exit_price_source,
                reconciliation_status,
                row_dict["id"],
            ))

    _update_positions_json()
    _update_daily_stats()
    logger.info(
        "Position closed: %s | %s | P&L: %.2f | %s | price_source=%s",
        symbol,
        exit_price,
        pnl,
        reason,
        exit_price_source,
    )
    return True


def partial_close_position(
    symbol: str,
    exit_price: float,
    exit_qty: int,
    reason: str = "PARTIAL_EXIT",
    exit_price_source: str = "unknown",
    reconciliation_status: str | None = None
) -> bool:
    now = datetime.now().isoformat()
    symbol = str(symbol or "").strip().upper()
    exit_price = safe_float(exit_price, 0.0)
    exit_qty = safe_int(exit_qty, 0)
    if not symbol or exit_qty <= 0:
        return False

    with _lock:
        with _get_conn() as conn:
            row = conn.execute("""
                SELECT * FROM trades
                WHERE symbol = ? AND status = 'OPEN'
                ORDER BY id DESC LIMIT 1
            """, (symbol,)).fetchone()

            if not row:
                logger.warning("No open position for %s", symbol)
                return False

            row_dict = dict(row)
            entry_price = safe_float(row_dict.get("entry_price"), 0.0)
            current_qty = safe_int(row_dict.get("quantity"), 0)
            
            if exit_qty >= current_qty:
                logger.warning("partial_close_position called with exit_qty >= current_qty. Deferring to full close.")
                # Close outside inner connection context by committing/closing first
                defer_full = True
            else:
                defer_full = False

            if not defer_full:
                remaining_qty = current_qty - exit_qty
                direction = str(row_dict.get("action") or "LONG").strip().upper()
                
                gross_pnl = (exit_price - entry_price) * exit_qty if direction == "LONG" else (entry_price - exit_price) * exit_qty
                txn_costs = calculate_transaction_costs(entry_price, exit_price, exit_qty, direction=direction)
                pnl = gross_pnl - txn_costs
                
                logger.info(f"FX12 Txn Costs applied for {symbol} (Partial): Gross=₹{gross_pnl:.2f}, Costs=₹{txn_costs:.2f}, Net=₹{pnl:.2f}")

                # Reduce existing open row
                conn.execute("""
                    UPDATE trades
                    SET quantity = ?
                    WHERE id = ?
                """, (remaining_qty, row_dict["id"]))
                
                # Insert closed row for the partial exit (dict conversion avoids sqlite3.Row.get AttributeError)
                conn.execute("""
                    INSERT INTO trades (
                        date, entry_time, symbol, status,
                        action, entry_price, quantity,
                        stop_loss, exit_price, pnl,
                        strategy,
                        exit_time, confidence, notes,
                        trading_symbol, trading_mode, exit_price_source,
                        reconciliation_status, entry_ws_candles
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    row_dict["date"], row_dict.get("entry_time"), row_dict["symbol"], "CLOSED",
                    direction, row_dict["entry_price"], exit_qty,
                    row_dict["stop_loss"], exit_price, pnl,
                    row_dict.get("strategy"),
                    now, row_dict.get("confidence"), (str(row_dict.get("notes") or "") + f" | {reason}").strip(" | "),
                    row_dict.get("trading_symbol") or row_dict["symbol"],
                    row_dict.get("trading_mode"),
                    exit_price_source,
                    reconciliation_status,
                    safe_int(row_dict.get("entry_ws_candles"), 0),
                ))

        if defer_full:
            return close_position(symbol, exit_price, reason, exit_price_source, reconciliation_status)

    _update_positions_json()
    _update_daily_stats()
    logger.info(
        "Position partially closed: %s | %s | Qty: %d/%d | P&L: %.2f | %s | price_source=%s",
        symbol, exit_price, exit_qty, current_qty, pnl, reason, exit_price_source
    )
    return True


def update_trailing_sl(symbol: str, new_trailing_sl: float):
    with _get_conn() as conn:
        conn.execute("""
            UPDATE trades
            SET trailing_sl = ?
            WHERE symbol = ? AND status = 'OPEN'
        """, (safe_float(new_trailing_sl, 0.0), str(symbol or "").strip().upper()))

    _update_positions_json()


def update_sl_order_id(symbol: str, sl_order_id: str):
    with _get_conn() as conn:
        conn.execute("""
            UPDATE trades
            SET kotak_sl_order_id = ?
            WHERE symbol = ? AND status = 'OPEN'
        """, (sl_order_id or "", str(symbol or "").strip().upper()))

    _update_positions_json()


def update_position_notes(symbol: str, notes: str):
    """Update the notes field for the open position of a given symbol.
    Used by the SL recovery loop to clear the SL_BROKER_UNPROTECTED flag
    once a broker-side SL order has been successfully placed.
    """
    with _get_conn() as conn:
        conn.execute("""
            UPDATE trades
            SET notes = ?
            WHERE symbol = ? AND status = 'OPEN'
        """, (str(notes or ""), str(symbol or "").strip().upper()))

    _update_positions_json()


def update_tsl_activation_state(symbol: str, is_activated: bool, activation_price: float, tsl_mode: str):
    """Update TSL activation state and mode for a position."""
    with _get_conn() as conn:
        conn.execute("""
            UPDATE trades
            SET tsl_activated = ?, tsl_activation_price = ?, tsl_mode = ?
            WHERE symbol = ? AND status = 'OPEN'
        """, (
            int(is_activated),
            safe_float(activation_price, 0.0),
            str(tsl_mode or "trailing").lower(),
            str(symbol or "").strip().upper()
        ))

    _update_positions_json()


def get_tsl_activation_state(symbol: str) -> dict:
    """Get TSL activation state for a position."""
    try:
        with _get_conn() as conn:
            row = conn.execute("""
                SELECT tsl_activated, tsl_activation_price, tsl_mode
                FROM trades
                WHERE symbol = ? AND status = 'OPEN'
            """, (str(symbol or "").strip().upper(),)).fetchone()
            
            if not row:
                return {
                    "tsl_activated": False,
                    "tsl_activation_price": 0.0,
                    "tsl_mode": "trailing"
                }
            
            return {
                "tsl_activated": bool(row[0]),
                "tsl_activation_price": safe_float(row[1], 0.0),
                "tsl_mode": str(row[2] or "trailing").lower()
            }
    except sqlite3.DatabaseError as exc:
        logger.error("TSL activation state read failed for %s: %s", symbol, exc)
        return {
            "tsl_activated": False,
            "tsl_activation_price": 0.0,
            "tsl_mode": "trailing"
        }


def get_open_positions() -> list[dict]:
    try:
        with _get_conn() as conn:
            rows = conn.execute("SELECT * FROM trades WHERE status = 'OPEN' AND quantity > 0").fetchall()
            return [_sanitize_position(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        logger.error("Open position read failed: %s", exc)
        return []


def _update_positions_json():
    positions = get_open_positions()
    atomic_write_json(POSITIONS_PATH, positions, label="positions snapshot", log=logger)


def _update_daily_stats():
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        mode = os.getenv("TRADING_MODE", "PAPER").strip().upper() or "PAPER"
        with _lock:
            # Ensure today's capital_start is initialized before computing closing stats
            with _get_conn() as conn:
                existing_pre = conn.execute(
                    "SELECT capital_start FROM daily_stats WHERE date = ?",
                    (today,),
                ).fetchone()
            if not existing_pre or existing_pre["capital_start"] is None:
                initialize_daily_capital()

            with _get_conn() as conn:
                # F030: Include reconciliation close statuses in daily PnL
                rows = conn.execute("""
                    SELECT pnl, status, notes FROM trades
                    WHERE date = ? AND status IN (
                        'CLOSED', 'STOPPED',
                        'BROKER_RECONCILED_CLOSED', 'SL_PLACEMENT_FAILED'
                    )
                """, (today,)).fetchall()

                total = len(rows)
                winners = sum(1 for row in rows if safe_float(row["pnl"], 0.0) > 0)
                losers = total - winners
                gross = sum(safe_float(row["pnl"], 0.0) for row in rows)

                existing = conn.execute(
                    "SELECT capital_start, capital_end FROM daily_stats WHERE date = ?",
                    (today,),
                ).fetchone()

                capital_start = safe_float(existing["capital_start"], None) if (existing and existing["capital_start"] is not None) else None
                realized_equity = (capital_start + gross) if capital_start is not None else None

                # Compute unrealized PnL directly inside transaction (respecting LONG/SHORT side)
                unrealized_pnl = 0.0
                margin_blocked = 0.0
                try:
                    from core.data_fetcher import get_latest_tick
                    from core.trading_settings import get as cfg
                    allow_margin = bool(cfg("risk", "allow_margin", False))
                    leverage = max(1.0, safe_float(cfg("risk", "margin_leverage", 1.0), 1.0)) if allow_margin else 1.0
                    open_rows = conn.execute(
                        "SELECT symbol, action, quantity, entry_price FROM trades WHERE status = 'OPEN' AND quantity > 0"
                    ).fetchall()
                    for op in open_rows:
                        op_sym = str(op["symbol"] or "").strip().upper()
                        op_qty = safe_int(op["quantity"], 0)
                        op_ep = safe_float(op["entry_price"], 0.0)
                        op_act = str(op["action"] or "LONG").strip().upper()
                        margin_blocked += (op_qty * op_ep) / leverage
                        tick = get_latest_tick(op_sym)
                        cur_px = safe_float(tick.get("ltp") if tick else None, op_ep)
                        if cur_px <= 0:
                            cur_px = op_ep
                        if op_act == "SHORT":
                            unrealized_pnl += (op_ep - cur_px) * op_qty
                        else:
                            unrealized_pnl += (cur_px - op_ep) * op_qty
                except Exception as e:
                    logger.warning("Failed to compute unrealized_pnl for daily_stats: %s", e)

                if mode == "PAPER":
                    # PAPER capital_end ALWAYS tracks true realized equity so Day N+1 compounds
                    # accurately with zero 1-trade lag and zero contamination from margin_blocked.
                    capital_end = realized_equity
                    broker_buying_power = max(0.0, (realized_equity - margin_blocked)) if realized_equity is not None else None
                else:
                    capital_end = None
                    try:
                        from core.order_executor import _get_available_capital
                        capital_end = _get_available_capital()
                    except Exception as cap_exc:
                        logger.warning(
                            "Capital fetch failed for daily stats, using fallback: %s",
                            cap_exc,
                        )
                        if existing and existing["capital_end"]:
                            capital_end = existing["capital_end"]
                        else:
                            capital_end = realized_equity if realized_equity is not None else capital_start
                    broker_buying_power = capital_end

                estimated_total_equity = (realized_equity + unrealized_pnl) if realized_equity is not None else None

                conn.execute("""
                    INSERT INTO daily_stats
                    (date, total_trades, winning_trades, losing_trades, gross_pnl, capital_start, capital_end, broker_buying_power, realized_equity, unrealized_pnl, estimated_total_equity)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(date) DO UPDATE SET
                        total_trades   = excluded.total_trades,
                        winning_trades = excluded.winning_trades,
                        losing_trades  = excluded.losing_trades,
                        gross_pnl      = excluded.gross_pnl,
                        capital_start  = COALESCE(daily_stats.capital_start, excluded.capital_start),
                        capital_end    = excluded.capital_end,
                        broker_buying_power = excluded.broker_buying_power,
                        realized_equity = excluded.realized_equity,
                        unrealized_pnl = excluded.unrealized_pnl,
                        estimated_total_equity = excluded.estimated_total_equity
                """, (today, total, winners, losers, gross, capital_start, capital_end, broker_buying_power, realized_equity, unrealized_pnl, estimated_total_equity))
    except Exception as exc:
        logger.error("Daily stats update failed: %s", exc, exc_info=True)


def get_today_stats() -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    fallback = {
        "date": today,
        "total_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "gross_pnl": 0.0,
    }
    try:
        with _get_conn() as conn:
            row = conn.execute("SELECT * FROM daily_stats WHERE date = ?", (today,)).fetchone()
            return dict(row) if row else fallback
    except sqlite3.DatabaseError as exc:
        logger.error("Today stats read failed: %s", exc)
        return fallback


def get_today_gross_pnl() -> float:
    return safe_float(get_today_stats().get("gross_pnl"), 0.0)


def has_completed_trade_today(symbol: str) -> bool:
    """Check if the given symbol has a fully completed trade cycle today."""
    today = datetime.now().strftime("%Y-%m-%d")
    symbol = str(symbol or "").strip().upper()
    try:
        with _get_conn() as conn:
            row = conn.execute("""
                SELECT 1 FROM trades
                WHERE symbol = ? AND date = ? AND action IN ('LONG', 'SHORT', 'BUY')
                AND status IN ('CLOSED', 'STOPPED', 'BROKER_RECONCILED_CLOSED', 'SL_PLACEMENT_FAILED')
                LIMIT 1
            """, (symbol, today)).fetchone()
            return row is not None
    except sqlite3.DatabaseError as exc:
        logger.error("Completed trade check failed for %s: %s", symbol, exc)
        return True


def get_recent_trades(days: int = 7) -> list[dict]:
    safe_days = max(1, safe_int(days, 7))
    cutoff = (datetime.now() - timedelta(days=safe_days - 1)).strftime("%Y-%m-%d")
    try:
        with _get_conn() as conn:
            rows = conn.execute("""
                SELECT * FROM trades
                WHERE date >= ?
                  AND status IN ('CLOSED', 'STOPPED', 'BROKER_RECONCILED_CLOSED', 'SL_PLACEMENT_FAILED')
                ORDER BY id DESC LIMIT ?
            """, (cutoff, safe_days * 20)).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        logger.error("Recent trades read failed: %s", exc)
        return []


def log_agent_decision(
    agent: str,
    symbol: str,
    round_number: int,
    verdict: str,
    confidence: int,
    reasons: list,
    concern: str,
):
    with _get_conn() as conn:
        conn.execute("""
            INSERT INTO agent_decision_log
            (timestamp, round_number, agent, symbol, verdict, confidence, reasons, concern)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            datetime.now().isoformat(),
            safe_int(round_number, 0),
            agent,
            str(symbol or "").strip().upper(),
            verdict,
            safe_int(confidence, 0),
            json.dumps(reasons if isinstance(reasons, list) else [str(reasons)]),
            concern or "",
        ))


def load_agent_decisions_today(limit: int = 10) -> list[dict]:
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        with _get_conn() as conn:
            rows = conn.execute("""
                SELECT agent, symbol, verdict, confidence,
                       reasons, concern, timestamp, round_number
                FROM agent_decision_log
                WHERE timestamp LIKE ?
                ORDER BY id DESC LIMIT ?
            """, (f"{today}%", safe_int(limit, 10))).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.DatabaseError as exc:
        logger.error("Agent decision log read failed: %s", exc)
        return []


def validate_briefing(briefing: dict | None) -> tuple[bool, str]:
    """
    COMPREHENSIVE BRIEFING VALIDATION
    
    Validates briefing structure, content, and safety markers.
    Returns (is_valid: bool, reason: str).
    
    Rejects:
    - None or non-dict
    - Empty (no approved_stocks AND no watchlist)
    - TEST_* session types (test briefings)
    - Malformed stock lists
    - Marked as placeholder
    
    [BRIEFING] logs all validation decisions.
    """
    if briefing is None:
        logger.warning("[BRIEFING] Validation REJECTED: Briefing is None")
        return False, "Briefing is None"
    
    if not isinstance(briefing, dict):
        logger.warning(f"[BRIEFING] Validation REJECTED: Invalid type {type(briefing).__name__}")
        return False, f"Invalid briefing type: {type(briefing).__name__}"
    
    # Reject placeholder markers
    if briefing.get("do_not_use_for_trading") is True:
        session_type = briefing.get("session_type", "UNKNOWN")
        logger.warning(f"[BRIEFING] Validation REJECTED: Placeholder briefing ({session_type})")
        return False, f"Briefing marked as placeholder ({session_type})"
    
    # Reject test briefings
    session_type = briefing.get("session_type", "")
    if isinstance(session_type, str) and session_type.startswith("TEST"):
        logger.warning(f"[BRIEFING] Validation REJECTED: Test briefing ({session_type})")
        return False, f"Test briefing found ({session_type}) - must regenerate"
    
    # Validate structure
    approved = briefing.get("approved_stocks", [])
    watchlist = briefing.get("watchlist", [])
    
    if not isinstance(approved, list):
        logger.warning(f"[BRIEFING] Validation REJECTED: approved_stocks is not a list")
        return False, "approved_stocks must be a list"
    
    if not isinstance(watchlist, list):
        logger.warning(f"[BRIEFING] Validation REJECTED: watchlist is not a list")
        return False, "watchlist must be a list"
    
    # Reject empty briefings
    total_stocks = len(approved) + len(watchlist)
    if total_stocks == 0:
        logger.warning(f"[BRIEFING] Validation REJECTED: Empty briefing (0 approved + 0 watchlist)")
        return False, "Briefing is empty (no stocks)"
    
    # Validate stock structure (sample check on first few)
    for i, stock in enumerate(approved[:2]):
        if not isinstance(stock, dict):
            logger.warning(f"[BRIEFING] Validation REJECTED: approved_stocks[{i}] is not a dict")
            return False, f"Stock {i} in approved_stocks must be dict"
    
    for i, stock in enumerate(watchlist[:2]):
        if not isinstance(stock, dict):
            logger.warning(f"[BRIEFING] Validation REJECTED: watchlist[{i}] is not a dict")
            return False, f"Stock {i} in watchlist must be dict"
    
    # F018: Check briefing staleness — only alert on trading days if >24 hours old
    generated_at = briefing.get('generated_at') or briefing.get('timestamp')
    if generated_at:
        try:
            from datetime import date
            from core.market_calendar import is_trading_day
            
            gen_time = datetime.fromisoformat(str(generated_at))
            age_hours = (datetime.now() - gen_time).total_seconds() / 3600
            
            # Only alert on trading days (not weekends or NSE holidays)
            if is_trading_day(date.today()) and age_hours > 24:
                global _last_stale_briefing_alert_ts
                import time as _t
                logger.warning(
                    '[BRIEFING] STALE: Generated %.1f hours ago (%s). '
                    'Screener may have failed to run today.',
                    age_hours, generated_at,
                )
                if _t.time() - _last_stale_briefing_alert_ts >= 3600:
                    _last_stale_briefing_alert_ts = _t.time()
                    try:
                        from core.alerts import alert_critical
                        alert_critical(
                            f'Session briefing is {age_hours:.0f} hours old. '
                            f'Morning screener may have failed. Trading on stale data.'
                        )
                    except Exception:
                        pass
                briefing.setdefault('_stale_warning', True)
            elif not is_trading_day(date.today()) and age_hours > 24:
                # Silently flag on weekends/holidays — screener doesn't run anyway
                logger.debug('[BRIEFING] Briefing %.1f hours old (non-trading day, expected).', age_hours)
                briefing.setdefault('_stale_warning', True)
        except Exception as e:
            logger.debug('Could not parse briefing timestamp: %s', e)

    logger.info(f"[BRIEFING] Validation PASSED: {len(approved)} approved + {len(watchlist)} watchlist ({session_type})")
    return True, f"Valid briefing ({len(approved)} approved + {len(watchlist)} watchlist)"


def is_briefing_safe_for_trading(briefing: dict | None) -> tuple[bool, str]:
    """
    FINAL SAFETY GATE FOR TRADING
    
    Comprehensive check before allowing trading to start.
    Returns (safe: bool, reason: str).
    
    Uses validate_briefing() plus additional safety checks.
    """
    is_valid, reason = validate_briefing(briefing)
    if not is_valid:
        logger.error(f"[BRIEFING] Trading blocked: {reason}")
        return False, reason
    
    # Additional safety gate: must have stocks for trading
    if briefing is None:
        logger.error("[BRIEFING] Trading blocked: Safety gate - briefing is None after validation")
        return False, "Briefing is None"
    
    approved = len(briefing.get("approved_stocks", []))
    watchlist = len(briefing.get("watchlist", []))
    
    if approved == 0 and watchlist == 0:
        logger.error("[BRIEFING] Trading blocked: Safety gate - no stocks available")
        return False, "No stocks available for trading"
    
    logger.info(f"[BRIEFING] Safety gate PASSED: Ready for trading")
    return True, "Safe for trading"


def save_briefing(briefing: dict) -> bool:
    if not isinstance(briefing, dict):
        logger.error("[BRIEFING] Save FAILED: Invalid type %s (expected dict)", type(briefing).__name__)
        return False
    
    # Write to disk
    logger.info(f"[BRIEFING] Saving to {BRIEFING_PATH}...")
    ok = atomic_write_json(BRIEFING_PATH, briefing, label="session briefing", log=logger)
    
    if not ok:
        logger.error(f"[BRIEFING] Save FAILED: atomic_write_json() returned False")
        return False
    
    # POST-WRITE VERIFICATION: Verify file actually exists
    if not os.path.exists(BRIEFING_PATH):
        logger.error(f"[BRIEFING] Save FAILED: File does not exist after write")
        return False
    
    # POST-READ VERIFICATION: Verify we can read it back
    try:
        with open(BRIEFING_PATH, 'r') as f:
            saved_briefing = json.load(f)
        logger.info(f"[BRIEFING] Saved and verified: {BRIEFING_PATH}")
        logger.info(f"[BRIEFING]   - Approved: {len(saved_briefing.get('approved_stocks', []))}")
        logger.info(f"[BRIEFING]   - Watchlist: {len(saved_briefing.get('watchlist', []))}")
        
        # Invalidate strategy cache so new briefing is used immediately
        try:
            from core import strategy
            strategy._briefing_cache = None
            strategy._briefing_cache_time = 0.0
            logger.debug("[BRIEFING] Strategy cache invalidated for immediate update")
        except Exception:
            pass  # Strategy not loaded yet (e.g., during startup)
        
        return True
    except Exception as e:
        logger.error(f"[BRIEFING] Save FAILED: Could not read back saved file: {e}")
        return False


def ensure_briefing_exists() -> dict | None:
    """
    Return the existing briefing if present.

    Missing briefing files are not created here. Startup validation and the
    morning screener are responsible for generating a fresh tradeable briefing.
    """
    if not os.path.exists(BRIEFING_PATH):
        logger.warning("[BRIEFING] File missing; screener must generate a fresh briefing.")
        return None
    
    return load_briefing()


def load_briefing() -> dict | None:
    if not os.path.exists(BRIEFING_PATH):
        logger.warning(f"[BRIEFING] File not found - cannot load")
        return None
    
    logger.info(f"[BRIEFING] Loading from {BRIEFING_PATH}...")
    briefing = safe_read_json(
        BRIEFING_PATH,
        dict(FALLBACK_BRIEFING),
        expected_type=dict,
        label="session briefing",
        log=logger,
    )
    
    if not isinstance(briefing.get("approved_stocks"), list):
        briefing["approved_stocks"] = []
    if not isinstance(briefing.get("watchlist"), list):
        briefing["watchlist"] = []
    if not isinstance(briefing.get("avoid_list"), list):
        briefing["avoid_list"] = []
    briefing.setdefault("market_bias", "NEUTRAL")
    briefing.setdefault("session_type", "SAFE_FALLBACK")
    
    # Log what we loaded
    approved_count = len(briefing.get("approved_stocks", []))
    watchlist_count = len(briefing.get("watchlist", []))
    total_count = approved_count + watchlist_count
    session_type = briefing.get("session_type", "UNKNOWN")
    is_placeholder = briefing.get("do_not_use_for_trading", False)
    
    if is_placeholder:
        logger.warning(f"[BRIEFING] Loaded Placeholder ({session_type}) - NOT for trading")
    elif total_count == 0:
        logger.warning(f"[BRIEFING] Loaded empty/non-tradeable briefing ({session_type})")
    else:
        logger.info(f"[BRIEFING] Loaded Valid: {approved_count} approved + {watchlist_count} watchlist ({session_type})")
    
    return briefing


def recover_state() -> dict:
    open_positions = get_open_positions()
    briefing = load_briefing()

    if open_positions:
        logger.warning(
            "CRASH RECOVERY: %s open position(s): %s",
            len(open_positions),
            [p["symbol"] for p in open_positions],
        )
    else:
        logger.info("No open positions found. Clean startup.")

    return {
        "open_positions": open_positions,
        "open_position_count": len(open_positions),
        "last_briefing": briefing,
        "has_active_briefing": briefing is not None,
    }


if __name__ == "__main__":
    initialize_db()
    state = recover_state()
    print(f"Open positions: {state['open_position_count']}")
    print(f"Today's stats: {get_today_stats()}")
