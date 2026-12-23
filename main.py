# ============================================================
#   ALCOSOFT FINANCIAL SERVICES
#   main.py — System Entry Point
#   Run this file. Everything starts from here.
#   python main.py
# ============================================================

import asyncio
import logging
import logging.handlers
import signal
import sys
import os
from datetime import datetime, time as dt_time
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import colorlog

# ── Enforce IST process timezone (CRITICAL) ─────────────────────────────────
# The engine compares naive datetime.now() against hardcoded IST market times
# (09:15 / 15:30, scheduler crons, the capital-fetch window). On a non-IST host
# (e.g. a default UTC container) every timing decision would be off by 5.5h —
# no trading and NO software-SL monitoring during real market hours. Force IST
# before anything time-based runs.
import time as _time
os.environ["TZ"] = "Asia/Kolkata"
try:
    _time.tzset()
except AttributeError:
    pass  # Windows has no tzset(); TZ env is applied best-effort

load_dotenv()

# ─────────────────────────────────────────────────────────────
# FIX 1: UNICODE / EMOJI LOGGING ON WINDOWS
#
# ROOT CAUSE: Windows terminal (cmd/PowerShell) uses CP1252
# encoding by default. Python's FileHandler also uses the
# system default. Emojis (like ✅ 📦 🔍) are outside CP1252
# so every log.info("✅ ...") crashes with UnicodeEncodeError.
#
# THE FIX:
#   StreamHandler → force stdout to UTF-8 via reconfigure()
#   FileHandler   → explicitly pass encoding="utf-8"
#
# This is a one-time fix in setup_logging(). After this,
# emojis work in both terminal output AND alcosoft.log.
# ─────────────────────────────────────────────────────────────

def setup_logging():
    os.makedirs("data", exist_ok=True)
    log_level = os.getenv("LOG_LEVEL", "INFO")

    # ── Force Windows terminal to accept UTF-8 emojis ────────
    # reconfigure() is Python 3.7+. On non-Windows this is a no-op.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    # ── Colored terminal handler (UTF-8 forced) ───────────────
    stream_handler = colorlog.StreamHandler(stream=sys.stdout)
    stream_handler.setFormatter(colorlog.ColoredFormatter(
        "%(log_color)s%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        log_colors={
            "DEBUG":    "cyan",
            "INFO":     "green",
            "WARNING":  "yellow",
            "ERROR":    "red",
            "CRITICAL": "bold_red",
        }
    ))

    # ── Rotating file handler (20MB × 5 backups, UTF-8) ──────
    file_handler = logging.handlers.RotatingFileHandler(
        "data/alcosoft.log",
        maxBytes=20 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    ))

    # ── Log Deduplication Filter ──────────────────────────────
    from core.log_deduplicator import DuplicateFilter
    dedup_filter = DuplicateFilter(
        cooldown_seconds=3600,
        target_loggers=["reflection.observation_loop"]
    )
    stream_handler.addFilter(dedup_filter)
    file_handler.addFilter(dedup_filter)

    logging.basicConfig(
        level=getattr(logging, log_level),
        handlers=[stream_handler, file_handler],
        force=True   # Override any handlers set before this call
    )

setup_logging()
logger = logging.getLogger("AlcoSoft")

logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("requests").setLevel(logging.WARNING)
logging.getLogger("websocket").setLevel(logging.WARNING)


# ── Imports (after logging setup) ─────────────────────────────
from core.kotak_client import get_client, logout
from core.state_manager import initialize_db, recover_state, load_briefing, save_briefing, validate_briefing, is_briefing_safe_for_trading
from core.data_fetcher import start_live_feed, stop_live_feed
from core.strategy import run_strategy_loop
from screener.morning_screener import run_morning_screener
from reflection.reflection_loop import run_reflection_loop
from reflection.observation_loop import observation_loop_main


# ── Time Constants ────────────────────────────────────────────
SCREENER_TIME   = dt_time(8, 45)
MARKET_OPEN     = dt_time(9, 15)
MARKET_CLOSE    = dt_time(15, 30)
REFLECTION_TIME = dt_time(15, 35)


