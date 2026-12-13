# Quantitative data: what we need and what it costs

Numbers the screen and the LLM use: prices, market cap, statements, ratios, shareholding. Combined totals,
providers and the plan choice are in [REQUIREMENTS.md](REQUIREMENTS.md); documents are in
[QUALITATIVE.md](QUALITATIVE.md).

**Operating model (2026-12-13):**
- A list of **~300 companies**, re-evaluated every 3 months.
- A company **enters after passing the metric 2 quarters in a row** and **leaves after failing 2 quarters in a row**.
- Listed companies get history (up to 10 years, as far as DalalOS holds it).
- The whole market gets a cheap snapshot so every company can be screened.

Costs are DalalOS REST credits. They were measured by running the pipeline's real collection code for a simulated
year against a fake DalalOS that charges by the published rules (`./rag simulate`; method in REQUIREMENTS.md).

## 1. Fields

Status: **✓** DalalOS returns it · **≈** derived in DuckDB from returned data · **✗** not available from DalalOS.
Checked against the API spec and three real free pulls of `/reports/{symbol}` (KPITTECH, CDSL, DIXON; saved in
`docs/dalalos/samples/`). "Probe" = the route exists, field name to be confirmed by `./rag step probe`
(writes every returned key to `logs/probe_keys.json`).

| Category | Exact field names | Type / unit | DalalOS source | Status | Gap filler |
|---|---|---|---|---|---|
| **Identifiers & classification** | `isin`, `nse_symbol`, `bse_scrip_code`, `nse_macro_sector`, `nse_sector`, `nse_industry`, `nse_basic_industry` | string (categorical) | `/search`, `/stocks/{q}/profile`, `/stocks/{q}/identity-history`; report `company.*` | ✓ ids, sector, industry · probe: NSE 4-level macro sector / basic industry (`/sectors?grain=`) | NSE industry classification file (free) |
| **Price & OHLCV (daily)** | `open`, `high`, `low`, `close`, `adj_close`, `prev_close`, `vwap`, `volume`, `traded_value`, `delivery_volume`, `delivery_pct`, `52w_high`, `52w_low`, `upper_circuit_limit`, `lower_circuit_limit` | float INR / % · int shares | `/stocks/{q}/price-history` (`adjusted=true`; the spec names `prev_close`, `last_price`, `vwap`, `turnover`, `deliv_qty`), `/security-history/{symbol}` (bhavcopy), `/stocks/{q}/delivery-trends`, `/stocks/{q}/quote`, `/stocks/{q}/technical-indicators` (circuit band %), `/price-band-hits` | ✓ OHLCV, adj close, prev close, vwap, turnover, delivery, 52w · ≈ circuit limits (band % × prev close) | — |
| **Intraday** | same, intraday bars | — | DalalOS is end-of-day only | ✗ | TrueData / Twelve Data (not needed for a quarterly list) |
| **Liquidity & microstructure** | `adtv_20d`, `adtv_60d`, `bid_price`, `ask_price`, `bid_ask_spread_pct`, `market_cap`, `free_float_market_cap`, `asm_stage`, `gsm_stage`, `is_t2t` | float INR / % · enum · bool | price history, `/market-cap`, `/screen`, `/security-history` (series `BE` = T2T) | ✓ market cap · ≈ ADTV, free float (market cap × public %), T2T · ✗ bid/ask/spread (no order book) · ✗ ASM/GSM stage not seen | NSE surveillance lists (free daily) |
| **Share capital & dilution** | `face_value`, `basic_shares_outstanding`, `diluted_shares_outstanding`, `pending_warrants_qty`, `warrant_conversion_price`, `esop_outstanding_qty`, `convertible_debentures_qty`, `dilution_overhang_pct` | int shares · float INR / % | `/market-cap` (face value, shares in issue), financials (filed vs diluted EPS), report facts `shares_before/after` | ✓ face value, basic shares · ≈ diluted shares · ✗ warrants, ESOP, convertibles as numbers: only in filings (QUALITATIVE.md, "Capital dilution") | Extract from allotment filings (`/stocks/{q}/filings/{news_id}/extract`) |
| **Income statement (Q / FY)** | `revenue_from_operations`, `other_income`, `total_income`, `cost_of_materials_consumed`, `employee_benefit_expense`, `ebitda`, `ebitda_margin_pct`, `depreciation_amortization`, `ebit`, `finance_costs`, `exceptional_items`, `profit_before_tax`, `tax_expense`, `effective_tax_rate_pct`, `net_profit`, `basic_eps`, `diluted_eps` | float INR Cr / % | `/stocks/{q}/financials` (consolidated P&L, TTM, margins, filed + adjusted EPS); seen in report facts: `revenue_from_operations`, `ebitda_margin`, `net_income`, `eps` | ✓ headline lines · probe: cost of materials, employee expense, exceptional items · ≈ effective tax rate | BSE XBRL |
| **Balance sheet (H1 / FY)** | `equity_share_capital`, `reserves_and_surplus`, `total_equity`, `long_term_borrowings`, `short_term_borrowings`, `lease_liabilities`, `total_debt`, `cash_and_cash_equivalents`, `current_investments`, `trade_receivables`, `inventories`, `trade_payables`, `net_fixed_assets`, `capital_work_in_progress`, `goodwill`, `total_assets`, `contingent_liabilities` | float INR Cr | `/stocks/{q}/financials` (balance sheet); seen: `equity`, `total_debt`, `cash` | ✓ equity, total debt, cash · probe: line items · ✗ contingent liabilities (notes to accounts) | Annual report via `/documents` + `/disclosure-search` |
| **Cash flow (H1 / FY)** | `cash_from_operating_activities`, `working_capital_changes`, `direct_taxes_paid`, `capital_expenditure`, `free_cash_flow`, `cash_from_investing_activities`, `cash_from_financing_activities`, `dividends_paid`, `net_change_in_cash` | float INR Cr | seen in report facts: `operating_cash_flow`, `free_cash_flow`; the `/financials` description names P&L + balance sheet only | ✓ CFO, FCF · probe: capex, CFI, CFF, working capital | BSE XBRL / annual report |
| **Valuation & quality ratios** | `pe_ratio`, `forward_pe`, `pb_ratio`, `ev_to_ebitda`, `ev_to_sales`, `dividend_yield_pct`, `roe_pct`, `roce_pct`, `roa_pct`, `debt_to_equity`, `net_debt_to_ebitda`, `interest_coverage_ratio`, `current_ratio`, `cfo_to_ebitda`, `cfo_to_pat`, `receivable_days`, `inventory_days`, `payable_days`, `cash_conversion_cycle`, `sloan_accrual_ratio` | float ratio / % / days | `/screen` + `/ratios` (113 metrics), `/stocks/{q}/valuation-history` (pe, pb, price_to_sales, ev_to_ebitda, ev_to_ebit), `/stocks/{q}/peers`; seen: `pe`, `pb`, `dividend_yield`, `payout_ratio` | ✓ P/E, P/B, EV/EBITDA, EV/sales, yield · probe: ROE, ROCE, ROA, D/E, coverage, current ratio · ≈ CFO ratios, working-capital days, cash conversion cycle, Sloan accrual · ✗ forward P/E | Trendlyne (consensus) |
| **Shareholding & ownership (Q)** | `promoter_holding_pct`, `promoter_pledged_pct`, `fii_fpi_holding_pct`, `dii_holding_pct`, `mutual_fund_holding_pct`, `public_holding_pct`, `num_shareholders`, `insider_net_buy_qty` | float % · int | `/stocks/{q}/shareholding`, `/stocks/{q}/pledge-trend`, `/insider-trades`; seen: `promoter_pct`, `promoter_pledged_pct`, `fii_pct`, `dii_pct`, `retail_and_other_pct` | ✓ promoter, pledge, FII, DII, public · ≈ insider net buy · probe: MF %, shareholder count | BSE shareholding page (`source_url` per quarter) |
| **Analyst consensus & momentum** | `consensus_eps_fy1`, `consensus_eps_fy2`, `eps_revision_3m_pct`, `consensus_revenue_fy1`, `consensus_target_price`, `analyst_buy_count`, `analyst_hold_count`, `analyst_sell_count` | float INR / % · int | DalalOS publishes no estimates or targets | ✗ | Trendlyne MCP; Indian API ("analyst views") |

