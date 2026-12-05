# Plan 02: Qwen3-Embedding-8B embeddings and tesseract OCR in the processor

> **Status:** implemented in PR #10 (commit `6fbb84c`), 2026-12-05.
> **Changed since:** plan 03 dropped bge-m3 entirely. The rollback path to the old `data/lancedb` table described here no longer exists. Plan 04 changed the default MPS padding.

## Context
The 2026-12-05 per-page benchmark (plan 01) found that docling's RapidOCR was slow and lost text: 7.9 s per scanned page, with only 18% of words read correctly and whole paragraphs dropped. Tesseract on the same page took 1.0 s and read 100% of words. Separately, the user wanted a stronger embedding model with more dimensions than bge-m3 (1024).

Decisions: **Qwen3-Embedding-8B** (4096 dims), run **inside the processor** in fp16 on MPS. **Tesseract** for OCR through docling's built-in `TesseractCliOcrOptions`. Order of work: OCR, then the embedder, then one full re-ingest into a new table (that re-ingest is done in plan 04).

## 1. OCR: RapidOCR → tesseract (`processor/pipeline/parser.py`, `processor/config/settings.py`)
- New settings `OCR_ENGINE` (tesseract | rapidocr) and `OCR_LANGS` (`eng`; `eng+hin+mar` once `tesseract-lang` is installed).
- `Parser._converter` uses `TesseractCliOcrOptions(lang=…, force_full_page_ocr=True)` by default. That's safe because only page ranges already found to have little text are OCRed, and `_ocr_pages` keeps the OCR output only if it holds more text than the original parse.
- If tesseract isn't installed, it logs a warning and falls back to RapidOCR instead of failing the ingest (`parser.ocr_engine()`).
- Tests check that the converter uses tesseract by default and RapidOCR when asked, and that the fallback works. The scanned-page benchmark requires word recall ≥ 0.9.

## 2. Embedder: bge-m3 → Qwen/Qwen3-Embedding-8B
- **Settings:** `EMBEDDING_MODEL` defaults to `Qwen/Qwen3-Embedding-8B`. `EMBEDDING_DIM` is 4096 (env-overridable). `EMBED_QUERY_PROMPT=query` (an instruction for queries only; documents get none). `EMBED_FP16` is on for mps and cuda, because 8B in fp32 is about 32 GB. `MPS_MAX_BATCH_SIZE` 8. `SCHEMA_VERSION` 3, `PIPELINE_VERSION` 0.2.0. New table at `data/lancedb_v3`.
- **`pipeline/embedder.py`:**
  - loads with fp16 `torch_dtype` and left padding.
  - a new `encode_query()` adds the model's query prompt.
  - **the fixed-shape padding was fixed** to pad on the tokenizer's side. Qwen3 uses last-token pooling, so padding on the right would have silently corrupted its vectors.
- **Callers and tests:** `view_db.py` uses `encode_query`. The test stubs and asserts follow `EMBEDDING_DIM` instead of a hard-coded 1024.

## Verification (done)
- Fast suite passed (156 tests at the time). Slow suite, 20 tests with the real model.
- Benchmark after the switch: scanned-page OCR went from 7.87 s to 3.23 s and words read correctly from 18% to 97%. Embedding a text page went from 0.32 s to 4.09 s, since Qwen3-8B has 13× the parameters (both models run at about 1.5 TFLOPS on MPS).
