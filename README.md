# rag-unified

One repo for the whole RAG pipeline: **collect** NSE/BSE delisting documents from the web, **process** them
into a LanceDB vector database, and compute the **quant** factors, with **one agent** that can run every
step and one loop that runs everything continuously.

```
collector/   web research + fetching + parsing → master CSVs, universe DB, outbox batches   (was rag-collector)
processor/   outbox batches → docling parse → chunk → Qwen3-Embedding-8B → LanceDB; quant stage          (was rag-processor)
unified/     step registry, `./rag` CLI, background step runs, the continuous scheduler
agent/       the one agent: tool guard, shell-free runner, OS sandbox, session runner
prompts/ .cline/ skills/ soul.md   what the agent reads
```

The two halves keep their own Python environments (the collector is light; the processor needs
docling/torch/Qwen3-Embedding-8B) and talk only through files: the collector writes immutable batches to
`collector/data/export/`, the processor reads them. See [ARCHITECTURE.md](ARCHITECTURE.md); what was checked
and what is still open: [AUDIT.md](AUDIT.md).

## Install

```bash
(cd collector && ./install.sh)                 # collector venv, SearXNG, Cline (see collector/README.md)
(cd processor && uv sync)                      # processor venv (see processor/README.md)
./rag model status                             # the embedding model: downloaded separately, see below
./rag doctor                                   # checks both environments, the model and the services
```

### Embedding model (download separately)

