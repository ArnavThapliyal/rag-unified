# API requirements, providers and the most economical plan

Totals for stockpipe's operating model, how they were measured, every candidate provider, and the cheapest
choice. Per side: [QUANTITATIVE.md](QUANTITATIVE.md) (fields + costs), [QUALITATIVE.md](QUALITATIVE.md)
(documents + costs). Prices read from each provider's site on 2026-12-13. USD at **₹92.5/$** (early-December 2026
rates were ₹92.5–93).

## Operating model
- **~300 companies on the list**, re-evaluated every 3 months, after each results season (early Mar, Jun, Sep, Dec).
- A company **enters after passing the metric 2 quarters in a row**, and **leaves after failing 2 quarters in a row**.
  In simulation this keeps the list at 318–341 companies, with **37–53 companies entering per refresh** (12–16 %).
- Listed companies get history (10 years requested; DalalOS holds less for most) and weekly upkeep.
- The whole market (5,707 companies, DalalOS `/sources`) gets a snapshot so every company can be screened.

## How the numbers were produced
1. **Real pulls at 0 credits (done):** DalalOS's unmetered routes `/sources`, `/about` and `/reports/{symbol}` for
   KPITTECH, CDSL and DIXON. Payloads are in `docs/dalalos/samples/`. These confirmed the field coverage, the 5,707-company
   universe, and that `/reports` is a free source of results, cash-flow, shareholding and guidance facts.
2. **Dummy pulls (done):** `./rag simulate` runs the pipeline's real collection code (client, snapshot, backfill,
   refresh) for a simulated year of 2027 against a fake DalalOS. The fake charges by the published credit rules, holds
   per-company history in DalalOS's coverage proportions, and spreads results over each 45-day season. The 300-company
   list is driven by the 2-in / 2-out rule. Each rule the docs state two ways is a switch.
3. **Real metered test (next, ₹0):** on DalalOS's free plan (50 REST credits a month),
   `DALALOS_PLAN=free STOCKPIPE_HISTORY_YEARS=3 ./rag step probe --limit 1` spends about 40 credits. It measures the price of every route the
   pipeline uses, `/screen` page 1 against page 2, a 20-symbol `/quotes`, and the unpublished qualitative routes. It
   also writes every returned field to `logs/probe_keys.json`.
4. **Real test at 10 years (first paid month):** `./rag step probe` on Pro (3 companies, about 180 credits). This settles the
   price-history rule. Then `./rag simulate` with the flags the probe prints reproduces the year with measured prices.

## Combined requirement (simulated, DalalOS credits)

| Scenario | Snapshot | Price history >5y | `/screen` pages | Recurring qualitative | Month 1 | Usual month | List-refresh month | Year |
|---|---|---|---|---|---|---|---|---|
| **G. upper bound: A + 10 years held for every company** | daily | per fiscal year | all charged | metered | 33,361 | 8,265 | 10,090 (1.22×) | 131,576 |
| **A. worst case** | daily | per fiscal year | all charged | metered | 25,427 | 8,265 | 9,158 (1.11×) | 119,912 |
| C. likely | daily | 1 credit | all charged | free `/reports` for deep reads | 22,851 | 7,094 | 8,390 (1.18×) | 106,070 |
| D | weekly + daily `/quotes` | per fiscal year | all charged | metered | 22,427 | 4,961 | 5,633 (1.14×) | 79,683 |
| B. best case | weekly + daily `/quotes` | 1 credit | only page 1 | free `/reports` for deep reads | 18,711 | 2,846 | 3,953 (1.39×) | 54,441 |

Usual month = Feb, Apr, May, Jul, Aug, Oct, Nov (January holds the first download); list-refresh month = Mar, Jun, Sep, Dec.
Quantitative / qualitative split of the usual month: A 5,653 / 2,612; C 5,653 / 1,442; D 2,349 / 2,612; B 1,404 / 1,442.
API calls per month: 2,500–4,400 (calls ≠ credits: ranged calls cost several credits, continuation pages are free).
250 snapshots a year: weekends skipped, and holidays cost 1 credit (the `/screen/data-as-of` check). The simulator
uses an approximate 2027 NSE holiday list.

**The quarterly spike is 1.1–1.4×, not 2–3×:**
- Only 37–53 companies enter per refresh. They need ~51 credits of history each (~74 if they held 10 years).
- A company's new results are re-pulled with 1-credit calls, once, when it files.
- The biggest cost, the whole-market snapshot, does not change with the season.

