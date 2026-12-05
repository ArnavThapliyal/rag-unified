# Plan 01: Per-page, per-stage speed benchmark (text vs docling OCR vs collector OCR)

> **Status:** implemented in PR #10 (commit `8f082ad`), 2026-12-05.
> **Files:** `scripts/bench_pages.py`, `processor/tests/test_page_speed.py`, `collector/tests/test_ocr_page_speed.py`.
> **Changed since:** none. The scanned-page check became strict (word recall ≥ 0.9) after plan 02 switched OCR to tesseract.

## Context
The per-page figures we had were whole-batch averages: 1.6 s per text page, 5.5 s per docling OCR page and 2–4 s per collector tesseract page. The goal was a direct measurement: 10 separate one-page runs for each of the 3 page types, with **every stage timed**, not just a total. Stages: route, metadata, parse, OCR, clean, chunk, embed, store write. Decisions: synthetic pages, and the cold first page reported separately from the 10 warm pages.

## Test pages (shared, deterministic)
- `scripts/bench_pages.py` (repo root, standard library only): `page_spec(i)` returns the seeded text for page i (0–10). Each page has a Heading1, two Heading2s, about 400 words of filing-style body, a 4×3 table, and a unique marker (`Revenue 45NN crore`) used to check accuracy.
- The processor side (reportlab is a dev dependency) builds the **text PDF**. The **scanned PDF** is that PDF rendered with pypdfium2 at 200 DPI, grayscale, and saved with PIL as an image-only PDF. Page 0 is the cold page; pages 1–10 are timed.
- The collector side draws the same text with PIL to make its scanned PDFs, since reportlab may be missing in that venv.

## 1. `processor/tests/test_page_speed.py` (new, gated by `RUN_SLOW=1`)
Each page goes through the same functions the worker uses, in the same order, with each one timed with `time.perf_counter`:

| Stage | Call (existing code) |
|---|---|
| route | `open_routed(path, scratch)` (`pipeline/type_router.py`) |
| metadata | `build_source_document(item, resolver)` (as in `pipeline/worker.py:_process_item`) |
| parse: docling pass | `Parser._convert_windows(..., use_ocr=False)`, timed by a wrapper on the instance |
| parse: low-text check | `Parser._low_text_pages` |
| parse: OCR pass | `Parser._ocr_pages`; 0 for text pages |
| clean | `clean_blocks(blocks, page_count)` (`pipeline/cleaner.py`) |
| chunk | `chunk_document(blocks, size_fn=token_counter())` (`pipeline/chunker.py`) |
| embed | `Embedder().encode([c.text ...])` (`pipeline/embedder.py`, real model, default device) |
| record + store | `build_record(...)` (`pipeline/schema.py`) + `VectorStore(tmp_path).open_or_create().add(...)` |

- The timers wrap methods on the instance only. `Parser.parse` itself runs unchanged, so the code path stays the real one.
- Each page also records chunk count, tokens, chars extracted, `ocr_pages`, word recall, and process memory.
- **Cold page:** a fresh `Parser()` and `Embedder()`, so model loading counts inside parse and embed. **Warm pages 1–10** reuse them. Each test frees its models at the end, so two copies of the embedding model never sit in memory together.
- Output: a printed table per type (stage × cold / median / min / max / mean), plus a CSV with one row per page at `audit_runs/perf/page_stages_<date>.csv`.

## 2. `collector/tests/test_ocr_page_speed.py` (new, `RUN_SLOW=1`, skipped unless tesseract is installed)
- `monkeypatch.setattr(ocr, "OCR_DIR", tmp_path)`, so the OCR cache can't serve an earlier result and nothing is written to `collector/data`.
- Stages are timed by wrapping `ocr.subprocess.run`: tesseract time, then render + PNG save as the remainder, then the total.
- Rows go to the same CSV as type `collector_ocr`. In production, collector OCR text goes to `parse_nse_records`, not to embedding.

## Run
```
cd processor && RUN_SLOW=1 .venv/bin/python -m pytest tests/test_page_speed.py -s
cd collector && RUN_SLOW=1 .venv/bin/python -m pytest tests/test_ocr_page_speed.py -s
```

## First results (2026-12-05, M4 Pro 48 GB, median of 10 warm pages)
| | text page | scanned, docling RapidOCR | scanned, collector tesseract |
|---|---|---|---|
| total | 0.79 s | 8.50 s | 1.06 s |
| words read correctly | 100% | 18% | 100% |
