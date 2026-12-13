# rag-unified v2 (stockpipe)

DalalOS REST API → one DuckDB file → deterministic screen → a local LLM (LM Studio) writes a report of
**10 Indian stocks**; you check them and pick the top 5 by hand. Built to run 24/7 on one Mac.

v1 (web scraping + docling + Qwen3-Embedding + LanceDB) is in git history and in
`../archive/rag-unified-v1-20261213.zip`. There is no vector DB: see [Why no vector DB](#why-no-vector-db).

```
DalalOS ──snapshot (daily, whole market)──▶ daily_snapshot ──bracket──▶ bracket_daily (₹3,500–12,500 cr)
        ──backfill (10y per bracket stock)─▶ price_history, financials, shareholding, events, …
        ──refresh (weekly)─────────────────▶ new announcements, changed financials
                                   screen (biases_and_pitfalls rules) ──▶ screen_results: ~50 llm_candidates
                                   report (LM Studio + read-only SQL) ──▶ reports/<date>.md: 10 picks
```

## Install

```bash
uv sync
mkdir -p ~/.config/rag-unified && echo 'DALALOS_API_KEY=isk_live_…' >> ~/.config/rag-unified/keys.env
export DALALOS_PLAN=business      # pro | business | business_plus (sets the monthly credit budget)
./rag status
```

LM Studio on `localhost:1234` with a model loaded is needed only for `./rag report`.

## Run

```bash
./rag step probe          # FIRST: measures real credits per route (free plan: DALALOS_PLAN=free STOCKPIPE_HISTORY_YEARS=3, --limit 1)
./rag simulate            # a year of collection against a fake DalalOS: credits per month (no key, no credits)
./rag step snapshot       # whole-market daily snapshot (noop on holidays / if already done today)
./rag step bracket        # Z-factor bracket, queues new bracket stocks for the 10-year backfill
./rag step backfill --limit 25
./rag step screen         # bias rules → llm_candidates / quant_only_watch / rejected
./rag report              # LM Studio → reports/<date>.md
./rag loop                # all of the above on a schedule, 24/7 (Ctrl-C, SIGTERM or `touch logs/STOP` to stop)

---
For a report on real companies, the database has to be filled first:
1. Add the DalalOS key (the free plan is enough to try it).
2. Run ./rag step snapshot, then ./rag step bracket.
3. Run ./rag step backfill; full 10-year history needs Pro.
4. Run ./rag step screen.
5. Run ./rag report, with STOCKPIPE_LLM_MODEL=qwen/qwen3.8-27b to use Qwen.

```

Every step prints one JSON line and exits 0 (ok/noop/partial), 1 (failed), 2 (blocked: no key) or 75 (another
writer holds the database). Schedule (IST): after 19:30 every day snapshot → bracket → screen; backfill whenever
the budget allows; Sunday refresh then report.

## API budget (DalalOS credits)

Operating model: ~300 companies on the list, re-evaluated every 3 months (enter after 2 passing quarters in a row,
leave after 2 failing), plus a snapshot of the whole market. A year simulated with the real collection code against
a fake DalalOS that charges by the published rules (`./rag simulate`):

| | Month 1 | Usual month | List-refresh month | Plan |
|---|---|---|---|---|
| Upper bound (daily snapshot, every page charged, 10y held for all) | ~33,400 | ~8,300 | ~10,100 | **Pro (₹699, or ≈ ₹7,000/yr)** |
| Worst case with DalalOS's real history coverage | ~25,400 | ~8,300 | ~9,200 | Pro |
| Best case (weekly snapshot + daily quotes, free continuation pages) | ~18,700 | ~2,800 | ~4,000 | Pro |

Month 1's history download spills into month 2 by itself (the budget defers backfill). Full breakdown, field and
document coverage, provider comparison: [docs/api-costs/](docs/api-costs/REQUIREMENTS.md). Measure real prices on
the free plan with `DALALOS_PLAN=free STOCKPIPE_HISTORY_YEARS=3 ./rag step probe --limit 1` (about 40 credits).

## Why no vector DB

Prices, statements and shareholding are numbers. SQL filters them exactly and every number in the report can be
traced to a table and date; embeddings of numeric rows retrieve badly. A vector index would only help for semantic
search over a large text corpus (annual reports, concall transcripts). If that is ever needed, DuckDB's `vss` and
`fts` extensions add it to the same file.

## Check

```bash
uv run pytest -q          # offline: DalalOS HTTP and the LLM are mocked
uv run ruff check .
```

See [ARCHITECTURE.md](ARCHITECTURE.md). License: AGPL-3.0 ([LICENSE](LICENSE)).
