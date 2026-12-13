-- stockpipe DuckDB schema (contract shared by collect/, screen/, report/). Idempotent: run on every open.
-- Conventions: `symbol` = NSE symbol (or BSE code when no NSE listing); dates are DATE; amounts in INR crore
-- unless the column says otherwise; every table loaded from DalalOS keeps `fetched_at`.
-- Raw responses are kept in raw_responses so parsers can change without spending credits again.

CREATE SEQUENCE IF NOT EXISTS api_calls_seq START 1;
CREATE TABLE IF NOT EXISTS api_calls (
    id              BIGINT PRIMARY KEY DEFAULT nextval('api_calls_seq'),
    called_at       TIMESTAMPTZ NOT NULL,
    month_ist       VARCHAR NOT NULL,            -- 'YYYY-MM' in Asia/Kolkata: the budget period
    route           VARCHAR NOT NULL,            -- template, e.g. '/stocks/{q}/financials'
    path            VARCHAR NOT NULL,            -- concrete path
    params_json     VARCHAR,
    http_status     INTEGER,
    credits_charged INTEGER NOT NULL DEFAULT 0,  -- X-DalalOS-Credits-Charged (0 when absent)
    reason_code     VARCHAR,
    duration_ms     INTEGER,
    job             VARCHAR                      -- snapshot | backfill | refresh | probe | ...
);

CREATE TABLE IF NOT EXISTS raw_responses (
    api_call_id  BIGINT PRIMARY KEY,
    route        VARCHAR NOT NULL,
    symbol       VARCHAR,
    page         INTEGER NOT NULL DEFAULT 0,
    body_json    VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS securities (
    symbol        VARCHAR PRIMARY KEY,
    isin          VARCHAR,
    bse_code      VARCHAR,
    name          VARCHAR,
    sector        VARCHAR,
    industry      VARCHAR,
    series        VARCHAR,                       -- NSE series, e.g. 'EQ'
    first_seen    DATE,
    last_seen     DATE,
    fetched_at    TIMESTAMPTZ
);

-- One row per security per trading day, from the whole-market /screen (the cheap daily snapshot).
-- Columns are the screen fields the screen/ and report/ stages use; everything else stays in `extra_json`.
CREATE TABLE IF NOT EXISTS daily_snapshot (
    trade_date      DATE NOT NULL,
    symbol          VARCHAR NOT NULL,
    isin            VARCHAR,
    name            VARCHAR,
    sector          VARCHAR,
    series          VARCHAR,
    close           DOUBLE,
    market_cap_cr   DOUBLE,
    pe              DOUBLE,
    pb              DOUBLE,
    roe             DOUBLE,
    roce            DOUBLE,
    debt_to_equity  DOUBLE,
    revenue_growth  DOUBLE,
    profit_growth   DOUBLE,
    promoter_pct    DOUBLE,
    pledge_pct      DOUBLE,
    surveillance    VARCHAR,                     -- ASM/GSM stage when the API gives it, else NULL
    extra_json      VARCHAR,
    fetched_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS price_history (
    symbol      VARCHAR NOT NULL,
    trade_date  DATE NOT NULL,
    open        DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    volume      DOUBLE,
    adjusted    BOOLEAN NOT NULL DEFAULT TRUE,
    isin        VARCHAR,
    fetched_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, trade_date, adjusted)
);

-- Long format: one row per (symbol, period, statement, line item). Keeps every field the API returns.
CREATE TABLE IF NOT EXISTS financials (
    symbol          VARCHAR NOT NULL,
    period_end      DATE NOT NULL,
    period_type     VARCHAR NOT NULL,            -- quarterly | annual | half_yearly | ttm
    statement_type  VARCHAR NOT NULL,            -- consolidated | standalone
    section         VARCHAR NOT NULL,            -- income | balance | cashflow | ratios | ttm | ...
    item            VARCHAR NOT NULL,
    value           DOUBLE,
    fetched_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, period_end, period_type, statement_type, section, item)
);

CREATE TABLE IF NOT EXISTS shareholding (
    symbol        VARCHAR NOT NULL,
    quarter_end   DATE NOT NULL,
    promoter_pct  DOUBLE,
    fii_pct       DOUBLE,
    dii_pct       DOUBLE,
    public_pct    DOUBLE,
    pledge_pct    DOUBLE,
    shares_total  DOUBLE,
    extra_json    VARCHAR,
    fetched_at    TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, quarter_end)
);

CREATE TABLE IF NOT EXISTS corporate_actions (
    symbol       VARCHAR NOT NULL,
    ex_date      DATE NOT NULL,
    action_type  VARCHAR NOT NULL,               -- dividend | split | bonus | rights | demerger | merger | ...
    details      VARCHAR,
    ratio        DOUBLE,
    amount       DOUBLE,
    fetched_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, ex_date, action_type, details)
);