def _briefing_generated_date(briefing: dict | None):
    if not isinstance(briefing, dict):
        return None

    generated_at = briefing.get("generated_at")
    if not generated_at:
        return None

    text = str(generated_at).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def _today_morning_screener_status(briefing: dict | None) -> tuple[bool, str]:
    is_valid, validity_reason = validate_briefing(briefing)
    if not is_valid:
        return False, f"briefing invalid: {validity_reason}"

    session_type = briefing.get("session_type")
    if session_type != "MORNING_SCREENER":
        return False, f"session_type is {session_type!r}, expected 'MORNING_SCREENER'"

    generated_date = _briefing_generated_date(briefing)
    today = datetime.now().date()
    if generated_date is None:
        return False, "generated_at is missing or invalid"
    if generated_date != today:
        return False, f"briefing date is {generated_date.isoformat()}, expected {today.isoformat()}"

    approved = len(briefing.get("approved_stocks", []))
    watchlist = len(briefing.get("watchlist", []))
    return True, (
        f"today's MORNING_SCREENER briefing exists "
        f"({approved} approved + {watchlist} watchlist)"
    )

# ─────────────────────────────────────────────────────────────
# FIX 2: PROPER ASYNC SHUTDOWN
#
# ROOT CAUSE: The old _shutdown() called loop.stop() directly.
# But asyncio.run(main()) is still waiting on
# "await run_strategy_loop()". Stopping the loop underneath
# a pending coroutine raises:
#   RuntimeError: Event loop stopped before Future completed.
#
# THE FIX: Use an asyncio.Event() as a cooperative shutdown
# flag. Instead of stopping the loop forcefully, we set the
# event. run_strategy_loop() checks this event and exits
# cleanly. Then main() completes naturally.
#
# _shutdown_event is set in the signal handler (sync context).
# run_strategy_loop() awaits it via asyncio.Event.wait().
# ─────────────────────────────────────────────────────────────
_shutdown_event: asyncio.Event = None


# ════════════════════════════════════════════════════════════
#   STARTUP SEQUENCE
# ════════════════════════════════════════════════════════════

async def _ensure_live_feed_active() -> bool:
    """Ensure Kotak client + WebSocket feed are active during 09:05–15:30 IST on trading days."""
    from core.health_monitor import is_broker_window_open
    if not is_broker_window_open():
        logger.info("🌙 Off-hours / holiday — skipping live feed activation until next trading session.")
        return False

    from core.data_fetcher import (
        purge_invalid_token_cache,
        fix_briefing_trading_symbols,
        get_feed_stats,
    )
    from core.state_manager import get_open_positions
    from screener.morning_screener import MIDCAP_50

    briefing = load_briefing()
    approved  = [s["ticker"] for s in (briefing or {}).get("approved_stocks", [])]
    watchlist = [s["ticker"] for s in (briefing or {}).get("watchlist", [])]
    open_syms = [p["symbol"] for p in (get_open_positions() or []) if p.get("symbol")]
    # Subscribe screener picks + open positions + all MIDCAP_50 (needed for accurate RegimeFilter breadth)
    all_stocks = list(dict.fromkeys(approved + watchlist + open_syms + list(MIDCAP_50)))

    await asyncio.to_thread(get_client)
    purge_invalid_token_cache()
    await asyncio.to_thread(start_live_feed, all_stocks)
    if briefing:
        await asyncio.to_thread(fix_briefing_trading_symbols, briefing)
        save_briefing(briefing)
    stats = get_feed_stats()
    logger.info(f"📡 Live feed active for {len(stats.get('subscribed', all_stocks))} symbols.")
    return True


