import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TestClaudeAuditLiveFixes(unittest.TestCase):
    """Hermetic unit tests for the 3 confirmed live bugs flagged during Claude's audit."""

    def setUp(self):
        from core.circuit_breaker import get_breaker
        get_breaker("order").reset()

    def test_quotes_row_prefers_cumulative_volume_over_last_volume(self):
        from core import data_fetcher

        tick = data_fetcher._quotes_row_to_tick({
            "exchange_token": "2885",
            "ltp": "1500.5",
            "last_volume": "12",
            "volume": "450000",
            "ohlc": {"open": "1490.0", "close": "1488.0"},
        })
        self.assertIsNotNone(tick)
        self.assertEqual(tick["v"], 450000.0)
        self.assertEqual(tick["o"], 1490.0)

        tick_fb = data_fetcher._quotes_row_to_tick({
            "exchange_token": "2885",
            "ltp": "1500.5",
            "last_volume": "25",
            "ohlc": {"open": "1490.0", "close": "1488.0"},
        })
        self.assertEqual(tick_fb["v"], 25.0)

    def test_get_today_open_survives_midday_restart_via_tick_day_open(self):
        from core import data_fetcher

        with patch.dict(data_fetcher._token_to_symbol, {"9999": "TESTSYM"}, clear=False):
            data_fetcher.reset_daily_market_state()
            data_fetcher._process_tick({"tk": "9999", "ltp": 1525.0, "v": 50000, "o": 1498.5})
            # Even though first post-restart candle opened at 1525.0, official day open is 1498.5
            self.assertEqual(data_fetcher.get_today_open("TESTSYM"), 1498.5)
            # Subsequent tick with a different open does not overwrite earliest official open
            data_fetcher._process_tick({"tk": "9999", "ltp": 1526.0, "v": 51000, "o": 1500.0})
            self.assertEqual(data_fetcher.get_today_open("TESTSYM"), 1498.5)
            data_fetcher.reset_daily_market_state()
            self.assertIsNone(data_fetcher.get_today_open("TESTSYM"))

    def test_buy_timeout_cancels_zero_fill_and_saves_no_phantom_position(self):
        from core import state_manager, order_executor, order_verifier

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test_buy_timeout.db"
            sl_calls = []
            with patch.object(state_manager, "DB_PATH", str(db_path)), \
                 patch.dict(os.environ, {"TRADING_MODE": "LIVE"}, clear=False), \
                 patch.object(order_executor, "_get_trading_mode", return_value="LIVE"), \
                 patch.object(order_executor, "_get_available_capital", return_value=100000.0), \
                 patch.object(order_executor, "calculate_quantity", return_value=10), \
                 patch.object(order_executor, "_send_kotak_order", return_value="ORD-BUY-TO-1"), \
                 patch.object(order_executor, "record_order_sent"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="TIMEOUT"), \
                 patch.object(order_executor, "_cancel_kotak_order", return_value=True) as mock_cancel, \
                 patch.object(order_executor, "_send_kotak_sl_order", side_effect=lambda **kw: sl_calls.append(kw) or "SL-1"), \
                 patch.object(order_executor, "ensure_trade_token_on_client"), \
                 patch.object(order_executor, "entries_are_enabled", return_value=True), \
                 patch.object(order_executor, "validate_and_fix_session_before_order", return_value=True), \
                 patch.object(order_executor, "alert_critical"), \
                 patch("core.kotak_client.get_client"), \
                 patch.object(order_verifier, "fetch_kotak_order_row", side_effect=[
                     {"nOrdNo": "ORD-BUY-TO-1", "ordSt": "open", "fldQty": 0},
                     {"nOrdNo": "ORD-BUY-TO-1", "ordSt": "cancelled", "fldQty": 0},
                 ]):
                state_manager.initialize_db()
                res = order_executor.place_entry_order(
                    symbol="INFY",
                    trading_symbol="INFY-EQ",
                    entry_price=1500.0,
                    stop_loss=1482.0,
                    strategy="BUY_R7_VARIANT_D",
                    confidence=85,
                )
                self.assertFalse(res)
                mock_cancel.assert_called_once_with("ORD-BUY-TO-1")
                self.assertEqual(sl_calls, [])
                self.assertEqual(state_manager.get_open_positions(), [])

    def test_buy_timeout_unconfirmed_cancel_skips_broker_sl_and_recovery(self):
        from core import state_manager, order_executor, order_verifier

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test_buy_timeout_unc.db"
            sl_calls = []
            with patch.object(state_manager, "DB_PATH", str(db_path)), \
                 patch.dict(os.environ, {"TRADING_MODE": "LIVE"}, clear=False), \
                 patch.object(order_executor, "_get_trading_mode", return_value="LIVE"), \
                 patch.object(order_executor, "_get_available_capital", return_value=100000.0), \
                 patch.object(order_executor, "calculate_quantity", return_value=10), \
                 patch.object(order_executor, "_send_kotak_order", return_value="ORD-BUY-TO-2"), \
                 patch.object(order_executor, "record_order_sent"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="TIMEOUT"), \
                 patch.object(order_executor, "_cancel_kotak_order", return_value=False), \
                 patch.object(order_executor, "_send_kotak_sl_order", side_effect=lambda **kw: sl_calls.append(kw) or "SL-2"), \
                 patch.object(order_executor, "ensure_trade_token_on_client"), \
                 patch.object(order_executor, "audit_order_placed"), \
                 patch.object(order_executor, "entries_are_enabled", return_value=True), \
                 patch.object(order_executor, "validate_and_fix_session_before_order", return_value=True), \
                 patch.object(order_executor, "alert_critical"), \
                 patch("core.kotak_client.get_client"), \
                 patch("core.alerts.alert_buy"), \
                 patch.object(order_verifier, "fetch_kotak_order_row", return_value=None):
                state_manager.initialize_db()
                res = order_executor.place_entry_order(
                    symbol="INFY",
                    trading_symbol="INFY-EQ",
                    entry_price=1500.0,
                    stop_loss=1482.0,
                    strategy="BUY_R7_VARIANT_D",
                    confidence=85,
                )
                self.assertIsNotNone(res)
                self.assertEqual(sl_calls, [])
                open_pos = state_manager.get_open_positions()
                self.assertEqual(len(open_pos), 1)
                self.assertIn("UNVERIFIED_ENTRY_TIMEOUT", open_pos[0].get("notes") or "")
                self.assertTrue(bool(open_pos[0].get("entry_time")))  # verify state_manager populates entry_time
                # Recovery loop must NOT place a naked broker SL on UNVERIFIED_ENTRY_TIMEOUT
                order_executor.attempt_broker_sl_recovery()
                self.assertEqual(sl_calls, [])

    def test_buy_timeout_partial_fill_places_sl_for_filled_qty_only(self):
        from core import state_manager, order_executor, order_verifier

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test_buy_timeout_partial.db"
            sl_calls = []
            with patch.object(state_manager, "DB_PATH", str(db_path)), \
                 patch.dict(os.environ, {"TRADING_MODE": "LIVE"}, clear=False), \
                 patch.object(order_executor, "_get_trading_mode", return_value="LIVE"), \
                 patch.object(order_executor, "_get_available_capital", return_value=100000.0), \
                 patch.object(order_executor, "calculate_quantity", return_value=10), \
                 patch.object(order_executor, "_send_kotak_order", return_value="ORD-BUY-TO-3"), \
                 patch.object(order_executor, "record_order_sent"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="TIMEOUT"), \
                 patch.object(order_executor, "_send_kotak_sl_order", side_effect=lambda **kw: sl_calls.append(kw) or "SL-3"), \
                 patch.object(order_executor, "wait_for_sl_verification", return_value="TRIGGER_PENDING"), \
                 patch.object(order_executor, "ensure_trade_token_on_client"), \
                 patch.object(order_executor, "audit_order_placed"), \
                 patch.object(order_executor, "entries_are_enabled", return_value=True), \
                 patch.object(order_executor, "validate_and_fix_session_before_order", return_value=True), \
                 patch.object(order_executor, "alert_critical"), \
                 patch("core.kotak_client.get_client"), \
                 patch("core.alerts.alert_buy"), \
                 patch.object(order_verifier, "fetch_kotak_order_row", return_value={
                     "nOrdNo": "ORD-BUY-TO-3", "ordSt": "open", "fldQty": 4
                 }):
                state_manager.initialize_db()
                res = order_executor.place_entry_order(
                    symbol="INFY",
                    trading_symbol="INFY-EQ",
                    entry_price=1500.0,
                    stop_loss=1482.0,
                    strategy="BUY_R7_VARIANT_D",
                    confidence=85,
                )
            self.assertIsNotNone(res)
            self.assertEqual(len(sl_calls), 1)
            self.assertEqual(sl_calls[0]["quantity"], 4)
            self.assertEqual(res["quantity"], 4)


if __name__ == "__main__":
    unittest.main()
