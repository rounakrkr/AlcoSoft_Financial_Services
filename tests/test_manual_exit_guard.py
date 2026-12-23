import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class TestManualExitDuplicateSellGuard(unittest.TestCase):
    """
    Hermetic unit tests verifying the pre-exit live broker net-position guard
    in _place_sell_order_impl():
    - Manual broker exit (net qty == 0, empty list, or Kotak stCode 5203) sends
      ZERO exit orders and reconciles the local SQLite trade row to CLOSED.
    - Cancelled broker SL with fldQty=0 plus broker flat state still sends ZERO
      duplicate SELL orders.
    - Separate CNC holdings never mask a closed MIS position.
    - Partial manual exit caps the exit order to remaining broker net qty.
    - SHORT manual cover sends ZERO cover BUY orders and closes local SQLite.
    - Broker positions API errors / None / non-5203 Not_Ok fail closed (0 orders
      sent, local position stays OPEN).
    - Normal exit proceeds with full quantity when broker holds the full qty.
    """

    def _setup_open_position(self, tmp_dir: str, action: str = "LONG", sl_order_id: str = "", quantity: int = 10):
        from core import state_manager, order_executor

        db_path = Path(tmp_dir) / "test_manual_exit.db"
        self._fake_client = MagicMock()
        patches = [
            patch.object(state_manager, "DB_PATH", str(db_path)),
            patch.dict(os.environ, {"TRADING_MODE": "LIVE"}, clear=False),
            patch.object(order_executor, "_get_trading_mode", return_value="LIVE"),
            patch.object(order_executor, "_get_available_capital", return_value=100000.0),
            patch.object(order_executor, "record_order_sent"),
            patch("core.alerts.alert_sell"),
            patch("core.kotak_client.get_client", return_value=self._fake_client),
            patch("core.api_resilience.call_broker_api", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            patch("core.order_verifier.fetch_kotak_order_row", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        state_manager.initialize_db()
        is_long = action == "LONG"
        state_manager.save_open_position(
            {
                "symbol": "INFY",
                "trading_symbol": "INFY-EQ",
                "action": action,
                "quantity": quantity,
                "entry_price": 1500.0,
                "stop_loss": 1485.0 if is_long else 1515.0,
                "target_price": 1530.0 if is_long else 1470.0,
                "order_id": "ORD-ENTRY-1",
                "sl_order_id": sl_order_id,
                "strategy": "BUY_R7_VARIANT_D" if is_long else "SHORT_STREAK_MOMENTUM_BREAKDOWN",
                "confidence": 80,
                "trading_mode": "LIVE",
            }
        )
        return state_manager, order_executor

    def test_manual_exit_no_sl_stcode_5203_sends_zero_sell_and_closes_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_manager, order_executor = self._setup_open_position(tmp, action="LONG", sl_order_id="")
            self._fake_client.positions.return_value = {
                "stCode": 5203,
                "errMsg": "No Data",
                "desc": "data not found",
                "stat": "Not_Ok",
            }
            sent_orders = []

            with patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-1"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="COMPLETE"):
                result = order_executor.place_sell_order("INFY", 1505.0, reason="STOPLOSS")

            self.assertEqual(sent_orders, [])
            self.assertTrue(result)
            self.assertEqual(state_manager.get_open_positions(), [])

    def test_manual_exit_with_cancelled_sl_sends_zero_sell_and_closes_db(self):
        from core import order_verifier

        with tempfile.TemporaryDirectory() as tmp:
            state_manager, order_executor = self._setup_open_position(tmp, action="LONG", sl_order_id="SL-123")
            self._fake_client.positions.return_value = {
                "stat": "Ok",
                "stCode": 200,
                "data": [
                    {"trdSym": "INFY-EQ", "prod": "MIS", "flBuyQty": "10", "flSellQty": "10"},
                ],
            }
            sent_orders = []

            with patch.object(order_executor, "_cancel_kotak_order", return_value=False), \
                 patch.object(
                     order_verifier,
                     "fetch_kotak_order_row",
                     return_value={"nOrdNo": "SL-123", "ordSt": "cancelled", "fldQty": 0},
                 ), \
                 patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-2"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="COMPLETE"):
                result = order_executor.place_sell_order("INFY", 1505.0, reason="STOPLOSS")

            self.assertEqual(sent_orders, [])
            self.assertTrue(result)
            self.assertEqual(state_manager.get_open_positions(), [])

    def test_cnc_holding_does_not_mask_closed_mis_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_manager, order_executor = self._setup_open_position(tmp, action="LONG", sl_order_id="")
            self._fake_client.positions.return_value = {
                "stat": "Ok",
                "stCode": 200,
                "data": [
                    {"trdSym": "INFY-EQ", "prod": "CNC", "netQty": "10"},
                    {"trdSym": "INFY-EQ", "prod": "MIS", "cfBuyQty": "10", "cfSellQty": "10", "flBuyQty": "0", "flSellQty": "0"},
                ],
            }
            sent_orders = []

            with patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-3"):
                result = order_executor.place_sell_order("INFY", 1505.0, reason="SIGNAL", product="MIS")

            self.assertEqual(sent_orders, [])
            self.assertTrue(result)
            self.assertEqual(state_manager.get_open_positions(), [])

    def test_partial_manual_exit_caps_sell_quantity(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_manager, order_executor = self._setup_open_position(tmp, action="LONG", sl_order_id="", quantity=10)
            self._fake_client.positions.return_value = {
                "stat": "Ok",
                "stCode": 200,
                "data": [
                    {"trdSym": "INFY-EQ", "prod": "MIS", "flBuyQty": "10", "flSellQty": "6"},
                ],
            }
            sent_orders = []

            with patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-4"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="COMPLETE"):
                result = order_executor.place_sell_order("INFY", 1505.0, reason="SIGNAL", product="MIS")

            self.assertTrue(result)
            self.assertEqual(len(sent_orders), 1)
            self.assertEqual(sent_orders[0]["quantity"], 4)
            self.assertEqual(sent_orders[0]["transaction"], "S")

    def test_short_manual_cover_sends_zero_buy_and_closes_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_manager, order_executor = self._setup_open_position(tmp, action="SHORT", sl_order_id="", quantity=10)
            self._fake_client.positions.return_value = {"stat": "Ok", "stCode": 200, "data": []}
            sent_orders = []

            with patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-5"):
                result = order_executor.place_sell_order("INFY", 1495.0, reason="STOPLOSS", product="MIS")

            self.assertEqual(sent_orders, [])
            self.assertTrue(result)
            self.assertEqual(state_manager.get_open_positions(), [])

    def test_broker_positions_api_error_fails_closed(self):
        for payload in (
            None,
            {"stat": "Not_Ok", "stCode": 100008, "errMsg": "Invalid session"},
            RuntimeError("network timeout"),
        ):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                state_manager, order_executor = self._setup_open_position(tmp, action="LONG", sl_order_id="")
                if isinstance(payload, Exception):
                    self._fake_client.positions.side_effect = payload
                else:
                    self._fake_client.positions.side_effect = None
                    self._fake_client.positions.return_value = payload
                sent_orders = []

                with patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-6"):
                    result = order_executor.place_sell_order("INFY", 1505.0, reason="STOPLOSS")

                self.assertFalse(result)
                self.assertEqual(sent_orders, [])
                self.assertEqual(len(state_manager.get_open_positions()), 1)

    def test_normal_exit_with_full_broker_qty_sends_full_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_manager, order_executor = self._setup_open_position(tmp, action="LONG", sl_order_id="", quantity=10)
            self._fake_client.positions.return_value = {
                "stat": "Ok",
                "stCode": 200,
                "data": [
                    {"trdSym": "INFY-EQ", "prod": "MIS", "flBuyQty": "10", "flSellQty": "0"},
                ],
            }
            sent_orders = []

            with patch.object(order_executor, "_send_kotak_order", side_effect=lambda **kw: sent_orders.append(kw) or "ORD-7"), \
                 patch.object(order_executor, "wait_for_order_verification", return_value="COMPLETE"):
                result = order_executor.place_sell_order("INFY", 1505.0, reason="TARGET", product="MIS")

            self.assertTrue(result)
            self.assertEqual(len(sent_orders), 1)
            self.assertEqual(sent_orders[0]["quantity"], 10)
            self.assertEqual(sent_orders[0]["transaction"], "S")
            self.assertEqual(state_manager.get_open_positions(), [])


if __name__ == "__main__":
    unittest.main()
