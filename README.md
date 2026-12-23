# AlcoSoft Financial Services

Intraday NSE Midcap algorithmic trading engine built in Python.

Currently operated in **PAPER mode** on a **1-GB RAM Oracle Cloud VM** (systemd-managed services, active market window `09:05–15:30 IST` on trading days, off-hours/holidays skipped to avoid idle reconnect loops).

## Key Engineering Highlights

- **Deterministic execution over LLMs:** An earlier 4-agent LLM "War Room" was removed after reliability and decision-consistency issues. Live signal evaluation, risk guards, and state tracking now run purely on deterministic config-driven rules and SQLite statistics (`config/trading_settings.json` sets `scheduling.cognition_agents_enabled: false` and `risk.adaptive_mutations_enabled: false`).
- **Kotak Neo SFeed WebSocket migration (`kotakneoapi==3.0.13`):** After Kotak decommissioned `wss://mlhsm.kotaksecurities.com`, `core/data_fetcher.py` migrated to a managed asyncio-thread `SFeedWebSocket` (`wss://sfeed.kotaksecurities.com/apifeed`) with REST `quotes(quote_type="all")` fallback and a compatibility wrapper (`call_client_limits()`) in `core/kotak_client.py`.
- **Duplicate-SELL prevention & manual-exit guard:**
  - Serializes order submission under `_order_lock` in `core/order_executor.py`.
  - Runs a **Cancel-Verify-Replace** broker stop-loss state machine (`States A/B/C/D`) before software exits.
  - Queries live, product-scoped broker net position (`_get_live_broker_net_qty`) before submitting `LIVE` exits so an external/manual close (`net qty == 0`, empty data, or Kotak `stCode: 5203` `"No Data"`) sends **zero duplicate exit orders** and marks local SQLite `CLOSED` with `reconciliation_status="RECONCILIATION_PENDING"`. Separate `CNC` holdings do not mask a closed `MIS` position, partial manual exits cap exit size to remaining broker net quantity, and broker position API errors fail closed (`return False`).
- **Paper-mode fidelity & observability:** Supports compounded virtual equity (`risk.paper_compounding_enabled: true`), configurable slippage (`risk.paper_slippage_pct`), candle-close trailing stop-loss evaluation (`risk.tsl_evaluate_on_candle_close: true`), SQLite WAL/busy-timeout handling, circuit breakers, a Flask + Socket.IO dashboard, and Telegram monitoring daemon.

## Architecture

```text
Kotak Neo API (SFeedWebSocket + REST quotes fallback, TOTP/MPIN auth)
  -> core/data_fetcher.py       (live ticks & 5-min candle aggregation)
  -> screener/morning_screener.py + core/regime_filter.py
  -> core/strategy.py           (deterministic rule evaluation)
  -> core/order_executor.py     (_order_lock, SL state machine, manual-exit net-qty guard, PAPER/LIVE modes)
  -> core/state_manager.py      (SQLite positions, orders, trade logs)
  -> core/broker_reconciliation.py (startup LIVE broker vs DB reconciliation)
  -> reflection/reflection_engine.py (SQLite statistics; adaptive mutations frozen by default)
  -> dashboard/app.py           (Flask + Socket.IO UI) & telegram_daemon.py
```

## Core Configuration

Runtime switches live in [config/trading_settings.json](config/trading_settings.json) and [config/strategy_sets.json](config/strategy_sets.json):

- `scheduling.cognition_agents_enabled: false` — keeps optional LLM cognition/screener hooks disabled by default.
- `risk.adaptive_mutations_enabled: false` — freezes automatic post-market threshold edits so strategy settings stay deterministic.
- `risk.paper_compounding_enabled: true` — carries virtual equity across sessions in `PAPER` mode.
- `risk.tsl_evaluate_on_candle_close: true` — evaluates trailing stop updates on closed 5-minute candles.

Copy environment secrets (broker credentials, Telegram bot token, dashboard auth settings) into a local `.env` file only — `.env`, `*.db`, `data/`, `logs/`, and server-specific systemd/nginx files are excluded from version control.

## Running Verification Tests

```bash
python -m compileall -q core screener reflection dashboard main.py telegram_daemon.py tests
python -m unittest tests/test_paper_mode_end_to_end.py tests/test_post_deploy_audit_fixes.py tests/test_manual_exit_guard.py tests/test_m4_features.py -v
```

`tests/test_manual_exit_guard.py` is fully hermetic (no live broker calls) and covers manual broker exits (no SL + `stCode: 5203`, cancelled SL with `fldQty=0`), `CNC` vs `MIS` isolation, partial manual exits, `SHORT` manual covers, API error fail-closed behavior, and normal full exits.

## Honest Scope & Limitations

- The live deployment runs in `PAPER` mode (Kotak Neo provides live market data); no live capital execution is claimed here.
- The pre-exit broker net-position guard in `core/order_executor.py` is verified via hermetic unit tests simulating Kotak responses; it has not yet been deployed to the Oracle VM or exercised against live `LIVE`-mode broker orders.
- Historical research scripts and generated report artifacts are omitted from public summary claims here; this repository focuses on system engineering, fault tolerance, and deterministic execution.
