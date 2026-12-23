# ============================================================
#   ALCOSOFT — NSE trading calendar (weekends + holidays)
# ============================================================

import json
import logging
import os
from datetime import date, datetime, time as dt_time, timedelta

logger = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOLIDAYS_OVERRIDE_PATH = os.path.join(_ROOT, "config", "nse_holidays.json")
_override_cache: tuple[float | None, frozenset[str]] = (None, frozenset())

# NSE equity segment holidays (update yearly from official NSE circular)
NSE_HOLIDAYS: frozenset[str] = frozenset({
    # 2025 (official)
    "2025-02-26", "2025-03-14", "2025-03-31", "2025-04-10",
    "2025-04-14", "2025-04-18", "2025-05-01", "2025-08-15",
    "2025-08-27", "2025-10-02", "2025-10-21", "2025-10-22",
    "2025-11-05", "2025-12-25",
    # 2026 (official)
    "2026-01-26", "2026-02-26", "2026-03-03", "2026-03-31",
    "2026-04-02", "2026-04-03", "2026-04-14", "2026-05-01",
    "2026-05-28", "2026-06-26", "2026-08-15", "2026-10-02",
    "2026-10-20", "2026-10-21", "2026-11-10", "2026-12-25",
    # 2027 (provisional weekday closures pending NSE Dec 2026 official circular;
    # lunar holidays Id-ul-Fitr/Bakri Id/Muharram may shift by +-1 day)
    "2027-01-26", "2027-03-10", "2027-03-22", "2027-03-26",
    "2027-04-14", "2027-04-15", "2027-04-19", "2027-05-17",
    "2027-06-16", "2027-10-29",
})

MARKET_OPEN  = dt_time(9, 15)
MARKET_CLOSE = dt_time(15, 30)
PRE_MARKET_START = dt_time(8, 15)


def _load_extra_holidays() -> frozenset[str]:
    """Optional config/nse_holidays.json override (`{"holidays": ["YYYY-MM-DD", ...]}`)."""
    global _override_cache
    try:
        if not os.path.exists(HOLIDAYS_OVERRIDE_PATH):
            return frozenset()
        mtime = os.path.getmtime(HOLIDAYS_OVERRIDE_PATH)
        if _override_cache[0] == mtime:
            return _override_cache[1]
        with open(HOLIDAYS_OVERRIDE_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        dates = payload.get("holidays", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        parsed = frozenset(str(d).strip() for d in dates if str(d).strip())
        _override_cache = (mtime, parsed)
        return parsed
    except Exception as exc:
        logger.debug("Optional nse_holidays.json read skipped: %s", exc)
        return frozenset()


def is_trading_day(d: date | None = None) -> bool:
    """False on weekends and NSE holidays."""
    d = d or date.today()
    if d.weekday() >= 5:
        return False
    iso = d.isoformat()
    return iso not in NSE_HOLIDAYS and iso not in _load_extra_holidays()


def next_trading_day(d: date | None = None) -> date:
    """Return the next NSE trading day strictly after date `d` (default today)."""
    cur = (d or date.today()) + timedelta(days=1)
    while not is_trading_day(cur):
        cur += timedelta(days=1)
    return cur


def is_market_session_open(now: datetime | None = None) -> bool:
    """True during regular NSE cash session on a trading day."""
    now = now or datetime.now()
    if not is_trading_day(now.date()):
        return False
    t = now.time()
    return MARKET_OPEN <= t <= MARKET_CLOSE


def is_pre_market(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if not is_trading_day(now.date()):
        return False
    t = now.time()
    return PRE_MARKET_START <= t < MARKET_OPEN


def market_status_message(now: datetime | None = None) -> tuple[bool, str]:
    """For health checks — (ok_to_run, message)."""
    now = now or datetime.now()
    d = now.date()
    t = now.time()

    if not is_trading_day(d):
        if d.weekday() >= 5:
            return False, f"Weekend — market closed ({d.strftime('%A')})"
        return False, f"NSE holiday — market closed ({d.isoformat()})"

    if is_market_session_open(now):
        return True, "Market is OPEN"

    if is_pre_market(now):
        return True, "Pre-market (screener will run soon)"

    return False, f"Market closed (open 9:15-15:30, now {t.strftime('%H:%M')})"


def is_market_open() -> bool:
    """True only during regular NSE cash session on valid trading days (respects holidays)."""
    return is_market_session_open()


def get_market_hours() -> dict[str, dt_time]:
    """Get market opening and closing times."""
    return {
        "open": MARKET_OPEN,
        "close": MARKET_CLOSE,
    }
