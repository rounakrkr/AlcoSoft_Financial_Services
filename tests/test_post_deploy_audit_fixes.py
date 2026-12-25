import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class TestPostDeployAuditFixes(unittest.TestCase):
    def test_circuit_breaker_get_all_status_alias(self):
        from core import circuit_breaker

        self.assertIs(circuit_breaker.get_all_status, circuit_breaker.get_status)
        status = circuit_breaker.get_all_status()
        for key in ("broker", "order", "data_feed", "strategy"):
            self.assertIn(key, status)

    def test_publish_runtime_status_writes_snapshot_file(self):
        from core.health_monitor import HealthCheck, _publish_runtime_status

        with tempfile.TemporaryDirectory() as tmp:
            orig_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                os.makedirs("data", exist_ok=True)
                health = HealthCheck()
                _publish_runtime_status(health)
                snap_path = Path(tmp) / "data" / "runtime_status.json"
                self.assertTrue(snap_path.exists(), "runtime_status.json must be written")
                data = json.loads(snap_path.read_text(encoding="utf-8"))
                self.assertIn("breakers", data)
                self.assertIn("capital", data)
                self.assertIn("broker", data["breakers"])
            finally:
                os.chdir(orig_cwd)

    def test_midcap50_ltm_symbol_translation(self):
        from screener.morning_screener import MIDCAP_50, _symbol_translation

        self.assertEqual(_symbol_translation.get("MINDTREE"), "LTM")
        self.assertEqual(_symbol_translation.get("LTIMINDTREE"), "LTM")
        self.assertEqual(_symbol_translation.get("LTIM"), "LTM")
        self.assertEqual(len(MIDCAP_50), 50)
        self.assertIn("DIXON", MIDCAP_50)
        self.assertNotIn("LTIM", MIDCAP_50)
        self.assertNotIn("BEL", MIDCAP_50)

    def test_alert_buy_supports_long_and_short_labels(self):
        from core.alerts import NotificationService, alert_buy

        sent = []
        with patch.object(NotificationService, "broadcast", side_effect=lambda m, p="NORMAL": sent.append((m, p))):
            alert_buy("INFY", 10, 1500.0, "BUY_R7_VARIANT_D")
            alert_buy("TCS", 5, 3200.0, "SHORT_STREAK_MOMENTUM_BREAKDOWN", direction="SHORT")

        self.assertEqual(len(sent), 2)
        self.assertIn("ENTRY: INFY (Long)", sent[0][0])
        self.assertIn("🟢", sent[0][0])
        self.assertIn("ENTRY: TCS (Short)", sent[1][0])
        self.assertIn("🔴", sent[1][0])

    def test_regime_min_sample_stocks_in_schema_and_config(self):
        from core import trading_settings

        self.assertEqual(trading_settings.DEFAULTS["risk"].get("regime_min_sample_stocks"), 30)
        schema_keys = {(f["section"], f["key"]) for f in trading_settings.BASE_FIELD_SCHEMA}
        self.assertIn(("risk", "regime_min_sample_stocks"), schema_keys)
        cfg = trading_settings.load_settings(force=True)
        self.assertEqual(cfg["risk"].get("regime_min_sample_stocks"), 30)

    def test_reflection_engine_db_conn_busy_timeout_and_close(self):
        from reflection import reflection_engine

        with tempfile.TemporaryDirectory() as tmp:
            temp_db = Path(tmp) / "reflection_test.db"
            with patch.object(reflection_engine, "DB_PATH", temp_db), patch.object(
                reflection_engine, "_db_available", True
            ):
                reflection_engine._init_db()
                with reflection_engine._db_conn() as conn:
                    timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                    self.assertGreaterEqual(timeout_ms, 10000)

                ok = reflection_engine.record_trade(
                    signal_name="BUY_R7_VARIANT_D",
                    symbol="LTM",
                    entry_price=5000.0,
                    exit_price=5050.0,
                    pnl=500.0,
                    confidence=80.0,
                    time_window="09:30-10:30",
                )
                self.assertTrue(ok)
                summary = reflection_engine.get_database_summary()
                self.assertEqual(summary.get("total_trades_recorded"), 1)
                self.assertIsNotNone(reflection_engine.get_signal_stats("BUY_R7_VARIANT_D"))
                self.assertEqual(len(reflection_engine.get_all_symbol_stats()), 1)

    def test_dashboard_api_status_and_404_handler(self):
        from dashboard import app as dash_mod

        with tempfile.TemporaryDirectory() as tmp:
            orig_cwd = os.getcwd()
            temp_db = Path(tmp) / "test_alcosoft.db"
            temp_ref_db = Path(tmp) / "test_reflection.db"
            os.makedirs(Path(tmp) / "data", exist_ok=True)
            (Path(tmp) / "data" / "runtime_status.json").write_text(
                json.dumps(
                    {
                        "ts": time.time(),
                        "capital": {
                            "mode": "PAPER",
                            "account_equity": 100500.0,
                            "starting_capital": 100000.0,
                            "free_margin": 100500.0,
                            "gross_exposure": 0.0,
                            "margin_blocked": 0.0,
                            "margin_enabled": True,
                            "margin_leverage": 5.0,
                            "margin_utilization": 0.0,
                            "remaining_buying_power": 502500.0,
                            "closed_pnl": 500.0,
                            "unrealized_pnl": 0.0,
                        },
                        "breakers": {},
                    }
                ),
                encoding="utf-8",
            )
            os.chdir(tmp)
            try:
                from core import auth_manager, state_manager
                with patch.object(state_manager, "DB_PATH", str(temp_db)), patch.object(
                    auth_manager, "DB_PATH", str(temp_db)
                ), patch.object(dash_mod, "DB_PATH", str(temp_db)), patch.object(
                    dash_mod, "REFLECTION_DB_PATH", str(temp_ref_db)
                ), patch.object(dash_mod, "_ROOT", str(tmp)):
                    state_manager.initialize_db()
                    auth_manager.initialize_auth_db()
                    conn = sqlite3.connect(temp_db)
                    try:
                        row = conn.execute("SELECT id FROM users LIMIT 1").fetchone()
                        if row:
                            uid = row[0]
                        else:
                            cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
                            if "created_at" in cols and "role" in cols:
                                conn.execute(
                                    "INSERT INTO users (username, password_hash, role, created_at) VALUES ('audit', 'x', 'admin', '2026-12-12T00:00:00')"
                                )
                            elif "role" in cols:
                                conn.execute("INSERT INTO users (username, password_hash, role) VALUES ('audit', 'x', 'admin')")
                            else:
                                conn.execute("INSERT INTO users (username, password_hash) VALUES ('audit', 'x')")
                            conn.commit()
                            uid = conn.execute("SELECT id FROM users WHERE username = 'audit'").fetchone()[0]
                    finally:
                        conn.close()

                    with dash_mod.app.test_client() as c:
                        with c.session_transaction() as sess:
                            sess["_user_id"] = str(uid)
                            sess["_fresh"] = True

                        res = c.get("/api/status")
                        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
                        payload = res.get_json()
                        self.assertIn("capital_snapshot", payload)
                        self.assertAlmostEqual(payload["capital_snapshot"]["account_equity"], 100500.0)

                        missing = c.get("/api/nonexistent-endpoint-check")
                        self.assertEqual(missing.status_code, 404)
            finally:
                os.chdir(orig_cwd)

    def test_sfeed_msg_to_tick_and_quotes_row_to_tick(self):
        from types import SimpleNamespace
        from core import data_fetcher

        cas = SimpleNamespace(type="cas_change", instrument_token="10794")
        self.assertIsNone(data_fetcher._sfeed_msg_to_tick(cas))

        scrip = SimpleNamespace(
            type="scrip",
            instrument_token="10794",
            last_traded_price=130.35,
            volume_traded_today=21133827,
            open_price=133.5,
            close_price=136.0,
        )
        tick = data_fetcher._sfeed_msg_to_tick(scrip)
        self.assertEqual(
            tick,
            {"tk": "10794", "ltp": 130.35, "v": 21133827.0, "o": 133.5, "c": 136.0},
        )

        qtick = data_fetcher._quotes_row_to_tick(
            {
                "exchange_token": "383",
                "ltp": "424.1000",
                "last_volume": "8866145",
                "ohlc": {"open": "422.6", "high": "429.6", "low": "422.05", "close": "421.0"},
            }
        )
        self.assertEqual(
            qtick,
            {"tk": "383", "ltp": 424.1, "v": 8866145.0, "o": 422.6, "c": 421.0},
        )

    def test_start_live_feed_sfeed_and_clean_stop(self):
        import asyncio
        from types import SimpleNamespace
        from core import data_fetcher

        class FakeSFeed:
            def __init__(self):
                self.subscribed = []
                self.closed = asyncio.Event()

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                self.closed.set()

            async def subscribe_scrips(self, tokens):
                self.subscribed = list(tokens)

            async def close(self):
                self.closed.set()

            def __aiter__(self):
                async def _gen():
                    yield SimpleNamespace(
                        type="scrip",
                        instrument_token="2885",
                        last_traded_price=1285.5,
                        volume_traded_today=50000,
                        open_price=1280.0,
                        close_price=1275.0,
                    )
                    await self.closed.wait()
                return _gen()

        fake_client = SimpleNamespace(
            create_websocket=lambda **kw: FakeSFeed(),
            quotes=lambda **kw: [],
        )
        orig_tokens = dict(data_fetcher._token_to_symbol)
        try:
            with patch("core.kotak_client.get_client", return_value=fake_client), patch.object(
                data_fetcher,
                "resolve_instrument_tokens",
                return_value=[{"instrument_token": "2885", "exchange_segment": "nse_cm"}],
            ), patch.object(data_fetcher, "_publish_feed_stats"):
                data_fetcher._token_to_symbol["2885"] = "RELIANCE"
                data_fetcher.start_live_feed(["RELIANCE"])
                deadline = time.time() + 3.0
                while time.time() < deadline and not data_fetcher.get_latest_tick("RELIANCE"):
                    time.sleep(0.05)
                tick = data_fetcher.get_latest_tick("RELIANCE")
                self.assertIsNotNone(tick)
                self.assertEqual(tick["ltp"], 1285.5)
                data_fetcher.stop_live_feed()
                self.assertIsNone(data_fetcher._sfeed_thread)
        finally:
            data_fetcher._token_to_symbol.clear()
            data_fetcher._token_to_symbol.update(orig_tokens)

    def test_call_client_limits_supports_v3_and_v2_signatures(self):
        from core.kotak_client import call_client_limits

        class V3Client:
            def limits(self):
                return {"Net": "50000", "stat": "Ok"}

        class V2Client:
            def limits(self, segment=None, exchange=None, product=None):
                if segment is None:
                    raise TypeError("segment required")
                return {"Net": "25000", "segment": segment}

        self.assertEqual(call_client_limits(V3Client())["Net"], "50000")
        self.assertEqual(call_client_limits(V2Client())["Net"], "25000")

    def test_telegram_error_handler_and_auth_warning_dedup(self):
        import asyncio
        from types import SimpleNamespace
        from flask import Flask
        from telegram.error import NetworkError
        import telegram_daemon
        from core import auth_manager

        ctx = SimpleNamespace(error=NetworkError("Bad Gateway"))
        asyncio.run(telegram_daemon._on_telegram_error(None, ctx))

        app = Flask(__name__)
        auth_manager._bypass_weak_warned = False
        with app.test_request_context("/", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
            with patch.dict(os.environ, {"LOCAL_ADMIN_BYPASS": "true", "LOCAL_ADMIN_BYPASS_TOKEN": ""}):
                self.assertFalse(auth_manager.is_trusted_local_admin_access())
                self.assertTrue(auth_manager._bypass_weak_warned)
                self.assertFalse(auth_manager.is_trusted_local_admin_access())


if __name__ == "__main__":
    unittest.main()
