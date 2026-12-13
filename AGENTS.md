# stockpipe (repo rag-unified, v2)

DalalOS REST API -> one DuckDB file -> deterministic screen -> local LLM (LM Studio) writes a report of 10 Indian
stocks; the user picks the top 5 by hand. Runs 24/7 on an M4 Pro. No vector DB, no scraping.

## Ground rules
- Python 3.11+, one uv env: `uv sync`, `uv run pytest -q`, `uv run ruff check .` (line length 120).
- Shared contract (do not edit; ask the orchestrator): `src/stockpipe/store/schema.sql`, `store/db.py`, `config.py`,
  `stepkit.py`. DalalOS spec: `docs/dalalos/openapi.json` (102 routes; read route descriptions for credit rules).
- Never call the real DalalOS API or LM Studio from code you run or tests: mock HTTP with `respx`, mock the LLM.
- Credits are money: never re-fetch what is stored; use `cursor` continuations (free); keep raw responses
  (`db.save_raw`) so parsing can change without refetching.
- Every response is the DalalOS envelope: `status`, `data`, `error`, `reason_code`, `meta` (`next_cursor`,
  `credits_charged`), header `X-DalalOS-Credits-Charged` is the credit contract.
- Tests offline and fast; one test file per module under `tests/`.
- No co-author lines or "Generated with" text anywhere.