async def startup():
    trading_mode = os.getenv("TRADING_MODE", "PAPER").upper()
    logger.info("=" * 55)
    logger.info("  ALCOSOFT FINANCIAL SERVICES — SYSTEM STARTING")
    logger.info(f"  Mode: {trading_mode} | Strategy: {os.getenv('STRATEGY_TYPE', 'INTRADAY')}")
    logger.info("=" * 55)

    # Emit heartbeat immediately so dashboard & watchdog see engine alive during init
    try:
        from core.safe_io import atomic_write_json
        atomic_write_json(
            "data/engine_heartbeat.json",
            {"ts": _time.time(), "at": datetime.now().isoformat()},
            label="engine heartbeat",
        )
    except Exception:
        pass

    # STEP 0 — Database must exist before health checks touch state tables.
    logger.info("[0/6] Initializing database & housekeeping...")
    initialize_db()

    from core.state_manager import (
        initialize_daily_capital,
        expire_stale_paper_open_positions,
        prune_old_historical_candles,
    )
    expire_stale_paper_open_positions()
    prune_old_historical_candles(keep_days=45, run_vacuum=False)
    logger.info("[0.5/6] Initializing daily capital tracking...")
    initialize_daily_capital(require_trading_day=True)

    # STEP 1 — Preflight Checks
    logger.info("[1/6] Running preflight health checks...")
    from core.health_monitor import run_preflight_checks, is_broker_window_open
    health = await asyncio.to_thread(run_preflight_checks)

    if trading_mode == "LIVE" and not health.passed():
        failed_checks = [k for k, v in health.checks.items() if not v]
        if failed_checks == ["Market Hours"]:
            logger.warning("⚠️ Market is closed. Preflight check bypassed. Engine will wait for market to open.")
        else:
            logger.critical("❌ LIVE MODE DISABLED: Preflight checks failed")
            logger.critical("Fix issues above and restart the system.")
            sys.exit(1)
    elif not health.passed():
        logger.warning("⚠️ Some preflight checks failed but continuing safely in PAPER mode.")

    # Step 2 — Crash Recovery
    logger.info("[2/6] Checking for previous state...")
    state = recover_state()
    if state["open_position_count"] > 0:
        logger.warning(
            f"⚠️  CRASH RECOVERY: {state['open_position_count']} open position(s) "
            f"from last session. Monitoring resumed."
        )

    in_window = is_broker_window_open()

    # Step 3 — Kotak Login (STRICTLY gated to 09:05–15:30 trading days; retry non-fatally in PAPER)
    if in_window:
        logger.info("[3/6] Connecting to Kotak Neo for live market ticks...")
        try:
            await asyncio.to_thread(get_client)
            logger.info("✅ Kotak session established successfully.")
        except Exception as e:
            logger.critical(f"❌ Kotak login failed: {e}")
            if trading_mode == "LIVE":
                logger.critical("Cannot proceed in LIVE mode without broker connection. Exiting.")
                sys.exit(1)
            logger.warning("⚠️ PAPER mode: continuing boot without live broker; will auto-retry.")
    else:
        logger.info("[3/6] Off-hours/holiday — skipping Kotak login until 09:05 IST next trading day.")

    # Step 3b — Broker ↔ DB reconciliation (LIVE only)
    if trading_mode == "LIVE" and in_window:
        logger.info("[3b/6] Reconciling broker vs local positions...")
        try:
            from core.broker_reconciliation import reconcile_broker_vs_local
            await asyncio.to_thread(reconcile_broker_vs_local)
        except Exception as e:
            logger.error(f"Broker reconciliation error: {e}")

    # Step 3c — Validate capital allocation configuration
    logger.info("[3c/6] Validating capital allocation configuration...")
    try:
        from core.order_executor import validate_allocation_config
        warnings = validate_allocation_config()
        if warnings:
            for warning in warnings:
                logger.warning(f"  {warning}")
        else:
            logger.info("✅ Capital allocation configuration valid")
    except Exception as e:
        logger.error(f"Capital allocation validation error: {e}")

    # Step 4 — Morning Screener (only generate when needed on trading days after ~08:30 or if in window)
    from core.market_calendar import is_trading_day
    today_date = datetime.now().date()
    should_prepare_screener = is_trading_day(today_date) and (
        in_window or datetime.now().time() >= dt_time(8, 30)
    )

    if should_prepare_screener:
        logger.info("[4/6] Checking today's morning screener briefing...")
        briefing_status = load_briefing()
        has_today_screener, screener_skip_reason = _today_morning_screener_status(briefing_status)
        if not has_today_screener:
            logger.warning("[4/6] Running morning screener because %s.", screener_skip_reason)
            try:
                screener_success = await asyncio.to_thread(run_morning_screener)
                if screener_success:
                    logger.info("[BRIEFING] Generated Screener Briefing ✅")
                else:
                    logger.warning("[BRIEFING] Screener returned False")
            except Exception as e:
                logger.error(f"[BRIEFING] Screener exception: {e}")
        else:
            logger.info("[4/6] Skipping screener: %s.", screener_skip_reason)
    else:
        logger.info("[4/6] Outside active trading day prep window — screener will run at 08:45 AM.")

    # Step 5 — Validate briefing & start feed only during active trading window
    briefing = load_briefing()
    is_safe, safety_reason = is_briefing_safe_for_trading(briefing)
    if is_safe:
        has_today_screener, today_reason = _today_morning_screener_status(briefing)
        if not has_today_screener:
            is_safe = False
            safety_reason = f"Current-date morning screener briefing required: {today_reason}"

    if not is_safe and should_prepare_screener:
        logger.warning(f"[BRIEFING] Validation check: {safety_reason}. Retrying screener once...")
        try:
            if await asyncio.to_thread(run_morning_screener):
                briefing = load_briefing()
                is_safe, safety_reason = is_briefing_safe_for_trading(briefing)
                if is_safe:
                    has_today_screener, today_reason = _today_morning_screener_status(briefing)
                    if not has_today_screener:
                        is_safe = False
                        safety_reason = today_reason
        except Exception as e:
            logger.error(f"[BRIEFING] Regeneration exception: {e}")

    if not is_safe and trading_mode == "LIVE" and in_window:
        logger.critical(f"Cannot proceed in LIVE mode. Reason: {safety_reason}")
        sys.exit(1)

    if in_window:
        try:
            await _ensure_live_feed_active()
            await asyncio.sleep(3)
            from core.health_monitor import check_live_feed
            feed_ok, feed_msg = check_live_feed(strict=True)
            if feed_ok:
                logger.info(f"✅ Live feed: {feed_msg}")
            else:
                logger.warning(f"⚠️  Live feed: {feed_msg}")
        except Exception as e:
            logger.error(f"⚠️ Startup live feed activation failed (will retry): {e}")

    logger.info("✅ System startup complete. Engine idle/ready.")
    return True


