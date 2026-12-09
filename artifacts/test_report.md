# grokbot verification report

- Generated: `2026-12-09T05:45:10+00:00`
- Python: `3.12.13`
- Platform: `Windows 10 (AMD64)`
- Command: `python scripts/verify.py`

## Test suite

| metric | value |
| --- | --- |
| exit code | 0 |
| tests collected | 249 |
| passed | 249 |
| failed | 0 |
| errors | 0 |
| skipped | 0 |
| duration | 6.041 s |

### Test files

| test | outcome | duration (s) |
| --- | --- | --- |
| `tests/test_alerts.py` | 16/16 passed | |
| `tests/test_app.py` | 11/11 passed | |
| `tests/test_audit.py` | 5/5 passed | |
| `tests/test_binance.py` | 11/11 passed | |
| `tests/test_cli.py` | 8/8 passed | |
| `tests/test_config.py` | 9/9 passed | |
| `tests/test_decision.py` | 14/14 passed | |
| `tests/test_engine.py` | 9/9 passed | |
| `tests/test_features.py` | 10/10 passed | |
| `tests/test_guards.py` | 12/12 passed | |
| `tests/test_http.py` | 9/9 passed | |
| `tests/test_intel.py` | 18/18 passed | |
| `tests/test_killswitch.py` | 6/6 passed | |
| `tests/test_llm_grok.py` | 12/12 passed | |
| `tests/test_llm_schema.py` | 21/21 passed | |
| `tests/test_llm_tools.py` | 10/10 passed | |
| `tests/test_marketdata.py` | 6/6 passed | |
| `tests/test_monitoring.py` | 4/4 passed | |
| `tests/test_paper_broker.py` | 8/8 passed | |
| `tests/test_replay.py` | 9/9 passed | |
| `tests/test_risk.py` | 13/13 passed | |
| `tests/test_simulation.py` | 11/11 passed | |
| `tests/test_strategy.py` | 10/10 passed | |
| `tests/test_triggers.py` | 7/7 passed | |

No failing tests.

## Simulations (synthetic market data)

| scenario | seed | steps | reject rate | fill ratio | trades | return | max DD | Sharpe | risk blocks | exit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| calm | 42 | 400 | 0.0 | 1.0 | 28 | -0.38% | 0.99% | -0.428 | 70 | 0 |
| volatile | 13 | 400 | 0.0 | 1.0 | 9 | -0.43% | 1.68% | -0.120 | 0 | 0 |
| illiquid | 7 | 400 | 0.0 | 1.0 | 0 | 0.00% | 0.00% | 0.000 | 0 | 0 |
| stressed | 99 | 400 | 0.25 | 0.6 | 0 | 0.00% | 0.00% | 0.000 | 0 | 0 |

`risk blocks` counts actions the risk manager rejected (named rule, no order sent). A scenario with zero trades and zero blocks means the market filters fired on every step: the spread was wider than the configured limit or the visible depth was too thin, which is the intended fail-safe behaviour.

## Determinism check

- Two consecutive runs of the same seeded simulation produced identical output (sha256[:16] = `6e133cec42174635`).

## Environment constraints

- This machine has no outbound internet access to api.x.ai / api.binance.com, so live API calls and live paper trading could not be executed here; every live code path is covered by mocked-transport unit tests.
- All simulations above use synthetic market data generated in-process and are fully reproducible from the recorded seed.