## 2. Credit rules used (DalalOS)

| Rule | Value | Source / status |
|---|---|---|
| Default | 1 credit per call | pricing page |
| `financial-trends` | 4 | pricing page |
| Ranged financials, shareholding, announcements, documents | `max(1, fiscal years with data − 1)`: 10y = 9, 5y = 4, 2y = 1 | history-and-credits, API spec |
| Price history over 5 years | **disputed:** API spec says "priced per fiscal year"; history-and-credits says price history keeps 1 credit | probe on Pro decides; simulated both ways |
| Empty result / empty range | 0 credits ("A range with no data in it costs nothing"); a malformed call (400) costs 1 | history-and-credits (checked 2026-12-13) |
| Cursor continuation on per-stock routes | free | API spec |
| `/screen`, `/quotes`, `/calendar` (bulk) | ~1 credit per 25 rows, min 2; whether `/screen` continuation pages are charged is **unknown** | pricing page; probe measures page 2 |
| History held | annual results to FY2018-19 for ~2,250 companies, FY2021-22 for ~3,900 of ~5,800; shareholding to 2018 for ~1,300, 2022 for ~4,000 | history-and-credits. So most companies cost less than 9 per range, and **most won't have 10 full years** |

## 3. Simulated cost (300-company list, 2-in / 2-out, 10y requested)

Per newly listed company: **~30 credits** of quantitative history with DalalOS's real coverage (most companies hold
3–9 years, and empty years are free), **~46** if every company held 10 years (`--coverage full`).

| Scenario | Snapshot | Price history >5y | `/screen` pages | Month 1 | Usual month | List-refresh month (every 3 months) |
|---|---|---|---|---|---|---|
| A. worst case | daily | per fiscal year | all charged | 15,663 | 5,653 | 6,438 (1.14×) |
| G. A + 10y for every company | daily | per fiscal year | all charged | 21,073 | 5,653 | 7,079 (1.25×) |
| C. likely | daily | 1 credit | all charged | 14,221 | 5,653 | 6,270 (1.11×) |
| D | weekly + daily `/quotes` for the list | per fiscal year | all charged | 12,663 | 2,349 | 2,914 (1.24×) |
| B. best case | weekly + daily `/quotes` for the list | 1 credit | only page 1 | 10,081 | 1,404 | 1,833 (1.31×) |

- The daily whole-market snapshot is the biggest quantitative cost: 58 pages × 4 credits ≈ 232 a day, ~58,000 a year
  over 250 trading days. Whether `/screen` continuation pages are free matters more than anything else.
- Before each snapshot, `/screen/data-as-of` (1 credit) checks that there is a new trading day, so market holidays
  cost 1 credit instead of ~235. The market calendar is fetched once a week (~3,100 credits a year, most of it in
  results season, when it lists thousands of results dates).
- A weekly snapshot is enough for a list that changes every 3 months. The 300 listed companies still get daily
  prices from `/quotes` (15 batches of 20, 2 credits each: ~6,700 a year, included in B and D).
- Results season adds little: a company's new results are re-pulled with 1-credit calls, only when its figures change.
