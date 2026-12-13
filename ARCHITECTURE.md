# Architecture (v2)

```
src/stockpipe/
  config.py          settings (env overrides), plan credit tables, key loading (~/.config/rag-unified/keys.env)
  stepkit.py         step contract: one JSON result, exit codes 0/1/2/75, per-step flock
  store/schema.sql   DuckDB tables (the contract between stages)          store/db.py  connect, upsert, ledger
  dalalos/client.py  HTTP client: rate limit, concurrency, retries, every call -> api_calls + raw_responses
  dalalos/budget.py  monthly credit ledger (IST months); keeps a reserve for the remaining daily snapshots
  collect/           snapshot.py (daily /screen), backfill.py (10y pack queue), refresh.py (weekly)
  screen/            bracket.py (Z-factor of log market cap, zero lookahead), rules.py (biases_and_pitfalls)
  report/            dossier.py (compact per-stock facts), llm.py (LM Studio tool loop -> validated 10 picks)
  probe.py           measures real credit costs, reprints the budget model
  steps.py           the steps; writing steps share one database lock (DuckDB: one writer process)
  loop.py            24/7 scheduler; runs each step as a subprocess; state logs/loop_state.json, log logs/loop.jsonl
prompts/report.md    analyst instructions for the LLM
data/stocks.duckdb   the database (gitignored)        reports/  generated reports (gitignored)
docs/dalalos/openapi.json   the DalalOS spec this was built against (2026-12-13)
docs/port/          v1 sources ported: z_factor.py and its tests, biases_and_pitfalls.txt
```

## Principles
- **Credits are money.** Each call's charge (`X-DalalOS-Credits-Charged`) is logged; raw responses are kept so a
  parser change never refetches; cursor pages are free; stored history is never refetched; the budget refuses
  backfill/refresh calls that would eat the reserve for the month's remaining daily snapshots.
- **Numbers come from SQL, words from the LLM.** The screen is deterministic. The LLM gets a read-only connection
  (SELECT/WITH only, row cap) and must cite table + date for each number; its output is validated (exactly 10
  candidates from the screen, unique, sector cap) and repaired once, else the step fails.
- **Bias rules** (`docs/port/biases_and_pitfalls.txt`): EQ series and surveillance exclusion; consolidated-first
  statements, never mixed in TTM; demerger/dilution jump flags; sector caps (4 at the LLM stage, 3 in the final 10);
  zero-promoter exemption; a quant-only watch list for thin disclosures; rank hysteresis (enter top 25, exit below 50).