# ════════════════════════════════════════════════════════════
#   OBSERVATION CYCLE WRAPPER
# ════════════════════════════════════════════════════════════

async def _lock_in_daily_capital():
    """
    Bug2 FIX: persist start-of-day capital_start while positions are still flat.
    Runs just before market open and is retried each observation cycle. Idempotent:
    initialize_daily_capital() returns early once capital_start is locked in, or if
    any position is already open.
    """
    try:
        from core.state_manager import initialize_daily_capital
        await asyncio.to_thread(initialize_daily_capital)
    except Exception as e:
        logger.error(f"Daily capital lock-in failed: {e}", exc_info=True)


async def _daily_preopen_reset():
    """09:05 AM daily reset: clean prior-day caches, compound capital forward, unlock session."""
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return

    logger.info("🌅 09:05 AM — Running daily pre-open reset & compounding rollover...")
    try:
        from core.data_fetcher import reset_daily_market_state
        from core.strategy import reset_daily_strategy_caches
        from core.state_manager import (
            expire_stale_paper_open_positions,
            prune_old_historical_candles,
            reset_daily_trading_session_state,
            initialize_daily_capital,
        )
        from core.circuit_breaker import reset_all_breakers

        await asyncio.to_thread(reset_daily_market_state)
        reset_daily_strategy_caches()
        await asyncio.to_thread(expire_stale_paper_open_positions)
        await asyncio.to_thread(prune_old_historical_candles, 45, False)
        reset_daily_trading_session_state()
        reset_all_breakers()
        await asyncio.to_thread(initialize_daily_capital, True)
        await _ensure_live_feed_active()
        logger.info("✅ Daily pre-open reset & feed subscription complete.")
    except Exception as e:
        logger.error(f"Daily pre-open reset failed: {e}", exc_info=True)


async def _warmup_broker_token():
    """Pre-market session warmup at 09:14 AM (trading days only)."""
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return

    mode = os.getenv("TRADING_MODE", "PAPER").upper()
    try:
        logger.info("🔑 Pre-market warmup started (09:14 AM | mode=%s)", mode)
        if mode == "LIVE":
            from core.kotak_client import force_reconnect
            from core.token_validator import ensure_trade_token_on_client
            await asyncio.to_thread(force_reconnect)
            await asyncio.to_thread(ensure_trade_token_on_client)
        else:
            from core.kotak_client import has_active_client
            if not has_active_client():
                await asyncio.to_thread(get_client)
            await _ensure_live_feed_active()
        logger.info("✅ Pre-market warmup complete.")
    except Exception as e:
        logger.error(f"Pre-market warmup failed: {e}", exc_info=True)