The spike would reach 2–3× only if every listed company's history were re-downloaded each quarter, which the pipeline
never does.

**Sensitivity (worst-case settings):** see the table at the end. A noisier metric means more companies entering and
leaving, so more backfill.

## Providers

| Provider | Data | What we would use | Quota unit | Fits our usual month | Fits a refresh month | ₹ / month | Verdict |
|---|---|---|---|---|---|---|---|
| **DalalOS** | Both | Everything: whole-market snapshot, history, statements, shareholding, pledge, delivery, announcements, documents, filings text | REST credits/month: Plus 500, **Pro 20,000**, Business 1.5L; 120 req/min | Pro (worst case uses 41 % of 20,000) | Pro (upper bound 50 %; peak month 55 %) | **699** (yearly ≈ 7,000/yr, from the published ₹0.0292 per call) | **Chosen.** Only REST provider covering both sides with bulk routes. Beta prices (30 days' notice); the early-launch price lock was offered only to subscriptions started by 10 Dec 2026; yearly billing fixes the price for the year |
| EODHD | Quantitative | Bulk EOD per exchange (100 calls), fundamentals (10 per company); covers `.NSE` | Calls/day (100,000) | All-in-one | same | 9,250 ($99.99; yearly $999.90 ≈ ₹92,490) | No shareholding, pledge, delivery or Indian filings, so DalalOS is still needed. Personal use only |
| Twelve Data | Quantitative | NSE/BSE EOD from Grow; statements from Pro at 100 credits per company | Credits/min, no daily cap | Grow $29 ≈ ₹2,680 | Pro $99 ≈ ₹9,160 | 2,680–9,160 | Indian statement coverage unconfirmed; automated "non-display" use may need Ultra ($329+) |
| TrueData | Quantitative | Candles, fundamentals (6+ years), shareholding, announcements by API | API price on application | — | — | unknown (desktop plans from ₹1,699 per segment exclude API) | Built for live trading feeds |
| Indian API | Both | Prices, statements, ratios, shareholding, corporate actions, recent announcements (`/recent_announcements`), news | Credits; Free/Hobby/Developer/Growth Analyst/Pro | — | — | unknown (page loads prices with JavaScript; third-party pages say Growth ₹1,799, Pro ₹3,999, unverified) | Check its dashboard |
| Drishti (Manasija) | Qualitative | Announcements (1 per item, 2 detailed), results filings (3), concall transcripts (4); REST + MCP | Credits per billing cycle: Starter 10,000, Pro 50,000; 402 when exhausted | Starter (~3,000 for 300 companies) | Starter (~5,100) | 2,000 | Works, but 3× DalalOS Pro's whole price for qualitative alone. Carry-over is claimed on the homepage, not in the pricing docs |
| Trendlyne (MCP) | Both | Results, presentations, earnings calls, annual reports, **analyst consensus**, 3,500+ parameters | MCP tool calls: Pro 2,000/month, Max 10,000, Ultra 50,000 | Max | Max | 499 (GST not stated) | No REST or bulk route, so it can't do the market snapshot. Best filler for the consensus / forward P/E gap. Individual use only |
| Tijori Finance | Qualitative | No API; web app (10y statements, 6,000+ operating metrics) | — | — | — | 330 (₹3,500/yr) | Manual checking of your final 5 only |
| MarketPing | Qualitative | Graded filings, AI concall summaries, 30,000+ reports/calls/decks; MCP only | MCP calls/day: Free 200, Investor 1,000, Trader 2,000, Elite 4,000 | Free–Investor | Trader (transcripts) | 0–599 (Elite 999; yearly 1,910 / 5,750 / 9,590) | Cheap qualitative extra; financials only from FY19 |

Drishti's plans, from its pricing screenshot (2026-12-13):
- **Sandbox:** free, 10 requests/min and 1,000/day, 1,000 trial credits once.
- **Starter:** ₹2,000, 60/min and 60,000/day, WebSocket on 100 symbols, 10,000 credits per billing cycle.
- **Pro:** ₹10,000, 180/min and 180,000/day, 1,000 symbols, 50,000 credits.
- **Enterprise:** custom.

The screenshot doesn't say whether unused credits carry over, or how many credits each kind of request costs.

### Alternatives added 2026-12-13

How much of our workload each one carries:
- **On DalalOS:** 2,500–5,100 API calls a month (12,600 in month 1). Bulk `/screen` covers the whole market in
  58 calls a day.
- **Without a bulk screener:** a daily whole-market snapshot is ~5,700 calls a day (~125,000 a month). A weekly
  snapshot is ~25,000 a month.

"Shown" means a pricing screenshot shows it. "Claimed" means it comes only from the pasted list and hasn't been checked
yet. Prices in dollars use ₹92.5/$.

| Provider | Data | What we would use | Quota unit | Fits our usual month | Fits a refresh month | ₹ / month | Verdict |
|---|---|---|---|---|---|---|---|
| Tapetide | Both (claimed: ~8,000 NSE/BSE stocks, point-in-time `available_from` dates) | Statements, prices, screener, FII/DII (shown) through MCP | **MCP tool calls** (shown). Starter 400/day and 5,000/month; Pro 1,200/day and 20,000/month; **Pro+ 2,500/day and 50,000/month**. Pro+ includes "programmatic data access (personal, non-commercial use)"; the API is named only under Enterprise | Pro+, if a bulk screener exists. Per-stock snapshots break the 2,500/day cap | Pro+ (same condition) | Starter 499 · Pro 999 · **Pro+ 1,499** (yearly saves 40 %: ≈ 899/month, ≈ 10,790/year) | **Best alternative to check.** Unclear whether we can call it as a REST API rather than through MCP. Shareholding, pledge, delivery and filings text aren't confirmed |
| FinEdge API | Mostly quantitative (claimed: 5,000+ companies, 500+ ratios, segment revenue) | Statements, ratios, prices | **Per minute only (shown):** 300 calls/min on every plan, no monthly cap shown | Yes: even 125,000 calls a month takes ~7 hours at 300/min | Yes | Free (ITC, Reliance and HDFC Bank only) · **Individual 2,000** (billed quarterly) · Professional 5,000 (billed yearly; a single-user licence for business use) · Enterprise 50,000+ | Volume is no problem, but it costs 3.4× DalalOS Pro. Shareholding, pledge and filings coverage need checking |
| ROIC.AI | Quantitative + transcripts (claimed), global | Long statement history | Individual 300/min and 5 years of history; **Professional: unlimited requests, 40+ years**, earnings calendar, bulk fetching (shown) | Professional | Professional | Individual $24 (billed yearly; $29 monthly) ≈ 2,220 · **Professional $74 (billed yearly; $89 monthly) ≈ 6,850** | Prices are for personal use. "100 % market coverage" isn't shown to include NSE/BSE, and Indian shareholding, pledge and filings are unlikely. Use only if you need more than 10 years of history |
| Financial Modeling Prep | Quantitative + transcripts, global | Prices, statements, transcripts | Calls/min: Starter 300, Premium 750, **Ultimate 3,000** (shown). Only Ultimate has "Global Coverage" | Ultimate | Ultimate | Ultimate $99 (billed yearly; $139 monthly) ≈ **9,160** | Costs 13× DalalOS Pro, and its depth of Indian data isn't verified. No Indian shareholding, pledge or announcements |
| CMOTS | Both: India B2B feed (claimed: supplies data to brokers and to Trendlyne) | Everything, through a licensed feed | Contract | — | — | Quote only | A commercial licence. Over-sized for a personal screener |
| Accord Fintech | Both: India B2B, REST + FTP | Everything | Contract | — | — | Quote only | Same as CMOTS |
| CMIE Prowess | Both: 27,000+ listed and unlisted companies, decades of history | Long standardised history | Institutional licence | — | — | Quote only (typically lakhs a year) | The gold standard for Indian history, but priced for institutions |
| NSE Data & Analytics | Primary exchange data | Official historical and corporate data | Vendor licence (published tariff) | — | — | Tariff PDF, institutional | Only needed to redistribute data. The free daily NSE files already cover what DalalOS can't |
| LSEG (Refinitiv) | Global institutional; I/B/E/S consensus | Consensus estimates, point-in-time data | Enterprise | — | — | Claimed $15k–25k+ a year (≈ ₹1.1–1.9 lakh a month) | Out of scope on cost |
| S&P Capital IQ | Global institutional | Same | Enterprise | — | — | Claimed $20k+ a year | Out of scope on cost |

None of these is cheaper than DalalOS Pro billed yearly (≈ ₹7,000 a year) while also covering Indian shareholding,
pledge, delivery and filings text. For the cost per year, see options 7–10 below.

## Cost per year

| # | Option | Year 1 (₹) | Later years (₹) | Notes |
|---|---|---|---|---|
| **1** | **DalalOS Pro, billed yearly** | **≈ 7,000** | ≈ 7,000 | Covers every scenario. The first download (25,427; 33,361 if every company held 10 years) is more than one month's 19,000 budget. The collector's budget (`dalalos/budget.py`, unit-tested) defers backfill once the month is used up, so the rest finishes in month 2 (month 3 in the upper bound). The simulation itself is unthrottled, to show raw demand |
| 2 | DalalOS Pro, billed monthly | 8,388 | 8,388 | Same coverage, no price fixed for the year |
| 3 | Option 1 + Trendlyne Max | ≈ 12,990 | ≈ 12,990 | Adds analyst consensus and forward P/E (+18 % if Trendlyne's price excludes GST) |
| 4 | DalalOS Business | 29,988 (yearly ≈ 25,000) | same | Not needed: our worst-case peak is under 10,000 a month |
| 5 | DalalOS Pro (quant) + Drishti Starter (qual) | ≈ 31,000 | ≈ 31,000 | No advantage |
| 6 | EODHD All-in-one + DalalOS Pro | ≈ 99,500 | ≈ 99,500 | EODHD can't replace DalalOS for Indian ownership and filings |
| 7 | Tapetide Pro+, billed yearly | ≈ 10,790 | ≈ 10,790 | Only option near DalalOS's price. It only replaces DalalOS if the probe shows it serves REST, a bulk screener, shareholding and filings |
| 8 | FinEdge Individual | 24,000 | 24,000 | No credit budgeting needed. The extra cost buys headroom we don't use (peak is 55 % of DalalOS Pro) |
| 9 | ROIC.AI Professional, billed yearly | ≈ 82,100 ($888) | same | Only worth it for 40+ years of history |
| 10 | FMP Ultimate, billed yearly | ≈ 1,09,900 ($1,188) | same | Global data we don't need |

## Recommendation

**DalalOS Pro, billed yearly (≈ ₹7,000 a year).** It handles both quantitative and qualitative work, the
first download and every quarterly refresh. Even the upper bound peaks at 10,932 credits a month, 55 % of Pro's
20,000. No Business month is needed with a 300-company list; if you want the first download done in one month, one
Business month (+₹1,800) does it.

Use the free `/reports/{symbol}` for recurring qualitative checks if DalalOS confirms automated use is fine. Add
Trendlyne Max (₹499) only if you want analyst consensus and forward P/E.

**Fallback if DalalOS raises its price or drops a route:** Tapetide Pro+ (≈ ₹10,790 a year billed yearly). First
confirm three things: it gives REST access on Pro+, it has a bulk screener, and it carries shareholding and pledge
data. FinEdge Individual (₹24,000 a year) is the fallback when volume matters more than price.

## Corrections made after the 2026-12-13 cross-check

| Item | Before | Now |
|---|---|---|
| Model | 600-company bracket, hand estimates | 300-company list with 2-in / 2-out, simulated |
| Qualitative churn | left out | included (new companies' document and concall history) |
| Smoothed results month on Pro | ≈ 18,800 (over budget once churn is added) | not needed: monthly peak 10,932 at the upper bound |
| Price history over 5 years | 9 credits assumed | disputed between the spec and the pricing page; simulated both ways; probe on Pro decides |
| Empty range | "costs 0" | still 0: the docs say "A range with no data in it costs nothing" (the cross-check's "costs 1" is wrong) |
| History depth | 10 full years assumed | DalalOS's real coverage used (most companies hold 3–9 years) |
| USD/INR | ₹85 | ₹92.5 |
| DalalOS yearly price | ≈ ₹7,008 | ≈ ₹7,000 (the page shows only the per-call yearly price, ₹0.0292) |
| MarketPing | — | Elite plan exists (₹999); MCP quotas are on the pricing page; financials from FY19 (the cross-check's "no Elite" and "2016–2026" are wrong) |
| Indian API | "no filings" | has `/recent_announcements`; still no transcripts or annual reports |
| Drishti | carry-over assumed | pricing docs say credits come per billing cycle and calls return 402 when they run out; carry-over unconfirmed |
| Simulator summary fields (Neon review) | JSON `usual_month_avg` / `results_month_avg` averaged the wrong months | fixed: usual vs list-refresh months; the doc tables were recomputed and are unchanged in method |
| Market calendar (Neon review) | fetched daily, priced as 40 rows | fetched weekly, priced by its real row count (thousands in results season): ~3,100 a year |
| Holidays (Neon review) | not modeled (261 snapshots) | approximate 2027 NSE holidays; the collector now checks `/screen/data-as-of` (1 credit) first: 250 snapshots |
| Weekly-snapshot scenarios (Neon review) | no daily prices for the list | daily `/quotes` for the list included (~6,700 a year) |
| Shareholding depth (Neon review) | same coverage as results | its own coverage (22 % to 2018, 69 % to 2022) |
| Re-entering companies (Neon review) | history downloaded again | downloaded once |
| Upper bound (Neon review) | coverage tied to DalalOS's shares only | scenario G: every company holds 10 years |
| Alternative-provider list (2026-12-13) | "Better than DalalOS", sized for a 600-stock load of 14,000–24,000 a month | checked against the pricing screenshots. Tapetide's 50,000 are **MCP** calls with a 2,500/day cap, and the API is named under Enterprise. FinEdge's tiers are Individual / **Professional**, not "Pro". ROIC.AI is $24 / $74 billed yearly ($29 / $89 monthly), and transcripts and NSE coverage aren't shown. FMP needs Ultimate ($99 billed yearly) for global coverage. Our load is 300 companies and 2,500–5,100 calls a month |

## Sensitivity: how churn changes the bill (worst-case settings A)

| Rule | Entries per refresh | Month 1 | Usual month | List-refresh month | Peak month | Year |
|---|---|---|---|---|---|---|
| 2-in / 2-out, normal metric noise (A) | 37–53 | 25,427 | 8,265 | 9,158 | 9,821 | 119,912 |
| 2-in / 2-out, choppy metric (`--noise 1.0`) | 58–70 | 24,886 | 8,244 | 10,212 | 10,685 | 123,447 |
| 3-in / 2-out, stricter entry (`--enter 3`) | 25–33 | 24,157 | 8,241 | 8,468 | 8,919 | 115,718 |
| 2-in / 2-out, 10 years held for every company (G) | 37–53 | 33,361 | 8,265 | 10,090 | 10,932 | 131,576 |

The entry/exit rule changes the yearly bill by about 7 %. The snapshot cadence and the `/screen` page rule matter far
more: compare scenario A with B. Every case peaks at 45–55 % of Pro.

## Reproduce

```bash
./rag simulate                                   # scenario A; flags: --snapshot weekly, --qual-source free-reports,
                                                 # --price-history-flat, --screen-pages-free, --coverage full,
                                                 # --list-size, --enter, --exit, --noise
./rag simulate --json > run.json                 # monthly credits by quant/qual, calls, top routes
```
Raw outputs of every run above: `docs/api-costs/simulations/`.

Sources: [DalalOS pricing](https://dalalos.in/pricing) · [DalalOS credits](https://dalalos.in/docs/history-and-credits) ·
[DalalOS API spec](https://mcp.dalalos.in/v1/openapi.json) · [EODHD pricing](https://eodhd.com/pricing) ·
[EODHD limits](https://eodhd.com/financial-apis/api-limits) · [EODHD TCS.NSE](https://eodhd.com/financial-summary/TCS.NSE) ·
[Twelve Data pricing](https://twelvedata.com/pricing) · [Twelve Data exchanges](https://twelvedata.com/exchanges) ·
[TrueData](https://www.truedata.in/price) · [Indian API](https://indianapi.in/indian-stock-market) ·
[Drishti pricing](https://drishti.manasija.in/docs/pricing) · [Trendlyne MCP](https://trendlyne.com/subscription/mcp/plans/) ·
[Tijori](https://www.tijorifinance.com/plans/) · [MarketPing](https://marketping.in/pricing) ·
[USD/INR 2026](https://www.poundsterlinglive.com/data/currencies/usd-pairs/USDINR-exchange-rate/history/2026)
