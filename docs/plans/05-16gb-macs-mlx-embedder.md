# Plan 05: Can the pipeline run on a 16 GB M2? MLX embedder, machine check, 16 GB dummy run

> **Status:** Part A and the MLX backend implemented on branch `feat/m2-16gb-check`, 2026-12-06. Part B (OCR
> engines: tesseract vs PaddleOCR models vs Apple Vision) is approved but not started. Not yet done from Part C:
> `VectorStore` refusing to mix embedding variants in one table (the stored `embedding_model` already names it).

## Question
Can someone with a base M2 MacBook (16 GB) run the pipeline, and how long would an ingest take?

## What was built
- **MLX embedder** (`processor/pipeline/mlx_embed.py`, `EMBED_BACKEND=mlx`). Runs the same downloaded Qwen3-Embedding-8B
  weights natively on Apple silicon. With `EMBED_QUANT=8bit|4bit` it quantizes them in memory, so there's no new download.
  Quantized vectors are stored as `Qwen/Qwen3-Embedding-8B@mlx-q4` (or `-q8`).
- **Machine check** (`processor/tools/machine_check.py`). A repeatable check of what a Mac can handle:
  - It measures parse speed (text and OCR pages) and the embedder at each precision. Each measurement runs in its own process, and its peak memory is recorded.
  - It prints what fits this Mac's memory and the predicted time for the reference batch.
  - `--as <preset>` scales the result to another Mac: CPU by single-core score, GPU by TFLOPS.
- **Dummy ingest** (`processor/tools/sim_ingest.py`). Ingests a stratified 1/5 sample of a real batch under a smaller Mac's limits:
  - The limits are workers, window size, worker recycling, and MLX memory capped at 0.67 × RAM.
  - The sample goes into a temporary table, so the real table and ledger aren't touched.
  - It samples memory every 0.5 s and estimates the target Mac's time.

## Embedder measurements (M4 Pro, 30 corpus-length texts)
| Variant | Memory | s / chunk | Cosine to stored fp16 | Top-10 overlap |
|---|---|---|---|---|
| torch fp16 (old default) | 18.9 GB | 0.89 | 1.0000 | 100% |
| MLX fp16 | 16.3 GB | 0.60 | 1.0000 | 100% |
| MLX 8-bit | 9.7 GB | 0.68 | 0.9998 | 99% |
| MLX 4-bit | 6.7 GB | 0.66 | 0.97 | 88% |

## Dummy run, 1/5 size, M2 16 GB profile (2026-12-06)
Profile: MLX 4-bit, 1 worker, 20-page windows, worker recycled above 3.5 GB, MLX capped at 10.7 GB.
Sample: 68 files (60 indexed, 0 failed), 426 PDF pages, 35 OCR pages, 1,888 chunks, 598k tokens.

| | Measured on M4 Pro | Estimated on base M2 |
|---|---|---|
| This sample | 24.7 min (parse 7.2 CPU-min, embed 22.6 min) | about 70 min |
| Full reference batch (329 files, 1.9M tokens) | 115 min (torch fp16, 4 workers) | about 223 min (parse 59, embed 204) |

Memory (measured, not scaled):
- **Embedder:** 5.8 GB, steady (growth 14 MB).
- **Parse worker:** up to 6.0 GB.
- **Pipeline peak:** 12.4 GB against a 10.5 GB budget (16 GB less about 5 GB for macOS, less the main process). It was over for 54 s, on one heavy PDF. Everything else stayed within 7–10 GB.
- **What that means on a real 16 GB Mac:** memory compression and some swap for about a minute, not a crash. The machine check now plans for a 6.0 GB worker peak with 20-page windows; it used to assume 3.5 GB.

How accurate the time estimate is:
- Memory is measured. Time is scaled from the M4 Pro: CPU work × 1.47, GPU work × 2.82.
- A fanless MacBook Air throttles on long runs, so take about 3.7 h as a lower bound.
- The machine check's prediction (benchmark-based, 4-bit) agrees within about 10%.

## Conclusions
- 16 GB works with the 4-bit embedder and one worker. fp16 and 8-bit don't fit.
- 4-bit search results differ from fp16 (88% top-10 overlap), so a 16 GB machine builds and searches its own table and can't share one built at fp16.
- On this M4 Pro, `EMBED_BACKEND=mlx` at fp16 gives identical vectors and is about 1.5× faster per chunk than torch, at 2.6 GB less memory. The predicted full batch is about 71 min against 115 min. Making it the default waits for a full-ingest verification.
