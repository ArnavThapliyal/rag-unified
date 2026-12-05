# Plan 03: Qwen3-Embedding-8B only, downloaded separately and easy to point at

> **Status:** implemented in PR #10 (commit `e859c69`), 2026-12-05.
> **Files:** `processor/pipeline/model_locator.py`, `processor/tests/test_model_locator.py`, `processor/config/settings.py` (`processor/.env` loading, `EMBEDDING_MODEL_PATH`), `unified/__main__.py` (`./rag model`), README and processor docs.

## Context
- **bge-m3 is dropped.** The project builds on Qwen3-Embedding-8B only, with no bge-m3 profile and no rollback path.
- **The 14 GB model can't go in the repository,** so people download it themselves. Setup must be easy: the pipeline finds a copy already on disk, or the user gives the folder.
- **Users of the earlier pipeline** are told plainly in the README to re-ingest into the new table. The old `data/lancedb` is ignored.

## 1. Where the model comes from
- New `EMBEDDING_MODEL_PATH`: a local folder anywhere on disk. Records keep the model *name*, never the local path.
- **Resolution order** (`model_locator.resolve()`):
  1. `EMBEDDING_MODEL_PATH`.
  2. the Hugging Face cache (`HF_HOME` / `HF_HUB_CACHE`).
  3. otherwise "missing", with exact commands to fix it. An ingest without the model still downloads it into the cache, as before.
- **Path validation:** `config.json` says `model_type` qwen3 and hidden size 4096; `tokenizer.json` and `modules.json` are present; every weight shard in the index exists. Errors name exactly what's wrong.
- `processor/.env` (gitignored) is read by `settings.py`. Real environment variables take precedence.
- The embedder and the chunk tokenizer load from the resolved folder. The ingest's offline check counts a local copy as cached.

## 2. `./rag model` commands
- `status`: where the model is, or what's missing.
- `locate`: searches the HF cache, `processor/models/`, `~/models`, `~/Downloads` and `~/.cache`; notes that GGUF files can't be used.
- `use <folder>`: validates the folder and saves `EMBEDDING_MODEL_PATH` in `processor/.env`. Accepts the model folder or an HF cache repo folder.
- `download [--to <folder>]`: resumable, over plain HTTPS, because the Xet transfer stalled twice.
- `./rag doctor` reports through the locator.

## 3. Tests
15 tests in `test_model_locator.py`:
- resolution order.
- validation failures (missing tokenizer, missing modules.json, missing shard, wrong model_type, wrong size, parent folder).
- `.env` parsing with env precedence.
- `use` keeps other settings and refuses a wrong folder.
- `locate` finds copies in the cache and in folders.
- the token counter reads a local tokenizer.

## 4. Docs
"Embedding model (download separately)" in the README and the processor README; `05_configuration.md`; the first-run step in HANDOFF; the bge-m3 leftovers removed from code and docs (AUDIT.md's historical records stay as written).

## Verification (done)
- Processor 171, collector 379 and root 282 tests passed; CI green.
- `status` / `locate` found the cached model.
- An empty cache reported "MISSING" with the fix commands.
- `use` was tried against a temporary settings file and saved the path correctly.
- A wrong folder was rejected with a clear reason.
