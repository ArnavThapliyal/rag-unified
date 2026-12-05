"""
Per-page, per-stage speed benchmark: one standard A4 page per run, 1 cold page + 10 warm pages, for a text
PDF and for a scanned (image-only) PDF that needs OCR. Each page goes through the same calls a worker and the
embedder make (route -> metadata -> parse [docling pass, low-text check, OCR pass] -> clean -> chunk -> embed ->
record + LanceDB add), each one timed. Model-backed and slow, so it only runs with RUN_SLOW=1:

    RUN_SLOW=1 .venv/bin/python -m pytest tests/test_page_speed.py -s

Results are printed and appended to audit_runs/perf/page_stages_<date>.csv (one row per page).
"""

import csv
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import bench_pages  # noqa: E402

pytestmark = pytest.mark.skipif(not os.environ.get("RUN_SLOW"), reason="set RUN_SLOW=1 to run model-backed tests")

CSV_PATH = REPO / "audit_runs" / "perf" / f"page_stages_{date.today():%Y%m%d}.csv"
CSV_FIELDS = ["run_at", "type", "page", "cold", "route", "metadata", "docling_pass", "low_text_check", "ocr_pass",
              "parse_other", "parse_total", "clean", "chunk", "embed", "store", "render", "tesseract", "total",
              "chunks", "tokens", "chars", "word_recall", "marker_found", "ocr_pages", "rss_mb", "device"]
STAGES = ["route", "metadata", "docling_pass", "low_text_check", "ocr_pass", "parse_other", "parse_total",
          "clean", "chunk", "embed", "store", "total"]
SCAN_DPI = 200


# ---- page builders ---------------------------------------------------------------

def _text_pdf(spec, path: Path) -> Path:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    story = [Paragraph(spec.title, styles["Heading1"])]
    for i, (head, paras) in enumerate(spec.sections):
        story.append(Paragraph(head, styles["Heading2"]))
        story += [Paragraph(p, styles["BodyText"]) for p in paras]
        if i == 0:
            grid = Table(spec.table)
            grid.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.8, colors.black),
                                      ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey)]))
            story += [Spacer(1, 8), grid, Spacer(1, 8)]
    SimpleDocTemplate(str(path), pagesize=A4).build(story)
    return path


def _scanned_pdf(text_pdf: Path, path: Path) -> Path:
    """Render the text PDF to a grayscale image and save it as an image-only PDF (no text layer)."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(text_pdf))
    try:
        page = doc[0]
        img = page.render(scale=SCAN_DPI / 72).to_pil().convert("L")
        page.close()
    finally:
        doc.close()
    img.save(path, "PDF", resolution=SCAN_DPI)
    return path


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    root = tmp_path_factory.mktemp("pages")
    out = {"text": {}, "scanned": {}}
    for i in [bench_pages.COLD_PAGE, *bench_pages.TIMED_PAGES]:
        spec = bench_pages.page_spec(i)
        (root / "text").mkdir(exist_ok=True)
        (root / "scanned").mkdir(exist_ok=True)
        text = _text_pdf(spec, root / "text" / f"page_{i:02d}.pdf")
        out["text"][i] = (spec, text)
        out["scanned"][i] = (spec, _scanned_pdf(text, root / "scanned" / f"page_{i:02d}.pdf"))
    out["root"] = root
    return out


# ---- staged run ----------------------------------------------------------------

def _rss_mb() -> float:
    try:
        import psutil

        return psutil.Process().memory_info().rss / 2**20
    except ImportError:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20  # bytes on macOS


def _instrument(parser, t: dict) -> None:
    """Time the parser's internal passes by wrapping them on this instance; Parser.parse runs unchanged."""
    convert, low, ocr = parser._convert_windows, parser._low_text_pages, parser._ocr_pages

    def timed_convert(path, total, use_ocr, ranges=None):
        s = time.perf_counter()
        try:
            return convert(path, total, use_ocr=use_ocr, ranges=ranges)
        finally:
            if not use_ocr:
                t["docling_pass"] += time.perf_counter() - s

    def timed_low(blocks, page_count):
        s = time.perf_counter()
        try:
            return low(blocks, page_count)
        finally:
            t["low_text_check"] += time.perf_counter() - s

    def timed_ocr(path, blocks, low_pages, warnings):
        s = time.perf_counter()
        try:
            return ocr(path, blocks, low_pages, warnings)
        finally:
            t["ocr_pass"] += time.perf_counter() - s

    parser._convert_windows, parser._low_text_pages, parser._ocr_pages = timed_convert, timed_low, timed_ocr


