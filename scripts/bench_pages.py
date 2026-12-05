"""Deterministic one-page test content for the per-page speed benchmarks (standard library only).

Used by processor/tests/test_page_speed.py and collector/tests/test_ocr_page_speed.py so both measure pages
carrying the same words. Page 0 is the cold (model-loading) page; pages 1-10 are the timed ones.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import List

COLD_PAGE = 0
TIMED_PAGES = list(range(1, 11))

_SUBJECTS = ["The company", "The board of directors", "Management", "The audit committee", "The group",
             "The registrar", "The promoter group", "The exchange", "The statutory auditor", "The subsidiary"]
_VERBS = ["reported", "approved", "reviewed", "disclosed", "noted", "recorded", "confirmed", "recommended"]
_OBJECTS = ["a steady increase in consolidated revenue", "the delisting offer for the equity shares",
            "the related party transactions for the year", "the outstanding trade receivables",
            "the revised capital expenditure plan", "the dividend distribution policy",
            "the impairment of goodwill in the services segment", "the settlement of pending litigation",
            "the working capital facilities from its bankers", "the scheme of arrangement"]
_TAILS = ["during the financial year under review", "subject to the approval of the shareholders",
          "in accordance with the listing regulations", "as set out in the annexure to this report",
          "after considering the recommendations of the committee", "for the quarter ended thirty first March"]
_HEADINGS = ["Directors Report", "Management Discussion and Analysis", "Notice of Delisting",
             "Corporate Governance Report", "Financial Highlights", "Risk Factors", "Statement of Affairs",
             "Report on Related Party Transactions", "Offer Letter Summary", "Auditors Observations",
             "Shareholding Pattern"]
_SUBHEADS = ["Overview", "Operations", "Outlook", "Liquidity", "Segment Results", "Compliance", "Capital Structure"]


@dataclass
class PageSpec:
    index: int
    title: str
    marker: str                 # unique per page; asserted after parsing / OCR
    sections: List[tuple]       # (subheading, [paragraph, ...])
    table: List[List[str]]      # header + 3 rows

    def lines(self) -> List[str]:
        """Plain text in reading order (for drawing an image page)."""
        out = [self.title, ""]
        for i, (head, paras) in enumerate(self.sections):
            out += [head, *paras, ""]
            if i == 0:
                out += ["  ".join(row) for row in self.table] + [""]
        return out

    def words(self) -> int:
        return sum(len(line.split()) for line in self.lines())


def _sentence(rng: random.Random) -> str:
    return f"{rng.choice(_SUBJECTS)} {rng.choice(_VERBS)} {rng.choice(_OBJECTS)} {rng.choice(_TAILS)}."


def page_spec(i: int) -> PageSpec:
    rng = random.Random(1000 + i)
    marker = f"Revenue {4500 + i} crore"
    sections = []
    for head in rng.sample(_SUBHEADS, 2):
        paras = [" ".join(_sentence(rng) for _ in range(6)) for _ in range(2)]
        sections.append((head, paras))
    sections[0][1][0] = f"{marker} was recorded for the year. " + sections[0][1][0]
    table = [["Metric", "FY24", "FY25"],
             ["Revenue", f"{rng.randint(900, 1900):,}", f"{rng.randint(1000, 2200):,}"],
             ["Net profit", f"{rng.randint(100, 400):,}", f"{rng.randint(120, 480):,}"],
             ["Margin", f"{rng.randint(8, 22)}%", f"{rng.randint(9, 25)}%"]]
    return PageSpec(i, f"{_HEADINGS[i % len(_HEADINGS)]} {2015 + i}", marker, sections, table)


def summarise(values: List[float]) -> dict:
    v = sorted(values)
    n = len(v)
    if not n:
        return {"median": 0.0, "min": 0.0, "max": 0.0, "mean": 0.0}
    mid = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
    return {"median": mid, "min": v[0], "max": v[-1], "mean": sum(v) / n}


def stage_table(title: str, cold: dict, warm: List[dict], stages: List[str]) -> str:
    rows = [f"\n== {title} (cold page + {len(warm)} warm pages, seconds) ==",
            f"{'stage':<22}{'cold':>9}{'median':>9}{'min':>9}{'max':>9}{'mean':>9}"]
    for s in stages:
        st = summarise([w[s] for w in warm])
        rows.append(f"{s:<22}{cold[s]:>9.3f}{st['median']:>9.3f}{st['min']:>9.3f}{st['max']:>9.3f}{st['mean']:>9.3f}")
    return "\n".join(rows)


def _tokens(text: str) -> List[str]:
    import re

    return re.findall(r"[a-z0-9]+", text.lower().replace(",", ""))


def marker_found(spec: PageSpec, text: str) -> bool:
    """Marker present, ignoring whitespace (OCR may glue words together)."""
    return "".join(_tokens(spec.marker)) in "".join(_tokens(text))


def word_recall(spec: PageSpec, text: str) -> float:
    """Share of the page's words that come back as separate words: 1.0 = every word read and spaced correctly."""
    expected = _tokens(" ".join(spec.lines()))
    got: dict = {}
    for w in _tokens(text):
        got[w] = got.get(w, 0) + 1
    hit = 0
    for w in expected:
        if got.get(w, 0) > 0:
            got[w] -= 1
            hit += 1
    return hit / len(expected) if expected else 0.0
