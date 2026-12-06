"""
Standard benchmark documents, built from the seeded page text in scripts/bench_pages.py (repo root): a text PDF
page (reportlab) and the same page as a scanned, image-only PDF (rendered at SCAN_DPI). Shared by
tests/test_page_speed.py and tools/machine_check.py, so every machine is measured on identical pages.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO / "scripts"))
import bench_pages  # noqa: E402

SCAN_DPI = 200


def page_spec(i: int):
    return bench_pages.page_spec(i)


def text_pdf(spec, path: Path) -> Path:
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


def scanned_pdf(text_pdf: Path, path: Path) -> Path:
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
