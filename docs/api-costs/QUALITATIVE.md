# Qualitative data: what we need and what it costs

Documents the LLM reads to judge quality and red flags. Same operating model as
[QUANTITATIVE.md](QUANTITATIVE.md): ~300 listed companies, refreshed every 3 months, 2-in / 2-out. Totals and
providers: [REQUIREMENTS.md](REQUIREMENTS.md).

## 1. Documents

| Category | Exact document / filing | SEBI / exchange basis | Format & what is extracted | DalalOS source | Status |
|---|---|---|---|---|---|
| **Quarterly & annual results** | Unaudited / Audited Financial Results (standalone & consolidated), Q1–Q4 and FY; Integrated Filing (Financials) | LODR Reg 33 | PDF + XBRL. Segment revenue/profit, exceptional-item footnotes, accounting-policy changes | `/stocks/{q}/documents` (type results), `/stocks/{q}/filings/{news_id}/pages/{page}` (page text and tables), `/stocks/{q}/filings/{news_id}/extract` (facts); report cites `bse_xbrl` | ✓ text and facts · probe: raw XBRL file |
| **Audit opinions** | Limited Review Report (Q1–Q3); Independent Auditor's Report (FY); Declaration on Unmodified Opinion / Statement on Impact of Audit Qualifications | LODR Reg 33(3)(c), 33(3)(d) | PDF. Qualified/adverse opinions, emphasis of matter, going-concern | Inside the results filing: `/stocks/{q}/filings/{news_id}/pages/{page}`, `/stocks/{q}/disclosure-search` ("qualified opinion", "emphasis of matter") | ✓ by text search (no structured flag) |
| **Annual & ESG reports** | Annual Report (MD&A, Board's report, notes to accounts); BRSR | LODR Reg 34 | PDF + XBRL. Capacity, order book, customer concentration, contingent liabilities, related parties, ESG risks | `/stocks/{q}/documents` (annual reports), `/stocks/{q}/brsr`, `/stocks/{q}/operating-metrics`; `/stocks/{q}/page` answers `not_found` while DalalOS keeps company pages switched off | ✓ (documents, BRSR) |
| **Management commentary** | Earnings call transcript & audio; investor presentation; press release | LODR Reg 30, Sch. III Part A Para A | PDF / MP3. Guidance, demand, raw materials, KPIs | `/stocks/{q}/documents` (call transcripts, recordings, presentations), `/stocks/{q}/calls`, `/stocks/{q}/calls/{quarter}`; free report `qualitative_guidance`, guidance facts and `guidance_tracks` (seen: DIXON EBITDA margin 6–7 %, capex ₹500 cr, revenue ₹6,000 cr; KPITTECH prose only, ranges "not_disclosed") | ✓ documents · `/calls` and `/guidance` are switched off on DalalOS's server for now |
| **Capital dilution & warrants** | Board outcome: preferential allotment / warrant issue / conversion; statement of deviation in use of proceeds; ESOP grant/allotment | LODR Reg 30, Reg 32(1) | PDF + XBRL. Warrant count, conversion price, 18-month expiry, allottees, fund use | `/stocks/{q}/events` (`filing_type` shares/board), `/documents`, `/stocks/{q}/filings/{news_id}/extract`; report facts `shares_before/after`, `stake_acquired` | ✓ as filings; numbers need extraction |
| **Governance & related parties** | Corporate Governance Report / Integrated Filing (Governance); RPT disclosure; Annual Secretarial Compliance Report; AGM/EGM notice & voting results | LODR Reg 27, 23(9), 24A, 44 | PDF + XBRL. Board independence, RPT values, minority dissent, penalties | `/stocks/{q}/documents` (AGM/EGM, board meetings), `/events`, `/disclosure-search`; report `management.people` (name, role, DIN, tenure), `related_party` facts | ✓ as filings |
| **Material events & red flags** | Material events (auditor / KMP resignation, litigation, fines, orders, M&A, shutdowns, defaults); Form C insider disclosures | LODR Reg 30; SEBI PIT Reg 7(2) | PDF + XBRL. Auditor/CFO exits, fines, promoter selling, pledge invocations | `/stocks/{q}/events`, `/insider-trades`, `/stocks/{q}/pledge-trend`, `/stocks/{q}/records` (order wins, rating actions), report `events` + `event_threads` | ✓ |
| **Credit & debt assessments** | Rating rationale & press releases (CRISIL, ICRA, CARE, India Ratings, Acuité) | LODR Reg 30 / rating agencies | PDF. Upgrades/downgrades, liquidity, working-capital stretch, repayments | `/stocks/{q}/documents` (type ratings: the company's own filing of the action), `/stocks/{q}/records` (not enabled yet) | ≈ only what the company files · ✗ agency rationales (agency websites) |

**Free source:** `/reports/{symbol}` needs no key and is not metered. For a rolling 4-month window it returns
180–255 facts per company, with citations: results, CFO/FCF, shareholding, pledge, guidance, M&A and management.
It can replace most recurring qualitative checks at 0 credits. Caveat: it backs DalalOS's public pages, so confirm
automated use is allowed and keep requests slow.

## 2. Credit rules used

Ranged `/events` and `/documents` cost `max(1, fiscal years with data − 1)`; unranged calls cost 1; empty results 0.
`/calls`, `/stocks/{q}/calls/{quarter}`, `/brsr`, `/disclosure-search`, `/stocks/{q}/filings/{news_id}/extract|context|pages/{page}` have **no
published price**: assumed 1 each, and measured by `./rag step probe`.

## 3. Simulated cost (300-company list)

Per newly listed company: **~21 credits** of history with DalalOS's real coverage (ranged announcements and documents,
concall list + 8 quarters, BRSR), **28** if every company held 10 years (9 + 9 + 1 + 8 + 1).

| Item | When | Credits |
|---|---|---|
| Announcements for every listed company (unranged, 1 each) | weekly | ~1,300–1,450 / month (4–5 Sundays) |
| Results filing: documents + extract + concall page | each company's filing day | ~900 per results season |
| Deep read of the ~50 LLM candidates (disclosure search + 2 filing contexts) | weekly | ~650 / month |
| History for newly listed companies | at each list refresh | ~21 × 37–53 entrants ≈ 780–1,100 |

| Scenario | Month 1 | Usual month | List-refresh month |
|---|---|---|---|
| Recurring qualitative on metered routes (A) | 9,764 | 2,612 | 2,720 |
| Same, 10y for every company (G) | 12,288 | 2,612 | 3,011 |
| Deep read and results pulls from the free `/reports/{symbol}` (C) | 8,630 | 1,442 | 2,120 |

In the free-reports case, the weekly announcements (~1,300–1,450 a month) are still metered, because the collector's
weekly refresh uses `/stocks/{q}/events`. Moving those to `/reports/{symbol}` too would bring recurring qualitative
close to 0. History for new entrants is only on metered routes either way.

The qualitative spike (1.04–1.5×) comes from results filings and new entrants. It stays small because only 37–53
companies enter per refresh, and each company's results arrive once a season.