class Runner:
    """One page through route -> metadata -> parse -> clean -> chunk -> embed -> store, every stage timed.
    Built lazily on the cold page, so model loading lands in that page's parse / chunk / embed times."""

    def __init__(self, root: Path, store_dir: Path, scratch: Path):
        self.root, self.store_dir, self.scratch = root, store_dir, scratch
        self.parser = self.embedder = self.size_fn = self.store = self.resolver = None
        self.t: dict = {}

    def close(self) -> None:
        """Drop the models and release device memory, so the next test's cold load never holds a second copy
        of the embedding model (two 8B copies pushed a 48 GB Mac into swap)."""
        import gc

        self.parser = self.embedder = self.store = None
        gc.collect()
        try:
            import torch

            if torch.backends.mps.is_available():
                torch.mps.empty_cache()
        except Exception:
            pass

    def run(self, pdf: Path) -> tuple:
        from config.settings import EMBEDDING_MODEL, PIPELINE_VERSION
        from pipeline.chunker import chunk_document, token_counter
        from pipeline.cleaner import clean_blocks
        from pipeline.metadata import MetadataResolver, build_source_document
        from pipeline.schema import build_record
        from pipeline.type_router import open_routed
        from pipeline.vector_store import VectorStore

        t = self.t = {s: 0.0 for s in STAGES}
        start = time.perf_counter()

        s = time.perf_counter()
        with open_routed(pdf, self.scratch) as items:
            t["route"] = time.perf_counter() - s
            assert len(items) == 1 and items[0].source_type == "pdf"
            item = items[0]

            s = time.perf_counter()
            if self.resolver is None:
                self.resolver = MetadataResolver(self.root)
            doc = build_source_document(item, self.resolver)
            t["metadata"] = time.perf_counter() - s

            s = time.perf_counter()
            if self.parser is None:
                from pipeline.parser import Parser

                self.parser = Parser()
            _instrument(self.parser, t)
            result = self.parser.parse(item.path)
            t["parse_total"] = time.perf_counter() - s
            t["parse_other"] = max(0.0, t["parse_total"] - t["docling_pass"] - t["low_text_check"] - t["ocr_pass"])

        s = time.perf_counter()
        blocks, _removed = clean_blocks(result.blocks, result.page_count)
        t["clean"] = time.perf_counter() - s

        s = time.perf_counter()
        if self.size_fn is None:
            self.size_fn = token_counter()
        chunks = chunk_document(blocks, size_fn=self.size_fn)
        t["chunk"] = time.perf_counter() - s

        s = time.perf_counter()
        if self.embedder is None:
            from pipeline.embedder import Embedder

            self.embedder = Embedder()
        vectors = self.embedder.encode([c.text for c in chunks])
        t["embed"] = time.perf_counter() - s

        s = time.perf_counter()
        if self.store is None:
            self.store = VectorStore(self.store_dir, "page_speed").open_or_create()
        now = datetime.now(timezone.utc).isoformat()
        records = [build_record(doc, c, v, ingested_at=now, ingest_run_id="page-speed",
                                embedding_model=EMBEDDING_MODEL, pipeline_version=PIPELINE_VERSION)
                   for c, v in zip(chunks, vectors)]
        written = self.store.add(records)
        t["store"] = time.perf_counter() - s
        t["total"] = time.perf_counter() - start

        text = re.sub(r"\s+", " ", " ".join(b.content for b in blocks))
        info = {"chunks": len(chunks), "tokens": sum(self.size_fn(c.text) for c in chunks), "chars": len(text),
                "ocr_pages": result.ocr_pages, "rss_mb": round(_rss_mb()), "device": self.embedder.device,
                "written": written, "page_count": result.page_count}
        return dict(t), info, text


def _write_csv(kind: str, rows: list) -> None:
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = not CSV_PATH.exists()
    run_at = datetime.now().isoformat(timespec="seconds")
    with CSV_PATH.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        for page, cold, t, info in rows:
            w.writerow({"run_at": run_at, "type": kind, "page": page, "cold": int(cold),
                        **{k: round(v, 4) for k, v in t.items()}, **info})


def _bench(kind: str, pages, tmp_path, expect_ocr: int) -> None:
    root = pages["root"] / kind
    runner = Runner(root, tmp_path / "lancedb", tmp_path / "scratch")
    (tmp_path / "scratch").mkdir()
    rows = []
    try:
        for i in [bench_pages.COLD_PAGE, *bench_pages.TIMED_PAGES]:
            spec, pdf = pages[kind][i]
            rows.append(_check_page(kind, i, spec, *runner.run(pdf), expect_ocr))
    finally:
        runner.close()
    _report(kind, rows)


def _check_page(kind, i, spec, t, info, text, expect_ocr) -> tuple:
    assert info["page_count"] == 1, f"page {i}: {info['page_count']} pages"
    assert info["ocr_pages"] == expect_ocr, f"page {i}: ocr_pages={info['ocr_pages']}"
    assert info["chunks"] >= 1 and info["written"] == info["chunks"]
    info["marker_found"] = int(bench_pages.marker_found(spec, text))
    assert info["marker_found"], f"page {i}: marker {spec.marker!r} not found"
    info["word_recall"] = round(bench_pages.word_recall(spec, text), 3)
    assert info["word_recall"] >= 0.9, f"page {i}: only {info['word_recall']:.0%} of words read correctly"
    return (i, i == bench_pages.COLD_PAGE, t, info)


def _report(kind: str, rows: list) -> None:
    cold = rows[0][2]
    warm = [r[2] for r in rows[1:]]
    print(bench_pages.stage_table(f"{kind} PDF, one page per run", cold, warm, STAGES))
    infos = [r[3] for r in rows[1:]]
    print(f"per page: {bench_pages.summarise([x['chunks'] for x in infos])['mean']:.1f} chunks, "
          f"{bench_pages.summarise([x['tokens'] for x in infos])['mean']:.0f} tokens, "
          f"{bench_pages.summarise([x['chars'] for x in infos])['mean']:.0f} chars, "
          f"word recall {bench_pages.summarise([x['word_recall'] for x in infos])['mean']:.1%} "
          f"(min {min(x['word_recall'] for x in infos):.1%}), marker found on "
          f"{sum(x['marker_found'] for x in infos)}/{len(infos)}; embed device "
          f"{infos[0]['device']}; RSS after cold {rows[0][3]['rss_mb']} MB, after last {infos[-1]['rss_mb']} MB")
    _write_csv(kind, rows)


def test_text_page_stages(pages, tmp_path):
    _bench("text", pages, tmp_path, expect_ocr=0)


def test_ocr_page_stages(pages, tmp_path):
    _bench("scanned", pages, tmp_path, expect_ocr=1)
