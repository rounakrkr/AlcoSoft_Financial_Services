import os
import sys
import json
import time
import sqlite3
import logging
from datetime import datetime
from dotenv import load_dotenv

# Use asyncio from python-telegram-bot
from telegram import Update, BotCommand, BotCommandScopeChat
from telegram.error import NetworkError, TimedOut
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

# Load env
_ROOT = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_ROOT, ".env"))

DB_PATH = os.path.join(_ROOT, "data", "alcosoft.db")
LAST_ALERT_PATH = os.path.join(_ROOT, "data", "last_alert.json")
HEARTBEAT_PATH = os.path.join(_ROOT, "data", "engine_heartbeat.json")
RUNTIME_STATUS_PATH = os.path.join(_ROOT, "data", "runtime_status.json")
FEED_STATS_PATH = os.path.join(_ROOT, "data", "feed_stats.json")
LIVE_CAPITAL_PATH = os.path.join(_ROOT, "data", "live_capital.json")


def _read_json_safe(path: str) -> dict:
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _safe_capital_snapshot() -> dict:
    mode = os.getenv("TRADING_MODE", "PAPER").upper()
    rt = _read_json_safe(RUNTIME_STATUS_PATH)
    if rt and (time.time() - _safe_float(rt.get("ts"), 0)) < 120 and isinstance(rt.get("capital"), dict):
        return rt["capital"]
    cap_file = _read_json_safe(LIVE_CAPITAL_PATH)
    if cap_file and cap_file.get("account_equity") is not None:
        return cap_file
    if mode == "PAPER":
        from core.order_executor import get_capital_snapshot
        return get_capital_snapshot()
    return {
        "mode": mode,
        "starting_capital": 0.0,
        "account_equity": 0.0,
        "free_margin": 0.0,
        "margin_blocked": 0.0,
        "gross_exposure": 0.0,
        "margin_utilization": 0.0,
        "remaining_buying_power": 0.0,
        "closed_pnl": 0.0,
        "unrealized_pnl": 0.0,
    }

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

ALLOWED_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

