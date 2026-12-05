# Plan 04: Cheaper MPS padding, live memory-leak checks in the ingest, re-ingest into lancedb_v3

> **Status:** being implemented on branch `feat/fast-embed-leak-checks`, 2026-12-05. The results are filled in below as each step lands.


## Context
PR #10 (Qwen3-Embedding-8B, tesseract OCR, model locator) is merged. Three things are left:
- **Embedding speed.** About 4.1 s per page. Of that, about 56% comes from the embedder's fixed-shape padding on MPS (4.53 s vs 2.90 s per page unpadded). The padding exists because MPS once kept memory for every distinct batch shape and grew to about 60 GB (`processor/pipeline/embedder.py:51-56`). That was measured on an older torch; we now run torch 2.12.1.
- **Memory visibility.** Memory went yellow during the slow tests. Today the ingest only records peak memory every 5 s (`indexer.py:95 _Run.sample_memory`, `pipeline/memwatch.py`). Nothing detects growth or acts on it.
- **The corpus is still in the old 1024-dim table.** It has to be re-embedded into `data/lancedb_v3`.

Work goes on branch `feat/fast-embed-leak-checks`, one commit per step, with no Claude co-author line. Then a PR.

---

## Step 1: padding. Measure first, then pick the cheapest safe setting
**1a. A probe that decides it.** New `processor/tools/mps_shape_probe.py`, so it can be rerun after torch upgrades.
- It loads Qwen3-8B once on MPS and runs 3 scenarios of 60 `encode()` calls each. Each call is 8 texts at a random token length between 32 and 1024, so nearly every call is a new shape.
  - **A:** no padding.
  - **B:** current padding (powers of two).
  - **C:** padding in 64-token steps.
- After every call it records:
  - the process footprint (`memwatch.footprint_mb(os.getpid())`, which includes MPS memory).
  - `torch.mps.driver_allocated_memory()`.
  - the time taken.
- It prints and saves a table to `audit_runs/perf/mps_shapes_<date>.csv`: memory after calls 10, 30 and 60, growth from call 10 to 60, and time per call.

**1b. The decision rule** (written into the probe's output, so it's reproducible):
- **A's growth from call 10 to 60 is under 1.5 GB:** padding is no longer needed. `EMBED_FIXED_SHAPES=off` becomes the default. Expected gain: about 35% of embed time.
- **Otherwise, C's growth is under 3 GB:** keep padding, in 64-token steps. That's about 16 token sizes × 2 row sizes (4 and 8) = 32 shapes at most.
- **Otherwise:** keep today's padding. We just don't gain anything.