The processor embeds with [Qwen/Qwen3-Embedding-8B](https://huggingface.co/Qwen/Qwen3-Embedding-8B)
(4096-dim vectors). It is not in this repository: it is about **16 GB on disk** and uses **15–20 GB of RAM**
while ingesting. Get it once, whichever way suits you:

```bash
./rag model download                  # into the Hugging Face cache (resumable: run it again if it stops)
./rag model download --to ~/models/qwen3-embedding-8b   # or into a folder you choose (saved for you)
./rag model locate                    # already have it somewhere? lists every copy found on this machine
./rag model use /path/to/Qwen3-Embedding-8B             # point the pipeline at a folder you already have
./rag model status                    # where the pipeline will load it from, or exactly what is missing
```

`./rag model use` checks the folder (config, tokenizer, every weight file, that it really is the 8B model) and
saves the path as `EMBEDDING_MODEL_PATH` in `processor/.env` (not committed). You can also write that line
yourself. Without a path, the pipeline uses the copy in the Hugging Face cache (`HF_HOME` / `HF_HUB_CACHE`), and
a first ingest with neither downloads it there.

**Coming from the earlier bge-m3 pipeline:** get the model as above, then run one ingest. Vectors now go to
`processor/data/lancedb_v3`; the old `processor/data/lancedb` table (1024-dim) is no longer read and can be
deleted once the new one is built.

Services the agent needs: LM Studio on `localhost:1234` with a model loaded, SearXNG on `localhost:8082`.

Tested hardware: runs end to end on Apple Silicon, an **M4 Pro with 48 GB** and an **M5 Max with 128 GB**
unified memory. On 48 GB, keep the processor at its default `MAX_WORKERS=4` and unload the agent's LLM in
LM Studio before a large ingest (the Qwen3-Embedding-8B embedder alone uses about 15–20 GB, each docling worker 1–12 GB on big PDFs; on
48 GB, `NUM_WORKERS=3` for a big ingest leaves room).

**Smaller Macs.** `cd processor && uv run python -m tools.machine_check` measures this Mac (parse speed, and the
embedder at fp16, 8-bit and 4-bit through MLX) and prints which settings fit its memory and how long the reference
batch would take; add `--as m2-16gb` to see another Mac's figures scaled from this one. On 16 GB only the 4-bit
embedder fits, with one worker:

```bash
# processor/.env for a 16 GB Mac
EMBED_BACKEND=mlx
EMBED_QUANT=4bit
NUM_WORKERS=1
PDF_WINDOW_PAGES=20
WORKER_RECYCLE_MB=3500
```

A 1/5 dummy run under that profile (`uv run python -m tools.sim_ingest --as m2-16gb`) peaked at 12.4 GB, over the
10.5 GB budget for about a minute on one heavy PDF. A full batch is estimated at about 3.7 hours on a base M2
(about 2 hours on the M4 Pro today). 4-bit vectors differ slightly from fp16 ones (cosine 0.97), so a 16 GB Mac
builds its own table. See `docs/plans/05-16gb-macs-mlx-embedder.md`.

## Run

Everything goes through `./rag`. Every step prints one JSON result and exits 0 (ok/noop/partial),
1 (failed), 2 (blocked) or 75 (retry later).

```bash
./rag status                         # both halves: records, docket, outbox, ledger, LanceDB, quant, runs
./rag steps                          # every step, which repo it runs in, who may run it
./rag step collector.status          # one step in the foreground
./rag step processor.ingest --next   # ingest the oldest waiting batch
./rag start processor.quant-sync     # a step in the background; ./rag runs shows the result
./rag loop                           # continuous: collect → universe-sync → export ║ ingest → quant
./rag loop --mode deterministic --max-queries 10   # same, without the LLM (follows the query plan)
./rag agent                          # one agent session on its own (what `./rag loop` runs each cycle)
```

Stop the loop with Ctrl-C, SIGTERM or `touch logs/STOP`; the running step finishes first.

### First run, step by step (checked 2026-11-25 on an M4 Pro 48 GB)

```bash
./rag doctor                                   # environments, LM Studio, SearXNG, sandbox: all must say ok
./rag collect --dry-run                        # scope_target, pending queries per phase, docket backlog; nothing runs
./rag loop --once                              # one agent cycle: collect → universe-sync → export → ingest → quant
./rag status                                   # records, chunks, ledger (out-of-scope files, memory notes)
```

`./rag loop --once` in agent mode loads the LLM in LM Studio (about 23 GB). On a 48 GB Mac, unload it before a
big ingest (`lms unload --all`); `./rag step processor.health` reports how many parse workers fit.

### Delisted, listed or both

What is collected is set by `scope.target` in `collector/config/query_plan.json` (default `delisted`). Every
phase of the query plan has a `scope` (`delisted` or `listed`); only the phases the target covers are searched.

| `scope.target` | searched | reaches the vector DB | delisting records (master CSV) |
|---|---|---|---|
| `delisted` | historical focus + the delisting phases | documents with a delisting signal; IPO offer documents rejected | yes |
| `listed` | the `listed` and `listed_added` phases | every fetched document except site pages and procedures, offer documents included | none from these documents |
| `both` | everything, delisted and listed queries alternating | both of the above | from delisting documents only |

```bash
# permanently: edit collector/config/query_plan.json → "scope": {"target": "both"}
RAG_SCOPE_TARGET=both ./rag loop --once                     # one run only, without editing the config
RAG_SCOPE_TARGET=listed ./rag collect --dry-run             # see what a listed run would search
./rag add_queries --scope listed --year-tag 2025 --query "site:bseindia.com \"Acme Ltd\" annual report"
./rag collect --phase listed --max-queries 8                # only the listed queries, now
```

The `listed` phase ships with starter queries (NSE/BSE annual reports, results, board-meeting outcomes,
shareholding patterns, offer documents, the list of traded securities); add company-specific ones with
`--scope listed`. Everything lands in one LanceDB table (`documents`): filter by `doc_type`, `symbol` / `isin`
and `metadata_json.collector_relevance` (`corpus_listed:*` / `corpus_both:*` for listed-scope documents), and
join company status from the universe DB (`nse_entities.listing_status`). Each batch's manifest records its
`scope_target`; the processor skips IPO offer documents only in `delisted` batches.

## Check

```bash
./rag test                           # every test suite, each in its own environment (as CI runs them)
scripts/check.sh --offline           # both test suites, the data audit, guard + prompt tests, a smoke run
```

`uv run pytest` at the repository root runs only the root tests (`tests/`, see `pytest.ini`): the collector and
the processor have their own environments, so run their suites with `./rag test` or from their folders.
Model-backed tests (docling OCR, the real embedding model, the per-page benchmark) need `RUN_SLOW=1`.

Design plans that were approved and implemented are kept in [docs/plans/](docs/plans/README.md).

## License

GNU Affero General Public License v3.0; see [LICENSE](LICENSE).
