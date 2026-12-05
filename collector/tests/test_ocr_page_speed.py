"""
Per-page speed of the collector's tesseract OCR (scripts/ocr.py): 1 cold page + 10 warm pages, one scanned
standard A4 page per run, with the same words as the processor benchmark (scripts/bench_pages.py at the repo
root). Stages: open, render + PNG save, tesseract. Only runs with RUN_SLOW=1 and tesseract installed:

    RUN_SLOW=1 .venv/bin/python -m pytest tests/test_ocr_page_speed.py -s

In production this text goes to parse_nse_records, not to the processor's clean / chunk / embed stages.
Rows are appended to audit_runs/perf/page_stages_<date>.csv as type collector_ocr.
"""
import csv
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pytest

import ocr

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import bench_pages  # noqa: E402

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_SLOW"), reason="set RUN_SLOW=1 to run the OCR speed benchmark"),
    pytest.mark.skipif(not ocr.available(), reason="tesseract is not installed"),
]

CSV_PATH = REPO / "audit_runs" / "perf" / f"page_stages_{date.today():%Y%m%d}.csv"
CSV_FIELDS = ["run_at", "type", "page", "cold", "route", "metadata", "docling_pass", "low_text_check", "ocr_pass",
              "parse_other", "parse_total", "clean", "chunk", "embed", "store", "render", "tesseract", "total",
              "chunks", "tokens", "chars", "word_recall", "marker_found", "ocr_pages", "rss_mb", "device"]
STAGES = ["render", "tesseract", "total"]
DPI = 200
A4 = (int(8.27 * DPI), int(11.69 * DPI))


def _font(size: int):
    from PIL import ImageFont

    for path in ("/System/Library/Fonts/Helvetica.ttc", "/Library/Fonts/Arial.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _scanned_pdf(spec, path: Path) -> Path:
    """Draw the page's text on a white A4 image (about 10 pt body text at 200 DPI) and save it image-only."""
    from PIL import Image, ImageDraw

    img = Image.new("L", A4, 255)
    draw = ImageDraw.Draw(img)
    body, head, title = _font(28), _font(34), _font(42)
    x, y, width = 140, 160, A4[0] - 280
    headings = {spec.title} | {h for h, _ in spec.sections}
    for line in spec.lines():
        font = title if line == spec.title else head if line in headings else body
        if not line:
            y += 18
            continue
        words, cur = line.split(" "), ""
        for w in words:
            trial = f"{cur} {w}".strip()
            if draw.textlength(trial, font=font) > width and cur:
                draw.text((x, y), cur, fill=0, font=font)
                y += int(font.size * 1.35)
                cur = w
            else:
                cur = trial
        draw.text((x, y), cur, fill=0, font=font)
        y += int(font.size * 1.35)
    assert y < A4[1] - 100, "page text overflowed one A4 page"
    img.save(path, "PDF", resolution=DPI)
    return path


def _rss_mb() -> int:
    import resource

    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20)  # bytes on macOS


def test_collector_ocr_page_stages(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "OCR_DIR", tmp_path / "ocr_cache")  # no cache hits, nothing written to data/

    t = {"tesseract": 0.0}
    real_run = ocr.subprocess.run

    def timed_run(*args, **kwargs):
        s = time.perf_counter()
        try:
            return real_run(*args, **kwargs)
        finally:
            t["tesseract"] += time.perf_counter() - s

    monkeypatch.setattr(ocr.subprocess, "run", timed_run)

    rows = []
    for i in [bench_pages.COLD_PAGE, *bench_pages.TIMED_PAGES]:
        spec = bench_pages.page_spec(i)
        pdf = _scanned_pdf(spec, tmp_path / f"page_{i:02d}.pdf")
        t["tesseract"] = 0.0
        s = time.perf_counter()
        text, errors = ocr.ocr_pdf_detail(pdf)
        total = time.perf_counter() - s
        assert not errors, errors
        assert bench_pages.marker_found(spec, text), f"page {i}: marker {spec.marker!r} not found"
        timings = {"render": total - t["tesseract"], "tesseract": t["tesseract"], "total": total}
        info = {"chars": len(" ".join(text.split())), "word_recall": round(bench_pages.word_recall(spec, text), 3),
                "marker_found": 1, "ocr_pages": 1, "rss_mb": _rss_mb(), "device": "cpu"}
        rows.append((i, i == bench_pages.COLD_PAGE, timings, info))

    print(bench_pages.stage_table("collector tesseract OCR (scripts/ocr.py), one page per run",
                                  rows[0][2], [r[2] for r in rows[1:]], STAGES))
    infos = [r[3] for r in rows[1:]]
    print(f"per page: {bench_pages.summarise([x['chars'] for x in infos])['mean']:.0f} chars, word recall "
          f"{bench_pages.summarise([x['word_recall'] for x in infos])['mean']:.1%} "
          f"(render = open + {ocr.DPI} DPI render + PNG save; tesseract --psm 6, eng)")

    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = not CSV_PATH.exists()
    run_at = datetime.now().isoformat(timespec="seconds")
    with CSV_PATH.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        for page, cold, timings, info in rows:
            w.writerow({"run_at": run_at, "type": "collector_ocr", "page": page, "cold": int(cold),
                        **{k: round(v, 4) for k, v in timings.items()}, **info})