**1c. The code** (`processor/config/settings.py`, `processor/pipeline/embedder.py`):
- New setting `EMBED_FIXED_SHAPES` (`auto` / `on` / `off`; `auto` = the probe's verdict on MPS, off elsewhere).
- New setting `EMBED_TOKEN_BUCKET_STEP` (0 = powers of two, as now; 64 = 64-token steps). `_token_bucket(tokens, maximum)` gains a `step` argument.
- `Embedder(fixed_shapes=None)` reads the setting.
- Tests in `tests/test_embedder.py`: buckets for both modes, and the off mode never pads. The existing shape-bound test runs in both bucket modes.
- Docs: "Fixed shapes on MPS" in `Doc/current/04_processing_stages.md` with the measured numbers, plus `05_configuration.md`.
- Rerun `RUN_SLOW=1 tests/test_page_speed.py` and the embed comparison to confirm the gain.

---

## Step 2: memory-leak checks where leaks are most likely

**New `processor/pipeline/leakwatch.py` (pure Python, unit-tested): `Trend(name, threshold_mb, warmup, window)`.**
- `add(mb, cause=None)` feeds one memory reading. The baseline is the median of the first `warmup` readings. A reading tagged with a `cause` (for example "new shape") raises the baseline instead of counting as a leak.
- It reports **suspect** when the last `window` readings are all more than `threshold_mb` above the baseline and still rising, then returns a one-line message. `report()` returns start / baseline / peak / last / growth / number of suspects.

**Where it's wired in:**

| Point (why leaks happen there) | What is measured | What happens |
|---|---|---|
| **Embedder process, after every `encode()`** in `flush()` (`indexer.py:~350`). MPS shape caches and allocator fragmentation | footprint, plus whether `embedder.shapes_used` grew (that's the cause tag) | Suspect: WARNING with shape count and growth, then `embedder._empty_cache()`. At the end the embedder sends its `report()` to the main process in a new `MSG_MEMORY` message, before `MSG_STOP` |
| **Each parse worker, after each file** in `_worker_main`, after `("end", …)` (`indexer.py:~319`). Docling page images, model caches, big PDFs | `gc.collect()`, then footprint = the worker's after-file baseline; sent to main as `("mem", id, mb)` | Over `WORKER_RECYCLE_MB` (default 6000) or suspect across 5 files: the worker sends `("recycle", id, reason)` and exits cleanly. The main loop starts a fresh worker. It needs no extra stop marker, because the recycled worker didn't take one |
| **Main process, after each finished document** in `_Run.on_done` (`indexer.py:151`). Per-document row buffers, Arrow tables | footprint of the main process | Suspect: WARNING |
| **Whole machine, every 5 s** in the existing `sample_memory` loop (`indexer.py:578`) | `memwatch.system_memory()`: free % and swap growth since the run started | Free % below `MEMORY_PAUSE_FREE_PCT` (default 10): set a shared `mp.Event`. Workers wait before taking their *next* file until free % is back above the threshold + 5. A worker mid-file always finishes it. This is back-pressure instead of swapping. Logged once per pause, with its duration |
| **Every 25 files** | one INFO line: embedder / workers / main MB, free %, swap | Gives a progress trail in the log |
| **End of run** (`_Run.summary`, `indexer.py:223`) | `summary["memory"]["leak_checks"]`: embedder and main `report()`, worker baselines, recycles with reasons, pauses (count, seconds), swap change | Goes to the run summary, the batch ledger entry (`batches.ingest_batch` already copies `memory`), and `./rag runs` |

- **Inline mode** (`NUM_WORKERS=0`, used by tests): it only runs the embedder and main-process checks, with no pause or recycle.
- **Settings:** `LEAK_CHECK` (on), `EMBEDDER_LEAK_MB` 1500, `WORKER_LEAK_MB` 1500, `WORKER_RECYCLE_MB` 6000, `MAIN_LEAK_MB` 1000, `MEMORY_PAUSE_FREE_PCT` 10. All are documented in `05_configuration.md`.
- **Tests:**
  - `tests/test_leakwatch.py`: a flat series stays quiet; a new-shape step that's explained stays quiet; a steady creep gets flagged.
  - `test_indexer_e2e.py`, recycle: with `WORKER_RECYCLE_MB=1` every worker recycles after each file, and every file is still indexed exactly once (env vars reach the spawned workers).
  - Pause: `_Run`'s pressure check driven by a faked `system_memory` sets and clears the event.
  - The summary has the `leak_checks` section.

---

## Step 3: re-ingest the corpus into `data/lancedb_v3`
**3a. Make the batch ledger per table (`processor/pipeline/batches.py`).** Today batch `20261124-182029` shows as done in `data/processed_batches.jsonl`, so `--next` would skip it. This fixes that for anyone coming from the old pipeline.
- Each ledger entry records `"table": str(LANCEDB_PATH)` and `"schema_version"`.
- `batch_states()` / `pending_batches()` only count entries for the current table and schema. Old entries have no `table` field, so they belong to the old table, and the batch shows as pending again.
- Tests: an old ledger makes the batch pending for v3; an entry written for v3 makes it done.

**3b. The run itself**, after steps 1 and 2 are merged:
1. Check before starting:
   - `./rag model status` is ok.
   - LM Studio has no model loaded (it shows 265 MB now).
   - free memory is above 40%.
2. Run `NUM_WORKERS=3 ./rag start processor.ingest --next` in the background (`./rag runs <id>` gives its state). Monitor the ingest log for the leak warnings, recycles, pauses, failures and the every-25-files line, and tell you what happens as it goes.
3. **Expected:** 332 files, about 291 indexed as before, chunks up to the 13,874 of the first run minus the purged documents (the denylist applies). At the measured ~0.86 s per chunk that's roughly **2–3 h**, less if step 1 removes the padding.
4. Then `./rag step processor.quant-sync`. Compare files and chunks against the previous ledger entry, and run 5 `view_db.py` searches to sanity-check results.
5. The old `data/lancedb` is left in place for you to delete.

---

## Step 0: a plans folder, and `uv run pytest` at the repository root
**`docs/plans/`** (new) holds only the plans that were made **and** implemented, one file each, numbered in order. Each file is the plan as approved, with a header line saying which PR implemented it and what a later plan changed:
- `01-page-speed-benchmark.md`: the per-stage benchmark (PR #10).
- `02-qwen3-embeddings-tesseract-ocr.md`: PR #10. Note: its bge-m3 rollback was removed by plan 03.
- `03-embedding-model-setup.md`: the model locator and `./rag model` (PR #10).
- `04-fast-embed-leak-checks-reingest.md`: this plan, added in the same PR that implements it.
- `README.md`: a one-line index.

Plans that were rejected or replaced (the first bge-m3 profile version, the earlier padding/leak draft) are not included.

**Root `uv run pytest -q` failure.** The repo root has no environment of its own. So `uv run` picks a bare Python, and pytest walks into `collector/` and `processor/`, whose dependencies (pandas, lancedb, ...) live in their own venvs.
- Fix 1: a root `pytest.ini` with `testpaths = tests` and `norecursedirs = collector processor ...`, so a bare `pytest` at the root runs only the root tests (`tests/`, as CI does).
- Fix 2: `./rag test`, which runs all three suites, each in its own environment, exactly like CI: processor (`uv run pytest -q` in `processor/`), collector (`collector/.venv`), root (`collector/.venv`).
- The README "Check" section says to use `./rag test`.

## Delivery
- Branch `feat/fast-embed-leak-checks`. Commits:
  1. MPS shape probe and padding setting.
  2. leakwatch and the ingest memory checks.
  3. per-table batch ledger.
  4. docs.
- No co-author line. PR with the probe results and the leak-check design.
- Merge once CI is green. If the merge command is blocked again, I'll give you the `!` command, as last time.
- The re-ingest (3b) runs after the merge, on `main`.

## Verification
1. `uv run pytest -q` + ruff (processor), plus root and collector suites and pyflakes, as CI does.
2. The probe's table shows which setting was picked, and why.
3. `RUN_SLOW=1 tests/test_page_speed.py -s`: the new embed time per page vs 4.09 s.
4. A small real ingest (30 files into a temp `LANCEDB_PATH`, `WORKER_RECYCLE_MB` low enough to force one recycle): the summary shows `leak_checks`, a recycle, no false leak warnings, and all files indexed once.
5. Full re-ingest: no unexpected failures, memory stays out of swap (or pauses show in the summary), and `./rag status` shows the v3 row count.

---

## Results (filled in as implemented)

**Step 1, padding: no speed-up, and padding stays as it is.** Probe, 2026-12-05, torch 2.12, Qwen3-Embedding-8B, 30 calls, each scenario in a fresh process (`audit_runs/perf/mps_shapes_20261205.csv`):

| Scenario | Calls | Memory | Shapes |
|---|---|---|---|
| A: no padding | stopped at 11 | 20.7 → 33.0 GB (~1.1 GB per new shape) | every call new |
| B: powers of two (kept) | 30 | flat, about 23.6 GB | 4 |
| C: 64-token steps | stopped at 27 | 20.9 → 35.0 GB | 12 |

`EMBED_FIXED_SHAPES` and `EMBED_TOKEN_BUCKET_STEP` exist; the defaults are unchanged. A first probe run was invalid: all scenarios ran in one process, so B and C inherited A's memory. That run was redone.

**Step 2, leak checks: test ingest of 30 real files** (3 workers, real 8B model, temporary table, `WORKER_RECYCLE_MB=2500` to force a recycle):
- 29 indexed, 1 skipped, 0 failed, 892 chunks, 874 s (about 0.98 s per chunk).
- **Recycle:** worker 1 was replaced at 2,520 MB after a large PDF; no file was lost.
- **Embedder:** peak 24.3 GB, flagged at +4.2 GB with 7 shapes. After the cache release it was back at 21.3 GB. It was device cache, not a leak. The check now re-measures after the release and logs "not a leak" in that case (unit-tested).
- **Main process:** flat at about 190 MB. No pauses; swap +488 MB.

**Step 3a, per-table ledger:** done and tested. The old ledger entry for batch `20261124-182029` no longer counts for `lancedb_v3`.
