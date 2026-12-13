# rag-unified v2: DalalOS -> DuckDB -> screen -> LM Studio report
type: parallel (2 builders, disjoint packages)   interfaces: store/schema.sql, store/db.py, config.py, stepkit.py (fixed)

## Interfaces each task must provide
- dalalos/client.py: `class DalalosClient(conn, settings=None, transport=None)`;
  `get(route, *, path_params=None, params=None, job, symbol=None, all_pages=True) -> ApiResult`
  `ApiResult(data, meta, credits, http_status, reason_code, pages)`; raises `QuotaExceeded` (402), `BudgetExceeded`
  (pre-check), `DalalosError`. Logs every HTTP call via db.record_api_call + db.save_raw. Token bucket
  settings.rate_per_min, semaphore settings.concurrency, retry 429/5xx with backoff (tenacity), 0-credit retries.
- dalalos/budget.py: `Budget(conn, settings)`: spent(month=None), remaining(), trading_days_left(today),
  reserve(today), can_spend(credits, job) -> bool (snapshot may use the reserve; backfill/refresh may not).
- collect/snapshot.py: `run_snapshot(conn, client, today=None) -> dict` (stepkit result). /screen whole market,
  paged with cursor, -> daily_snapshot + securities; fii-dii -> fii_dii; /calendar -> market_calendar. Noop if
  job_runs has (snapshot, trade_date) ok. Skip non-trading days.
- collect/backfill.py: `enqueue_bracket(conn, trade_date) -> int`; `run_backfill(conn, client, limit=None) -> dict`.
  Datasets per symbol (10y = settings.history_years): price_history (days=3653), financials_q (from_fy/to_fy, limit 40),
  financials_a (period_type=annual), shareholding (range), corporate_actions, dividends(->corporate_actions),
  events (range, paged), profile, valuation-history, delivery-trends, pledge-trend, financial-trends -> metric_series.
  Stops cleanly when budget.can_spend says no (status partial, reason budget).
- collect/refresh.py: `run_refresh(conn, client, today=None) -> dict`: weekly events (no range: 1 credit) for
  bracket stocks; /changes/financials since last run -> re-pull financials/shareholding for changed symbols.
- screen/bracket.py: `compute_bracket(conn, trade_date=None) -> dict`: port docs/port/z_factor.py onto
  daily_snapshot -> bracket_daily (zero lookahead: only that day's cross-section).
- screen/rules.py: `run_screen(conn, run_date=None, settings=None) -> dict` -> screen_results, rules from
  docs/port/biases_and_pitfalls.txt; lists llm_candidates (<= settings.llm_candidates, sector cap
  settings.sector_cap_llm_stage), quant_only_watch, rejected.
- report/dossier.py: `build_dossier(conn, symbol) -> str` (compact markdown, <= ~1500 tokens, numbers with dates).
- report/llm.py: `generate_report(conn_ro, settings=None, client=None) -> dict` LM Studio OpenAI-compatible tool
  loop; tools run_sql (SELECT/WITH only, read-only conn, row cap), get_dossier(symbol), list_candidates();
  final answer = JSON of exactly settings.picks picks validated with pydantic (symbol in candidates, unique,
  sector cap settings.sector_cap_final, thesis, risks, key_numbers citing table+date); one repair retry; writes
  reports/<date>.md + reports table.

| task | worker (profile) | owns files | acceptance check | cap |
|---|---|---|---|---|
| T1 API + collection | claude (builder) | src/stockpipe/dalalos/**, src/stockpipe/collect/**, tests/test_client.py, tests/test_budget.py, tests/test_snapshot.py, tests/test_backfill.py, tests/test_refresh.py | `uv run pytest -q tests/test_client.py tests/test_budget.py tests/test_snapshot.py tests/test_backfill.py tests/test_refresh.py` green; ruff clean | 30m |
| T2 screen + report | builder-g (builder) | src/stockpipe/screen/**, src/stockpipe/report/**, prompts/report.md, tests/test_bracket.py, tests/test_rules.py, tests/test_dossier.py, tests/test_llm.py | same for its tests; ruff clean | 30m |
| T3 CLI, steps, scheduler, docs | lead | src/stockpipe/__main__.py, steps.py, loop.py, rag, README.md, ARCHITECTURE.md, tests/test_steps.py | `./rag steps`; `uv run pytest -q` | - |
| R1 review T1 | review-g (reviewer, Gemini) | - | verdict | 15m |
| R2 review T2 | review-c (reviewer, Claude) | - | verdict | 15m |