CREATE TABLE IF NOT EXISTS events (
    symbol       VARCHAR NOT NULL,
    event_id     VARCHAR NOT NULL,               -- DalalOS news_id
    event_time   TIMESTAMPTZ,
    filing_type  VARCHAR,                        -- results|board|mgmt|deals|comms|shares|other
    category     VARCHAR,
    headline     VARCHAR,
    url          VARCHAR,
    fetched_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, event_id)
);

CREATE TABLE IF NOT EXISTS profile (
    symbol      VARCHAR PRIMARY KEY,
    body_json   VARCHAR NOT NULL,                -- the /profile payload as returned
    fetched_at  TIMESTAMPTZ NOT NULL
);

-- Point-in-time multiples, delivery %, pledge trend: small series, kept long.
CREATE TABLE IF NOT EXISTS metric_series (
    symbol      VARCHAR NOT NULL,
    source      VARCHAR NOT NULL,                -- valuation-history | delivery-trends | pledge-trend | financial-trends
    obs_date    DATE NOT NULL,
    metric      VARCHAR NOT NULL,
    value       DOUBLE,
    fetched_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, source, obs_date, metric)
);

CREATE TABLE IF NOT EXISTS fii_dii (
    trade_date  DATE NOT NULL,
    segment     VARCHAR NOT NULL,
    fii_net_cr  DOUBLE,
    dii_net_cr  DOUBLE,
    fetched_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (trade_date, segment)
);

CREATE TABLE IF NOT EXISTS market_calendar (
    event_date  DATE NOT NULL,
    kind        VARCHAR NOT NULL,                -- holiday | results | ...
    symbol      VARCHAR,
    details     VARCHAR,
    fetched_at  TIMESTAMPTZ NOT NULL
);

-- Output of screen/bracket.py: cross-sectional Z-factor of log market cap per trading day, zero lookahead.
CREATE TABLE IF NOT EXISTS bracket_daily (
    trade_date          DATE NOT NULL,
    symbol              VARCHAR NOT NULL,
    market_cap_cr       DOUBLE,
    z_factor_mcap       DOUBLE,
    size_bracket        VARCHAR,
    equivalent_mcap_cr  DOUBLE,
    in_target_bracket   BOOLEAN NOT NULL,
    PRIMARY KEY (trade_date, symbol)
);

-- Output of screen/rules.py: one row per stock per screen run.
CREATE TABLE IF NOT EXISTS screen_results (
    run_date       DATE NOT NULL,
    symbol         VARCHAR NOT NULL,
    passed         BOOLEAN NOT NULL,             -- eligible for the LLM stage
    score          DOUBLE,                       -- deterministic pre-rank (higher is better)
    rank           INTEGER,
    flags_json     VARCHAR,                      -- list of {rule, severity, detail}
    list_name      VARCHAR NOT NULL,             -- 'llm_candidates' | 'quant_only_watch' | 'rejected'
    PRIMARY KEY (run_date, symbol)
);

-- Work queue for the per-stock history pack (collect/backfill.py). One row per symbol per dataset.
CREATE TABLE IF NOT EXISTS backfill_queue (
    symbol          VARCHAR NOT NULL,
    dataset         VARCHAR NOT NULL,            -- price_history | financials_q | financials_a | shareholding | ...
    status          VARCHAR NOT NULL,            -- pending | done | failed | skipped
    priority        INTEGER NOT NULL DEFAULT 100,
    attempts        INTEGER NOT NULL DEFAULT 0,
    credits_spent   INTEGER NOT NULL DEFAULT 0,
    last_error      VARCHAR,
    enqueued_at     TIMESTAMPTZ NOT NULL,
    done_at         TIMESTAMPTZ,
    PRIMARY KEY (symbol, dataset)
);

-- Jobs that ran, for idempotency ("snapshot already done for 2026-12-12") and status.
CREATE TABLE IF NOT EXISTS job_runs (
    job          VARCHAR NOT NULL,
    run_key      VARCHAR NOT NULL,               -- e.g. trade date for snapshot, ISO week for refresh
    status       VARCHAR NOT NULL,
    credits      INTEGER NOT NULL DEFAULT 0,
    started_at   TIMESTAMPTZ NOT NULL,
    finished_at  TIMESTAMPTZ,
    detail_json  VARCHAR,
    PRIMARY KEY (job, run_key)
);

CREATE TABLE IF NOT EXISTS reports (
    report_date   DATE NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    model         VARCHAR,
    picks_json    VARCHAR NOT NULL,              -- the 10 validated picks
    markdown_path VARCHAR NOT NULL,
    PRIMARY KEY (report_date, created_at)
);