async def run_observation_cycle():
    """Scheduled observation loop (trading days + market hours + cognition enabled check)."""
    from core.market_calendar import is_market_session_open, is_trading_day
    from core.trading_settings import get as cfg

    if not is_trading_day(datetime.now().date()):
        return

    # Keep locking start-of-day capital during market open if needed
    if is_market_session_open():
        await _lock_in_daily_capital()

    if not bool(cfg("scheduling", "cognition_agents_enabled", False)):
        return
    if not is_market_session_open():
        return

    try:
        from reflection.observation_loop import run_observation_cycle as observation_run
        await observation_run()
    except Exception as e:
        logger.error(f"Observation cycle error: {e}", exc_info=True)


# ════════════════════════════════════════════════════════════
#   EMERGENCY SQUAREOFF (15:15 PM)
# ════════════════════════════════════════════════════════════

async def run_emergency_squareoff():
    """Scheduled job: Squareoff all positions at 15:15 PM on trading days."""
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return

    try:
        logger.info("\n" + "="*60)
        logger.info("⏰ 15:15 PM - EMERGENCY SQUAREOFF")
        logger.info("="*60)

        from core.order_executor import squareoff_all_intraday
        from core.state_manager import get_open_positions, get_today_gross_pnl

        positions_before = get_open_positions() or []
        pnl_before = get_today_gross_pnl()
        num_before = len(positions_before)

        logger.info("BEFORE SQUAREOFF: %d open | Daily P&L: ₹%.2f", num_before, pnl_before)
        await asyncio.to_thread(squareoff_all_intraday, "SCHEDULED_MARKET_CLOSE")

        await asyncio.sleep(1)
        positions_after = get_open_positions() or []
        pnl_after = get_today_gross_pnl()
        num_after = len(positions_after)
        logger.info("AFTER SQUAREOFF: %d open | Daily P&L: ₹%.2f", num_after, pnl_after)

        if num_after == 0:
            logger.info("✅ SQUAREOFF WORKED: All positions closed")
        else:
            logger.warning(f"⚠️  SQUAREOFF INCOMPLETE: {num_after} positions still open")
        logger.info("="*60)

    except Exception as e:
        logger.error(f"❌ Emergency squareoff FAILED: {e}", exc_info=True)


# ════════════════════════════════════════════════════════════
#   END-OF-DAY REPORT (15:30 PM)
# ════════════════════════════════════════════════════════════

