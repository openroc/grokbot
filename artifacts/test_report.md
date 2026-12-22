# grokbot verification report

- Generated: `2026-12-22T00:28:49+00:00`
- Python: `3.11.15`
- Platform: `Windows 10 (AMD64)`
- Command: `python scripts/verify.py`

## Test suite

| metric | value |
| --- | --- |
| exit code | 0 |
| tests collected | 641 |
| passed | 641 |
| failed | 0 |
| errors | 0 |
| skipped | 0 |
| duration | 54.396 s |

### Test files

| test | outcome | duration (s) |
| --- | --- | --- |
| `tests/test_alerts.py` | 16/16 passed | |
| `tests/test_app.py` | 11/11 passed | |
| `tests/test_archive.py` | 9/9 passed | |
| `tests/test_audit.py` | 10/10 passed | |
| `tests/test_binance.py` | 11/11 passed | |
| `tests/test_cli.py` | 11/11 passed | |
| `tests/test_config.py` | 14/14 passed | |
| `tests/test_decision.py` | 14/14 passed | |
| `tests/test_engine.py` | 9/9 passed | |
| `tests/test_features.py` | 10/10 passed | |
| `tests/test_fix_adjust_sl_tp.py` | 25/25 passed | |
| `tests/test_fix_confidence_percent.py` | 12/12 passed | |
| `tests/test_fix_context_sizing.py` | 14/14 passed | |
| `tests/test_fix_degraded_reporting.py` | 14/14 passed | |
| `tests/test_fix_intel_feeds.py` | 39/39 passed | |
| `tests/test_fix_intel_timeout.py` | 18/18 passed | |
| `tests/test_fix_intel_triggers.py` | 11/11 passed | |
| `tests/test_fix_killswitch.py` | 7/7 passed | |
| `tests/test_fix_llm_http.py` | 36/36 passed | |
| `tests/test_fix_min_order_notional.py` | 15/15 passed | |
| `tests/test_fix_monitoring_models.py` | 7/7 passed | |
| `tests/test_fix_news_rate_limit.py` | 15/15 passed | |
| `tests/test_fix_position_percent.py` | 15/15 passed | |
| `tests/test_fix_protective_audit.py` | 10/10 passed | |
| `tests/test_fix_reducing_orders.py` | 5/5 passed | |
| `tests/test_guards.py` | 12/12 passed | |
| `tests/test_http.py` | 11/11 passed | |
| `tests/test_intel.py` | 18/18 passed | |
| `tests/test_killswitch.py` | 6/6 passed | |
| `tests/test_layering.py` | 15/15 passed | |
| `tests/test_llm_grok.py` | 12/12 passed | |
| `tests/test_llm_schema.py` | 23/23 passed | |
| `tests/test_llm_tools.py` | 10/10 passed | |
| `tests/test_marketdata.py` | 6/6 passed | |
| `tests/test_monitoring.py` | 4/4 passed | |
| `tests/test_paper_broker.py` | 8/8 passed | |
| `tests/test_proxy_env.py` | 26/26 passed | |
| `tests/test_regressions.py` | 29/29 passed | |
| `tests/test_replay.py` | 9/9 passed | |
| `tests/test_risk.py` | 13/13 passed | |
| `tests/test_simulation.py` | 11/11 passed | |
| `tests/test_strategy.py` | 10/10 passed | |
| `tests/test_triggers.py` | 8/8 passed | |
| `tests/test_web.py` | 52/52 passed | |

No failing tests.

## Simulations (synthetic market data)

| scenario | seed | steps | reject rate | fill ratio | trades | return | max DD | Sharpe | risk blocks | exit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| calm | 42 | 400 | 0.0 | 1.0 | 29 | -0.00% | 0.01% | -0.302 | 77 | 0 |
| volatile | 13 | 400 | 0.0 | 1.0 | 7 | -0.00% | 0.02% | -0.088 | 0 | 0 |
| illiquid | 7 | 400 | 0.0 | 1.0 | 0 | 0.00% | 0.00% | 0.000 | 0 | 0 |
| stressed | 99 | 400 | 0.25 | 0.6 | 0 | 0.00% | 0.00% | 0.000 | 0 | 0 |

`risk blocks` counts actions the risk manager rejected (named rule, no order sent). A scenario with zero trades and zero blocks means the market filters fired on every step: the spread was wider than the configured limit or the visible depth was too thin, which is the intended fail-safe behaviour.

## Determinism check

- Two consecutive runs of the same seeded simulation produced identical output (sha256[:16] = `0121c20adca20158`).

## Environment constraints

- The unit-test suite itself is fully offline: every code path that touches an external dependency is covered by mocked-transport / mocked-session tests, and the simulations below use synthetic market data generated in-process.
- Live connectivity was checked separately and is NOT part of this run: `grokbot doctor` reached api.binance.com and `grokbot decide` reached the model through an OpenAI-compatible gateway. The official api.x.ai endpoint and real exchange order execution (fills, cancels, partial fills) remain unverified.
- All simulations above use synthetic market data generated in-process and are fully reproducible from the recorded seed.
- The simulation SHA-256 is stable within one Python version. It differs across versions (CPython 3.12 changed float repr), so compare the metrics and risk_blocks numbers across interpreters, not the hash.