def auth_required(func):
    """Decorator to ensure only the authorized chat ID can use the bot."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if str(update.effective_chat.id) != ALLOWED_CHAT_ID:
            logger.warning(f"Unauthorized access attempt from {update.effective_chat.id}")
            return
        return await func(update, context)
    return wrapper

def _query_db(query: str, params: tuple = ()) -> list:
    if not os.path.exists(DB_PATH):
        return []
    conn = None
    try:
        # uri=True and 'ro' mode prevent locking issues with the engine
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(query, params)
        return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"DB Read Error: {e}")
        return []
    finally:
        if conn is not None:
            conn.close()

@auth_required
async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alert_data = _read_json_safe(LAST_ALERT_PATH)
    last_alert_msg = str(alert_data.get("message") or "None")[:120]
    last_alert_time = str(alert_data.get("time") or "N/A")

    hb = _read_json_safe(HEARTBEAT_PATH)
    hb_ts = _safe_float(hb.get("ts"), 0.0)
    if hb_ts > 0:
        hb_age = max(0.0, time.time() - hb_ts)
        engine_str = f"🟢 Alive ({hb_age:.0f}s ago)" if hb_age <= 90 else f"🔴 STALE ({hb_age:.0f}s ago)"
    else:
        engine_str = "❓ No heartbeat file"

    rt = _read_json_safe(RUNTIME_STATUS_PATH)
    mode = str(rt.get("trading_mode") or os.getenv("TRADING_MODE", "PAPER")).upper()
    sess_state = (rt.get("session_state") or {}).get("state", "UNKNOWN")
    feed_stats = _read_json_safe(FEED_STATS_PATH)
    sub_count = len(feed_stats.get("subscribed", []))
    tick_total = int(feed_stats.get("tick_total", 0) or 0)
    last_tick_ts = _safe_float(feed_stats.get("last_tick_ts"), 0.0)
    tick_age_str = f"{time.time() - last_tick_ts:.0f}s ago" if last_tick_ts > 0 else "N/A"

    open_pos = len(_query_db("SELECT id FROM trades WHERE status = 'OPEN' AND quantity > 0"))

    text = (
        "📊 <b>ALCOSOFT HEALTH STATUS</b>\n\n"
        f"Mode: <code>{mode}</code>\n"
        f"Engine: {engine_str}\n"
        f"Session: {sess_state}\n"
        f"Feed: {sub_count} syms | {tick_total} ticks (last: {tick_age_str})\n"
        f"Open Pos: {open_pos}\n\n"
        "<b>Last Alert:</b>\n"
        f"{last_alert_msg}\n"
        f"Time: {last_alert_time}"
    )
    await update.message.reply_text(text, parse_mode="HTML")

@auth_required
async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = _query_db("SELECT symbol, action, quantity, entry_price, target_price, stop_loss FROM trades WHERE status = 'OPEN' AND quantity > 0")
    if not rows:
        await update.message.reply_text("📊 <b>OPEN POSITIONS</b>\n\nNo open positions.", parse_mode="HTML")
        return
        
    text = f"📊 <b>OPEN POSITIONS ({len(rows)})</b>\n\n"
    for r in rows:
        action = str(r.get('action') or 'LONG').upper()
        qty = int(r.get('quantity') or 0)
        entry = _safe_float(r.get('entry_price'))
        stop = _safe_float(r.get('stop_loss'))
        text += (
            f"<b>{r['symbol']}</b>\n"
            f"Side: {action}\n"
            f"Qty: {qty}\n"
            f"Entry: ₹{entry:.2f}\n"
            f"Stop: ₹{stop:.2f}\n\n"
        )
        
    await update.message.reply_text(text, parse_mode="HTML")

@auth_required
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now().strftime("%Y-%m-%d")
    rows = _query_db("SELECT * FROM daily_stats WHERE date = ?", (today,))
    if rows:
        stats = rows[0]
        text = (
            "📅 <b>TODAY'S SUMMARY</b>\n\n"
            f"Trades: {int(stats.get('total_trades') or 0)}\n"
            f"Wins: {int(stats.get('winning_trades') or 0)} | Losses: {int(stats.get('losing_trades') or 0)}\n"
            f"Gross PnL: ₹{_safe_float(stats.get('gross_pnl')):.2f}"
        )
    else:
        text = "📅 <b>TODAY'S SUMMARY</b>\n\nNo trades taken today."
    await update.message.reply_text(text, parse_mode="HTML")

@auth_required
async def cmd_pnl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_today(update, context)

@auth_required
async def cmd_margin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    snap = _safe_capital_snapshot()
    text = (
        "📊 <b>RISK & MARGIN</b>\n\n"
        f"Mode: <code>{snap.get('mode', 'PAPER')}</code>\n"
        f"Account Equity: ₹{_safe_float(snap.get('account_equity')):.2f}\n"
        f"Free Margin: ₹{_safe_float(snap.get('free_margin')):.2f}\n"
        f"Margin Blocked: ₹{_safe_float(snap.get('margin_blocked')):.2f}\n"
        f"Gross Exposure: ₹{_safe_float(snap.get('gross_exposure')):.2f}\n"
        f"Margin Utilized: {_safe_float(snap.get('margin_utilization')):.1f}%\n"
        f"Buying Power: ₹{_safe_float(snap.get('remaining_buying_power')):.2f}\n"
    )
    await update.message.reply_text(text, parse_mode="HTML")

@auth_required
async def cmd_recent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = _query_db("SELECT symbol, action, pnl, exit_price FROM trades WHERE status IN ('CLOSED', 'STOPPED') ORDER BY id DESC LIMIT 3")
    if not rows:
        await update.message.reply_text("No recent trades.", parse_mode="HTML")
        return
    text = "🔄 <b>RECENT TRADES</b>\n\n"
    for i, r in enumerate(rows, 1):
        pnl = _safe_float(r.get('pnl'))
        exit_p = _safe_float(r.get('exit_price'))
        icon = "🟢" if pnl > 0 else "🔴" if pnl < 0 else "⚪"
        text += f"{i}. <b>{r['symbol']}</b> ({r.get('action') or 'LONG'})\n{icon} PnL: ₹{pnl:.2f} | Exit: ₹{exit_p:.2f}\n\n"
    await update.message.reply_text(text, parse_mode="HTML")

@auth_required
async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from datetime import datetime, timedelta
    today = datetime.now().date()
    start_of_week = today - timedelta(days=today.weekday())
    # FIX: Use correct column names (realized_equity/agent_decision_calls don't exist)
    rows = _query_db("SELECT date, gross_pnl, total_trades FROM daily_stats WHERE date >= ? ORDER BY date ASC", (start_of_week.isoformat(),))
    
    if not rows:
        await update.message.reply_text("📅 <b>WEEKLY SUMMARY</b>\nNo data for the current week yet.", parse_mode="HTML")
        return
        
    text = "📅 <b>WEEKLY SUMMARY</b>\n\n"
    total_pnl = 0.0
    total_trades = 0
    winning_days = 0
    best_trade = 0.0
    worst_trade = 0.0
    
    # We need to query trades for the week to get best/worst trade and win rate.
    trades_rows = _query_db("SELECT pnl FROM trades WHERE status IN ('CLOSED', 'STOPPED') AND exit_time >= ?", (start_of_week.isoformat(),))
    wins = 0
    losses = 0
    for tr in trades_rows:
        tpnl = _safe_float(tr.get('pnl'))
        if tpnl > 0: wins += 1
        else: losses += 1
        if tpnl > best_trade: best_trade = tpnl
        if tpnl < worst_trade: worst_trade = tpnl
        
    win_rate = (wins / (wins + losses) * 100) if (wins + losses) > 0 else 0.0

    for r in rows:
        pnl = _safe_float(r.get('gross_pnl'))
        trades = int(r.get('total_trades') or 0)
        total_pnl += pnl
        total_trades += trades
        icon = "🟢" if pnl > 0 else "🔴" if pnl < 0 else "⚪"
        text += f"{r['date']}: {icon} ₹{pnl:.2f} ({trades} trades)\n"
    
    text += f"\n<b>Total PnL:</b> ₹{total_pnl:.2f}\n"
    text += f"<b>Total Trades:</b> {total_trades}\n"
    text += f"<b>Win Rate:</b> {win_rate:.1f}%\n"
    text += f"<b>Best Trade:</b> ₹{best_trade:.2f}\n"
    text += f"<b>Worst Trade:</b> ₹{worst_trade:.2f}\n"
    
    await update.message.reply_text(text, parse_mode="HTML")

    
@auth_required
async def cmd_equity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    snap = _safe_capital_snapshot()
    text = (
        "💰 <b>EQUITY SNAPSHOT</b>\n\n"
        f"Starting Capital: ₹{_safe_float(snap.get('starting_capital')):.2f}\n"
        f"Closed PnL: ₹{_safe_float(snap.get('closed_pnl')):.2f}\n"
        f"Unrealized PnL: ₹{_safe_float(snap.get('unrealized_pnl')):.2f}\n"
        f"Total Equity: ₹{_safe_float(snap.get('account_equity')):.2f}\n"
    )
    await update.message.reply_text(text, parse_mode="HTML")
@auth_required
async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⚙️ <b>ALCOSOFT VERSION</b>\nBuild: TEL Release 1.0\nStatus: Production", parse_mode="HTML")

@auth_required
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 <b>AVAILABLE COMMANDS</b>\n\n"
        "/health - Instant system pulse check\n"
        "/positions - List currently open trades\n"
        "/pnl - Current day's PnL\n"
        "/today - Complete snapshot of today's session\n"
        "/margin - Capital utilization and exposure\n"
        "/recent - Last 3 closed trades\n"
        "/week - Summary of the current week\n"
        "/equity - Account Equity details\n"
        "/version - Current deployment version\n"
        "/help - List available commands"
    )
    await update.message.reply_text(text, parse_mode="HTML")

async def on_startup(application):
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if bot_token and chat_id:
        commands = [
            BotCommand("health", "System health status"),
            BotCommand("positions", "Open positions"),
            BotCommand("today", "Today's trading summary"),
            BotCommand("pnl", "Current PnL snapshot"),
            BotCommand("margin", "Capital and margin status"),
            BotCommand("recent", "Recent closed trades"),
            BotCommand("week", "Weekly performance summary"),
            BotCommand("equity", "Account equity snapshot"),
            BotCommand("version", "Bot version information"),
            BotCommand("help", "Show available commands")
        ]
        try:
            await application.bot.set_my_commands(
                commands=commands,
                scope=BotCommandScopeChat(chat_id=chat_id)
            )
            logger.info("Successfully registered native Telegram commands.")
        except Exception as e:
            logger.error(f"Failed to register commands: {e}")

        text = (
            "🟢 <b>ALCOSOFT TELEGRAM ONLINE</b>\n\n"
            "Bot Connected\n"
            "Chat Verified\n"
            "Notifier Running\n"
            "Command Listener Running\n\n"
            f"Timestamp: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        try:
            await application.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Startup message failed: {e}")

async def _on_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log transient Telegram polling errors concisely without full stacktrace spam."""
    err = getattr(context, "error", None)
    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning("Transient Telegram network error: %s", err)
    else:
        logger.error("Unhandled Telegram bot error: %s", err, exc_info=err)


def main():
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        logger.warning("TELEGRAM_BOT_TOKEN not found in .env. Bot daemon cannot start.")
        return
        
    application = ApplicationBuilder().token(bot_token).post_init(on_startup).build()

    application.add_handler(CommandHandler("health", cmd_health))
    application.add_handler(CommandHandler("positions", cmd_positions))
    application.add_handler(CommandHandler("today", cmd_today))
    application.add_handler(CommandHandler("pnl", cmd_pnl))
    application.add_handler(CommandHandler("margin", cmd_margin))
    application.add_handler(CommandHandler("recent", cmd_recent))
    application.add_handler(CommandHandler("week", cmd_week))
    application.add_handler(CommandHandler("equity", cmd_equity))
    application.add_handler(CommandHandler("version", cmd_version))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_error_handler(_on_telegram_error)

    logger.info("Starting Telegram Polling Daemon...")
    application.run_polling()

if __name__ == '__main__':
    main()
