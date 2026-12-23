# -*- coding: utf-8 -*-
"""
End-to-end validation suite for PAPER mode unattended hardening & redesign.
Uses isolated temporary SQLite databases & temp artifacts so real data/alcosoft.db is untouched.
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


class PaperModeHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.db_path = str(self.tmp_path / "test_alcosoft.db")
        self.positions_path = str(self.tmp_path / "open_positions.json")
        self.session_path = str(self.tmp_path / "trading_session_state.json")
        self.briefing_path = str(self.tmp_path / "session_briefing.json")
        self.last_alert_path = str(self.tmp_path / "last_alert.json")

        self.env_patch = mock.patch.dict(os.environ, {"TRADING_MODE": "PAPER"})
        self.env_patch.start()

        import core.state_manager as sm
        import core.order_executor as oe

        self.sm = sm
        self.oe = oe

        self.sm_patches = [
            mock.patch.object(sm, "DB_PATH", self.db_path),
            mock.patch.object(sm, "POSITIONS_PATH", self.positions_path),
            mock.patch.object(sm, "TRADING_SESSION_STATE_PATH", self.session_path),
            mock.patch.object(sm, "BRIEFING_PATH", self.briefing_path),
            mock.patch.object(sm, "_wal_enabled", False),
            mock.patch.object(oe, "TRADING_MODE", "PAPER"),
        ]
        for p in self.sm_patches:
            p.start()

        sm.initialize_db()
        sm.reset_daily_trading_session_state("UNIT_TEST_INIT")

    def tearDown(self):
        for p in reversed(self.sm_patches):
            p.stop()
        self.env_patch.stop()
        self.tmpdir.cleanup()

    def test_01_multiday_compounding_across_weekends_and_quiet_days(self):
        sm = self.sm
        day1 = "2026-12-07"
        day2_quiet = "2026-12-08"
        day5_monday = "2026-12-11"

        # Seed Day 1 realized gain (+2,500) starting from 100,000
        with sm._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO daily_stats
                (date, total_trades, winning_trades, losing_trades, gross_pnl,
                 capital_start, capital_end, broker_buying_power, realized_equity,
                 unrealized_pnl, estimated_total_equity)
                VALUES (?, 1, 1, 0, 2500.0, 100000.0, 102500.0, 102500.0, 102500.0, 0.0, 102500.0)
                """,
                (day1,),
            )
            # Day 2 had 0 trades (realized_equity matches Day 1)
            conn.execute(
                """
                INSERT INTO daily_stats
                (date, total_trades, winning_trades, losing_trades, gross_pnl,
                 capital_start, capital_end, broker_buying_power, realized_equity,
                 unrealized_pnl, estimated_total_equity)
                VALUES (?, 0, 0, 0, 0.0, 102500.0, 102500.0, 102500.0, 102500.0, 0.0, 102500.0)
                """,
                (day2_quiet,),
            )

        with mock.patch("core.market_calendar.is_trading_day", return_value=True), \
             mock.patch.object(sm, "datetime") as mock_dt, \
             mock.patch("core.trading_settings.get", side_effect=lambda sec, k, d=None: True if k == "paper_compounding_enabled" else (100000 if k == "paper_capital" else d)):
            mock_dt.now.return_value = datetime(2026, 12, 11, 9, 5)
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.strptime = datetime.strptime
            sm.initialize_daily_capital(require_trading_day=True)

            with sm._get_conn() as conn:
                row = dict(conn.execute("SELECT * FROM daily_stats WHERE date = ?", (day5_monday,)).fetchone())
        self.assertAlmostEqual(row["capital_start"], 102500.0, places=2)
        self.assertAlmostEqual(row["realized_equity"], 102500.0, places=2)
        self.assertAlmostEqual(row["capital_end"], 102500.0, places=2)

    def test_02_loss_shrinks_compounded_equity_for_next_day(self):
        sm = self.sm
        with sm._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO daily_stats
                (date, total_trades, winning_trades, losing_trades, gross_pnl,
                 capital_start, capital_end, broker_buying_power, realized_equity,
                 unrealized_pnl, estimated_total_equity)
                VALUES ('2026-12-09', 1, 0, 1, -5000.0, 100000.0, 95000.0, 95000.0, 95000.0, 0.0, 95000.0)
                """
            )
        with mock.patch("core.market_calendar.is_trading_day", return_value=True), \
             mock.patch("core.trading_settings.get", side_effect=lambda sec, k, d=None: True if k == "paper_compounding_enabled" else (100000 if k == "paper_capital" else d)):
            sm.initialize_daily_capital(require_trading_day=True)
            stats = sm.get_today_stats()
        self.assertAlmostEqual(stats["capital_start"], 95000.0, places=2)

    def test_03_partial_close_and_full_close_sqlite_flow(self):
        sm = self.sm
        sm.initialize_daily_capital(require_trading_day=False)
        sm.save_open_position({
            "symbol": "RELIANCE",
            "action": "LONG",
            "quantity": 100,
            "entry_price": 1000.0,
            "stop_loss": 985.0,
            "target_price": 1030.0,
            "strategy": "BUY_R7_VARIANT_D",
            "trading_symbol": "RELIANCE-EQ",
            "entry_ws_candles": 12,
        })
        pos = sm.get_open_positions()
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]["entry_ws_candles"], 12)

        # Partial close 75 shares at ₹1020
        ok_partial = sm.partial_close_position(
            symbol="RELIANCE",
            exit_price=1020.0,
            exit_qty=75,
            reason="PARTIAL_PROFIT_TARGET",
        )
        self.assertTrue(ok_partial)

        rem = sm.get_open_positions()
        self.assertEqual(len(rem), 1)
        self.assertEqual(rem[0]["quantity"], 25)

        stats_mid = sm.get_today_stats()
        expected_partial_net = 1500.0 - sm.calculate_transaction_costs(1000.0, 1020.0, 75, direction="LONG")
        self.assertAlmostEqual(stats_mid["gross_pnl"], expected_partial_net, places=2)
        self.assertAlmostEqual(stats_mid["capital_end"], 100000.0 + expected_partial_net, places=2)

        # Full remaining close 25 shares via partial_close_position
        ok_full = sm.partial_close_position(
            symbol="RELIANCE",
            exit_price=1024.0,
            exit_qty=25,
            reason="TRAILING_SL",
        )
        self.assertTrue(ok_full)
        self.assertEqual(len(sm.get_open_positions()), 0)

    def test_04_short_transaction_costs_and_unrealized_pnl(self):
        sm = self.sm
        oe = self.oe
        sm.initialize_daily_capital(require_trading_day=False)

        long_cost = sm.calculate_transaction_costs(1000.0, 1020.0, 100, direction="LONG")
        short_cost = sm.calculate_transaction_costs(1020.0, 1000.0, 100, direction="SHORT")
        self.assertAlmostEqual(long_cost, short_cost, places=2)

        # Short entry at 1000, current LTP at 970 -> +3000 unrealized PnL
        sm.save_open_position({
            "symbol": "TATAELXSI",
            "action": "SHORT",
            "quantity": 100,
            "entry_price": 1000.0,
            "stop_loss": 1015.0,
            "target_price": 970.0,
            "strategy": "SHORT_STREAK_MOMENTUM_BREAKDOWN",
        })
        with mock.patch("core.data_fetcher.get_latest_tick", return_value={"ltp": 970.0}):
            val = oe._current_position_valuation()
            self.assertAlmostEqual(val["unrealized_pnl"], 3000.0, places=2)

        # Paper available capital with 5x leverage: 100,000 notional blocks 20,000 margin -> 80,000 free
        avail = oe._calculate_paper_capital_available()
        self.assertAlmostEqual(avail, 80000.0, places=2)

    def test_05_short_and_long_strategy_direction_filtering(self):
        import pandas as pd
        import core.strategy as strat

        # Construct mock evaluation context where both LONG sell set and SHORT buy set could fire
        df = pd.DataFrame([{"open": 100, "high": 101, "low": 99, "close": 99.5, "volume": 1000,
                            "rsi": 25.0, "ema20": 105.0, "ema50": 110.0, "macd": -1.0,
                            "macd_signal": -0.5, "bb_upper": 115.0, "bb_lower": 98.0,
                            "atr": 1.5, "vol_ratio": 2.0}] * 5)
        ctx = strat.StrategyEvaluationContext(side="sell", indicator_df=df)

        # Even if price < ema50, SELL_R7_EMA50_DYN_EXIT (applicable_side=LONG) must NOT trigger for SHORT
        with mock.patch.object(strat, "_strategy_set_enabled", return_value=True):
            res_short = strat._strategy_set_evaluator.evaluate("sell", ctx, direction="SHORT")
            self.assertIsNone(res_short, "LONG exit rule leaked onto SHORT position!")

            res_long = strat._strategy_set_evaluator.evaluate("sell", ctx, direction="LONG")
            if res_long:
                self.assertEqual(res_long["set_name"], "SELL_R7_EMA50_DYN_EXIT")

    def test_06_ema50_seed_not_discarded_at_26_ws_candles(self):
        import core.strategy as strat

        strat._yfinance_cache["INFY"] = [
            {"bucket": f"2026-12-10 09:{i:02d}", "open": 1500.0, "high": 1502.0, "low": 1499.0, "close": 1501.0, "volume": 1000.0}
            for i in range(40)
        ]
        ws_candles = [
            {"bucket": f"2026-12-11 {9 + (i * 5) // 60:02d}:{(i * 5) % 60:02d}", "open": 1510.0, "high": 1512.0, "low": 1508.0, "close": 1511.0, "volume": 500.0}
            for i in range(30)
        ]
        with mock.patch.object(strat, "get_candle_history", return_value=ws_candles):
            merged = strat._get_candles_with_yfinance_seed("INFY")
        self.assertGreaterEqual(len(merged), 50, "Seed discarded too early — EMA50 would become NaN!")

    def test_07_stale_candle_rejected_and_day_high_ignored(self):
        import core.data_fetcher as df

        df.reset_daily_market_state()
        yesterday = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d 15:25")
        with df._lock:
            df._current_candle["BHEL"] = {"bucket": yesterday, "open": 250.0, "high": 251.0, "low": 249.0, "close": 250.5, "volume": 0.0}

        self.assertIsNone(df.get_forming_open("BHEL"))
        self.assertIsNone(df.get_today_open("BHEL"))

        # Test day cumulative tick_high/tick_low do not contaminate forming 5m candle
        df.reset_daily_market_state()
        now_market = datetime.now().replace(hour=10, minute=10, second=5, microsecond=0)
        with df._lock:
            df._build_candle("BHEL", ltp=260.0, volume=1000.0, now=now_market, tick_high=290.0, tick_low=240.0)
            df._build_candle("BHEL", ltp=261.0, volume=1100.0, now=now_market + timedelta(seconds=10), tick_high=295.0, tick_low=235.0)
            candle = dict(df._current_candle["BHEL"])
        self.assertAlmostEqual(candle["high"], 261.0, places=2)
        self.assertAlmostEqual(candle["low"], 260.0, places=2)

    def test_08_tsl_candle_close_mode_and_locked_breakeven(self):
        sm = self.sm
        oe = self.oe
        oe._tsl_last_closed_bucket.clear()

        sm.save_open_position({
            "symbol": "POLYCAB",
            "action": "LONG",
            "quantity": 10,
            "entry_price": 5000.0,
            "stop_loss": 4925.0,
            "target_price": 5200.0,
            "strategy": "BUY_STEADY_MOMENTUM_TREND",
        })
        def _fake_cfg(sec, key, default=None):
            vals = {
                ("risk", "tsl_enabled"): True,
                ("risk", "tsl_evaluate_on_candle_close"): True,
                ("risk", "tsl_activation_ratio"): 1.4,
                ("risk", "trailing_sl_percent"): 0.008,
                ("risk", "tsl_mode_after_activation"): True,
                ("risk", "allow_margin"): True,
                ("risk", "margin_leverage"): 5.0,
            }
            return vals.get((sec, key), default)

        with mock.patch.object(oe, "cfg", side_effect=_fake_cfg), \
             mock.patch("core.data_fetcher.get_candle_history", return_value=[]):
            oe.update_trailing_stop_losses({"POLYCAB": 5120.0})
            pos = sm.get_open_positions()[0]
            self.assertAlmostEqual(pos["trailing_sl"], 4925.0, places=2)

        # Now provide a future closed 5m candle closing at 5110 (> 5105 activation threshold)
        future_bucket = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
        closed_bars = [{"bucket": future_bucket, "open": 5060.0, "high": 5115.0, "low": 5055.0, "close": 5110.0, "volume": 1000.0}]
        with mock.patch.object(oe, "cfg", side_effect=_fake_cfg), \
             mock.patch("core.data_fetcher.get_candle_history", return_value=closed_bars):
            oe.update_trailing_stop_losses({"POLYCAB": 5090.0})
            pos = sm.get_open_positions()[0]
            # 5110 * (1 - 0.008) = 5069.12 -> NSE tick rounded to 5069.0
            self.assertAlmostEqual(pos["trailing_sl"], oe.round_to_tick(5110.0 * (1 - 0.008)), places=2)

    def test_09_governance_freeze_and_telegram_token_redaction(self):
        import reflection.adaptive_config_updater as acu
        import reflection.observation_loop as obs
        import core.telegram_notifier as tn
        import core.alerts as alerts

        # Adaptive config updates frozen when adaptive_mutations_enabled = False
        with mock.patch("core.trading_settings.get", side_effect=lambda s, k, d=None: False if k == "adaptive_mutations_enabled" else d), \
             mock.patch("core.trading_settings.save_settings") as save_mock:
            res = acu.apply_adaptive_config()
            self.assertFalse(res)
            save_mock.assert_not_called()

        # Cognition loop skips LLM calls when cognition_agents_enabled = False
        with mock.patch("core.trading_settings.get", side_effect=lambda s, k, d=None: False if k == "cognition_agents_enabled" else d), \
             mock.patch("reflection.cognition_scheduler.schedule_cognitive_cycle") as sched_mock:
            asyncio.run(obs.run_observation_cycle())
            sched_mock.assert_not_called()

        # Telegram token redaction + HTML escaping
        secret_err = "HTTPSConnectionPool: Max retries exceeded for https://api.telegram.org/bot12345678:AAHSecretToken_XYZ/sendMessage"
        redacted = tn._redact_token(secret_err)
        self.assertNotIn("12345678", redacted)
        self.assertNotIn("AAHSecretToken_XYZ", redacted)
        self.assertIn("bot***", redacted)

        with mock.patch.object(alerts, "LAST_ALERT_FILE", self.last_alert_path), \
             mock.patch.object(alerts.NotificationService, "transports", []) as _, \
             mock.patch("core.alerts.push_telegram_message") as tg_mock:
            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "999"}):
                alerts.NotificationService.transports = [alerts.TelegramTransport()]
                alerts.alert_critical("Bad condition Gap < -0.6% & RSI > 70")
                sent_msg = tg_mock.call_args[0][0]
                self.assertIn("&lt;", sent_msg)
                self.assertIn("&gt;", sent_msg)

    def test_10_market_calendar_weekend_and_2027(self):
        from core.market_calendar import is_trading_day, next_trading_day

        # Weekend always False
        self.assertFalse(is_trading_day(date(2026, 12, 12)))  # Saturday
        self.assertFalse(is_trading_day(date(2026, 12, 13)))  # Sunday
        # Known 2026 Christmas holiday
        self.assertFalse(is_trading_day(date(2026, 12, 25)))
        # Provisional 2027 Republic Day & Mahatma Gandhi Jayanti
        self.assertFalse(is_trading_day(date(2027, 1, 26)))
        self.assertFalse(is_trading_day(date(2027, 10, 2)))
        # Normal weekday
        self.assertTrue(is_trading_day(date(2026, 12, 14)))  # Monday
        self.assertEqual(next_trading_day(date(2026, 12, 11)), date(2026, 12, 14))

    def test_11_audit_logger_midnight_rollover_and_circuit_breaker(self):
        import core.audit_logger as al
        from core.circuit_breaker import get_breaker, halt_all_trading, reset_all_breakers

        audit_dir = str(self.tmp_path / "audit")
        os.makedirs(audit_dir, exist_ok=True)
        with mock.patch.object(al, "AUDIT_DIR", audit_dir):
            logger_obj = al.AuditLogger()
            with mock.patch.object(al, "datetime") as mdt:
                mdt.now.return_value = datetime(2026, 12, 11, 15, 0)
                logger_obj.log_event("TEST_EV", {"d": 1})
                mdt.now.return_value = datetime(2026, 12, 14, 9, 15)
                logger_obj.log_event("TEST_EV", {"d": 2})
            self.assertTrue(os.path.exists(os.path.join(audit_dir, "2026-12-11.jsonl")))
            self.assertTrue(os.path.exists(os.path.join(audit_dir, "2026-12-14.jsonl")))

        halt_all_trading("TEST_DAILY_LOSS")
        self.assertTrue(get_breaker("strategy").is_open())
        self.assertTrue(get_breaker("order").is_open())
        self.assertFalse(get_breaker("broker").is_open())
        reset_all_breakers()
        self.assertFalse(get_breaker("strategy").is_open())
        self.assertFalse(get_breaker("order").is_open())


if __name__ == "__main__":
    unittest.main(verbosity=2)