def _read_today_trade_audit() -> dict:
    """Read today's trade/order facts from SQLite for end-of-day reporting."""
    import os
    import sqlite3
    from core.state_manager import DB_PATH

    today = datetime.now().strftime("%Y-%m-%d")
    fallback = {
        "trade_rows": 0,
        "buy_rows": 0,
        "closed_rows": 0,
        "open_rows": 0,
        "broker_order_rows": 0,
        "sl_order_rows": 0,
        "open_positions_missing_sl": 0,
    }
    if not os.path.exists(DB_PATH):
        return fallback

    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS trade_rows,
                    SUM(CASE WHEN action IN ('BUY', 'LONG', 'SHORT') THEN 1 ELSE 0 END) AS buy_rows,
                    SUM(CASE WHEN status IN ('CLOSED', 'STOPPED') THEN 1 ELSE 0 END) AS closed_rows,
                    SUM(CASE WHEN status = 'OPEN' AND quantity > 0 THEN 1 ELSE 0 END) AS open_rows,
                    SUM(CASE WHEN COALESCE(kotak_order_id, '') <> '' THEN 1 ELSE 0 END) AS broker_order_rows,
                    SUM(CASE WHEN COALESCE(kotak_sl_order_id, '') <> '' THEN 1 ELSE 0 END) AS sl_order_rows,
                    SUM(
                        CASE
                            WHEN status = 'OPEN'
                                 AND quantity > 0
                                 AND COALESCE(kotak_sl_order_id, '') = ''
                            THEN 1 ELSE 0
                        END
                    ) AS open_positions_missing_sl
                FROM trades
                WHERE date = ?
                """,
                (today,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        logger.error("EOD trade audit read failed: %s", exc)
        return fallback

    return {key: int(row[key] or 0) for key in fallback}


def _count_today_critical_logs(log_path) -> int:
    today = datetime.now().strftime("%Y-%m-%d")
    count = 0
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.startswith(today) and "[CRITICAL]" in line:
                    count += 1
        return count
    except OSError:
        return 0


async def run_end_of_day_report():
    """Scheduled job at 15:30 PM on trading days."""
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return

    try:
        from core.data_fetcher import finalize_open_candles
        await asyncio.to_thread(finalize_open_candles)
    except Exception as e:
        logger.warning(f"Finalize EOD candles failed: {e}")

    try:
        logger.info("\n" + "="*70)
        logger.info("📊 15:30 PM - MARKET CLOSE REPORT (ACTUAL EXECUTION PROOF)")
        logger.info("="*70)
        
        import json
        from pathlib import Path
        from datetime import datetime
        from core.state_manager import get_open_positions, get_today_gross_pnl
        from core.trading_settings import get as cfg
        
        # Collect data
        timestamp = datetime.now().isoformat()
        positions = get_open_positions() or []
        pnl = get_today_gross_pnl()
        
        # Fetch actual capital_start locked in for today
        import sqlite3
        from core.state_manager import DB_PATH
        try:
            conn = sqlite3.connect(DB_PATH, timeout=10)
            try:
                row = conn.execute("SELECT capital_start FROM daily_stats WHERE date = ?", (datetime.now().strftime("%Y-%m-%d"),)).fetchone()
            finally:
                conn.close()
            if row and row[0] is not None:
                capital = float(row[0])
            else:
                capital = float(cfg("risk", "paper_capital", 100000))
        except Exception:
            capital = float(cfg("risk", "paper_capital", 100000))
            
        positions_count = len(positions)
        
        # Check components from actual files and database state.
        briefing = load_briefing()
        briefing_exists = Path("data/session_briefing.json").exists()
        briefing_valid, briefing_reason = validate_briefing(briefing)
        generated_at = str((briefing or {}).get("generated_at") or "")
        screener_ran = (
            briefing_valid
            and (briefing or {}).get("session_type") == "MORNING_SCREENER"
            and generated_at.startswith(datetime.now().strftime("%Y-%m-%d"))
        )
        trade_audit = _read_today_trade_audit()
        orders_count = trade_audit["buy_rows"]
        sl_attached = (
            trade_audit["buy_rows"] > 0
            and trade_audit["open_positions_missing_sl"] == 0
        )
        squareoff_worked = positions_count == 0
        
        # Check for crashes in log
        critical_count = _count_today_critical_logs(Path("data/alcosoft.log"))
        no_crashes = critical_count == 0
        
        # System components
        logger.info("")
        logger.info("SYSTEM COMPONENTS (What matters):")
        logger.info(f"  {'✅' if screener_ran else '❌'} Screener Ran")
        logger.info(f"  {'✅' if briefing_exists else '❌'} Briefing Generated")
        logger.info(f"  {'✅' if orders_count > 0 else '❌'} Orders Placed ({orders_count})")
        logger.info(f"  {'✅' if sl_attached else '❌'} SL Attached")
        logger.info(f"  {'✅' if squareoff_worked else '❌'} Squareoff Worked (Positions: {positions_count})")
        logger.info(f"  {'✅' if no_crashes else '❌'} No Crashes (CRITICAL today: {critical_count})")
        
        # Determine success
        all_components_ok = (
            screener_ran and 
            briefing_exists and 
            squareoff_worked and 
            no_crashes
        )
        
        # P&L (informational only)
        logger.info("")
        logger.info("FINANCIAL METRICS (informational):")
        logger.info(f"  Capital: ₹{capital}")
        logger.info(f"  Final P&L: ₹{pnl} ({round(100*pnl/capital, 2)}%)")
        logger.info(f"  Positions Open: {positions_count}")
        
        # Build report
        report = {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "time": "15:30 IST",
            "timestamp": timestamp,
            "market_status": "CLOSED",
            "components": {
                "screener_ran": screener_ran,
                "briefing_generated": briefing_exists,
                "briefing_valid": briefing_valid,
                "briefing_reason": briefing_reason,
                "orders_placed": orders_count > 0,
                "sl_attached": sl_attached,
                "squareoff_worked": squareoff_worked,
                "no_crashes": no_crashes,
                "critical_log_count_today": critical_count
            },
            "metrics": {
                "positions_open": positions_count,
                "final_pnl": pnl,
                "pnl_percentage": round(100 * pnl / capital, 2) if capital else 0,
                "capital": capital,
                "trade_audit": trade_audit
            },
            "status": "SUCCESSFUL" if all_components_ok else "PARTIAL"
        }
        
        # Save report atomically
        from core.safe_io import atomic_write_json
        report_file = Path("data/market_close_report.json")
        atomic_write_json(str(report_file), report, label="market close report", log=logger)
        
        # Final verdict
        logger.info("")
        if all_components_ok:
            logger.info("✅✅✅ TODAY WAS SUCCESSFUL ✅✅✅")
            logger.info("System worked correctly. P&L = doesn't matter.")
        else:
            failed = []
            if not screener_ran: failed.append("Screener")
            if not briefing_exists or not briefing_valid: failed.append("Briefing")
            if orders_count > 0 and not sl_attached: failed.append("SL attachment")
            if not squareoff_worked: failed.append("Squareoff")
            if not no_crashes: failed.append("Crashes detected")
            logger.warning(f"⚠️  TODAY HAD ISSUES: {', '.join(failed)}")
        
        logger.info("")
        logger.info(f"📁 Report saved: {report_file}")
        logger.info("="*70)
        
    except Exception as e:
        logger.error(f"❌ End-of-day report failed: {e}", exc_info=True)


# ════════════════════════════════════════════════════════════
#   SCHEDULER SETUP
# ════════════════════════════════════════════════════════════

async def _run_reflection_if_trading_day():
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return
    await run_reflection_loop()


async def _eod_feed_shutdown():
    """Close Kotak WebSocket & logout after market close so zero overnight threads/sockets leak."""
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return
    logger.info("🌙 15:36 PM — Closing WebSocket feed & Kotak session until next trading day.")
    try:
        await asyncio.to_thread(stop_live_feed, None)
    except Exception as e:
        logger.warning(f"EOD stop_live_feed warning: {e}")
    try:
        await asyncio.to_thread(logout)
    except Exception as e:
        logger.warning(f"EOD logout warning: {e}")


def setup_scheduler() -> AsyncIOScheduler:
    from core.trading_settings import get as cfg

    scheduler = AsyncIOScheduler(job_defaults={"coalesce": True, "misfire_grace_time": 300, "max_instances": 1})
    cognition_interval = int(cfg("scheduling", "cognition_cycle_interval_minutes", 15))

    # Morning screener — 8:45 AM trading days
    scheduler.add_job(
        _run_screener_and_refresh_feed,
        trigger="cron",
        hour=8, minute=45,
        id="morning_screener",
        name="Morning Stock Screener",
    )

    # Pre-open daily reset + live feed activation — 9:05 AM trading days
    scheduler.add_job(
        _daily_preopen_reset,
        trigger="cron",
        hour=9, minute=5,
        id="daily_preopen_reset",
        name="Daily Pre-Open Reset",
    )

    # Observation loop
    scheduler.add_job(
        run_observation_cycle,
        trigger="interval",
        minutes=cognition_interval,
        id="observation",
        name="Market Observation Loop",
    )

    # Emergency squareoff — 3:15 PM trading days
    scheduler.add_job(
        run_emergency_squareoff,
        trigger="cron",
        hour=15, minute=15,
        id="emergency_squareoff",
        name="Emergency Squareoff",
    )

    # Reflection loop — 3:35 PM trading days
    scheduler.add_job(
        _run_reflection_if_trading_day,
        trigger="cron",
        hour=15, minute=35,
        id="reflection",
        name="Owl Alpha Reflection",
    )

    # EOD WebSocket & broker shutdown — 3:36 PM trading days
    scheduler.add_job(
        _eod_feed_shutdown,
        trigger="cron",
        hour=15, minute=36,
        id="eod_feed_shutdown",
        name="EOD WebSocket Shutdown",
    )

    # End-of-day report — 3:30 PM trading days
    scheduler.add_job(
        run_end_of_day_report,
        trigger="cron",
        hour=15, minute=30,
        id="eod_report",
        name="End-of-Day Report",
    )

    # Start-of-day capital lock-in — 9:14 AM trading days
    scheduler.add_job(
        _lock_in_daily_capital,
        trigger="cron",
        hour=9, minute=14,
        id="capital_lock_in",
        name="Daily Capital Lock-In",
    )

    # Pre-market broker warmup — 9:14 AM trading days
    scheduler.add_job(
        _warmup_broker_token,
        trigger="cron",
        hour=9, minute=14,
        id="broker_warmup",
        name="Pre-Market Broker Token Warmup",
    )

    scheduler.start()
    logger.info(
        f"Scheduler started (trading-day gated, misfire_grace=300s):\n"
        f"   08:45 AM - Morning screener\n"
        f"   09:05 AM - Daily pre-open reset + WS feed activation\n"
        f"   09:14 AM - Broker warmup + Capital lock-in\n"
        f"   Every {cognition_interval} min - Observation loop\n"
        f"   15:15 PM - Emergency squareoff\n"
        f"   15:30 PM - Market close report\n"
        f"   15:35 PM - Reflection cycle\n"
        f"   15:36 PM - EOD WS shutdown"
    )
    return scheduler



async def _run_screener_and_refresh_feed():
    from core.market_calendar import is_trading_day
    if not is_trading_day(datetime.now().date()):
        return

    ok = await asyncio.to_thread(run_morning_screener)
    if not ok:
        logger.warning("⚠️ Morning screener did not complete cleanly.")
    from core.health_monitor import is_broker_window_open
    if is_broker_window_open():
        try:
            await _ensure_live_feed_active()
        except Exception as e:
            logger.warning(f"Feed refresh after screener failed: {e}")


# ════════════════════════════════════════════════════════════
#   GRACEFUL SHUTDOWN (FIXED)
# ════════════════════════════════════════════════════════════

def setup_shutdown_handler(scheduler: AsyncIOScheduler):
    """
    Signal handler for Ctrl+C / SIGTERM.

    IMPORTANT: Signal handlers run in a sync context, so we
    cannot await anything here. We set the _shutdown_event
    flag which the async strategy loop is watching.
    The loop exits on its own, then main() cleans up.
    """
    def _shutdown(sig, frame):
        logger.info("Shutdown signal received. Stopping gracefully...")

        # Signal the strategy loop to stop
        if _shutdown_event:
            _shutdown_event.set()

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)


async def _cleanup(scheduler: AsyncIOScheduler):
    logger.info("Running cleanup...")

    scheduler.shutdown(wait=False)
    logger.info("Scheduler stopped.")

    try:
        await asyncio.to_thread(stop_live_feed, None)
        logger.info("Live feed stopped.")
    except Exception as e:
        logger.warning(f"Live feed stop error (safe to ignore): {e}")

    await asyncio.to_thread(logout)
    logger.info("Kotak session closed.")

    logger.info("AlcoSoft shutdown complete. Goodbye.")


# ════════════════════════════════════════════════════════════
#   MAIN
# ════════════════════════════════════════════════════════════

async def _health_monitor_loop(shutdown_event: asyncio.Event, interval_sec: int = 300):
    """Background health checks (60s in trading hours, 300s off-hours) + self-heal feed startup."""
    from core.health_monitor import continuous_monitoring, is_broker_window_open
    from core.data_fetcher import get_feed_stats

    while not shutdown_event.is_set():
        in_window = False
        try:
            in_window = is_broker_window_open()
            if in_window:
                # Self-heal if booted pre-market or after transient morning failure
                briefing = load_briefing()
                has_today, _ = _today_morning_screener_status(briefing)
                if not has_today:
                    await asyncio.to_thread(run_morning_screener)
                stats = get_feed_stats()
                if not stats.get("subscribed"):
                    await _ensure_live_feed_active()
            await asyncio.to_thread(continuous_monitoring)
        except Exception as e:
            logger.error(f"Health monitor error: {e}")

        wait_sec = 60 if in_window else interval_sec
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=wait_sec)
        except asyncio.TimeoutError:
            pass


async def main():
    global _shutdown_event
    _shutdown_event = asyncio.Event()

    success = await startup()
    if not success:
        return

    scheduler = setup_scheduler()
    setup_shutdown_handler(scheduler)

    logger.info("Starting strategy loop. Press Ctrl+C to shutdown safely.")

    monitor_task = asyncio.create_task(_health_monitor_loop(_shutdown_event))

    try:
        await run_strategy_loop(_shutdown_event)
    finally:
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass

    await _cleanup(scheduler)


if __name__ == "__main__":
    asyncio.run(main())
