"""Settings for stockpipe. Every value has a default and can be overridden by an environment variable.

The DalalOS key is read from DALALOS_API_KEY or from ~/.config/rag-unified/keys.env (a line DALALOS_API_KEY=isk_live_...),
never from the repo.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KEYS_FILE = Path.home() / ".config" / "rag-unified" / "keys.env"

# Monthly REST credits per DalalOS plan (dalalos.in/pricing, read 2026-12-13).
PLAN_CREDITS = {"free": 50, "plus": 500, "pro": 20_000, "business": 150_000, "business_plus": 400_000}
PLAN_RATE_PER_MIN = {"free": 10, "plus": 60, "pro": 120, "business": 120, "business_plus": 120}
PLAN_CONCURRENCY = {"free": 2, "plus": 10, "pro": 15, "business": 15, "business_plus": 15}


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def load_api_key() -> str | None:
    key = os.environ.get("DALALOS_API_KEY")
    if key:
        return key.strip()
    if KEYS_FILE.is_file():
        for line in KEYS_FILE.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "DALALOS_API_KEY" and v.strip():
                return v.strip().strip('"').strip("'")
    return None


@dataclass(frozen=True)
class Settings:
    # DalalOS
    base_url: str = field(default_factory=lambda: _env("DALALOS_BASE_URL", "https://mcp.dalalos.in/v1"))
    plan: str = field(default_factory=lambda: _env("DALALOS_PLAN", "pro"))
    # Credits the pipeline may spend per calendar month (IST). Defaults to the plan's allowance minus a 5% margin.
    monthly_budget: int | None = field(
        default_factory=lambda: int(v) if (v := os.environ.get("DALALOS_MONTHLY_BUDGET")) else None)
    # Credits kept back each month for the daily snapshots that are still to come.
    daily_snapshot_reserve: int = field(default_factory=lambda: int(_env("DALALOS_DAILY_RESERVE", "260")))
    # Defaults stay just under the plan's own limits (free: 10/min, 2 concurrent; pro and up: 120/min, 15).
    rate_per_min: int = field(default_factory=lambda: int(_env(
        "DALALOS_RATE_PER_MIN", str(max(1, PLAN_RATE_PER_MIN.get(_env("DALALOS_PLAN", "pro"), 120) - 2)))))
    concurrency: int = field(default_factory=lambda: int(_env(
        "DALALOS_CONCURRENCY", str(min(8, PLAN_CONCURRENCY.get(_env("DALALOS_PLAN", "pro"), 15) - 1) or 1))))
    timeout_s: float = field(default_factory=lambda: float(_env("DALALOS_TIMEOUT_S", "60")))

    # History depth for bracket stocks (years). 10 = the plan's maximum on Pro and above.
    history_years: int = field(default_factory=lambda: int(_env("STOCKPIPE_HISTORY_YEARS", "10")))

    # Screen: the target market-cap bracket in crore (from the v1 quant stage, z_factor.DEFAULT_TARGET_BRACKET_CR).
    bracket_low_cr: float = field(default_factory=lambda: float(_env("STOCKPIPE_BRACKET_LOW_CR", "3500")))
    bracket_high_cr: float = field(default_factory=lambda: float(_env("STOCKPIPE_BRACKET_HIGH_CR", "12500")))
    # Stocks handed to the LLM after the deterministic screen, and the per-sector cap at that stage.
    llm_candidates: int = field(default_factory=lambda: int(_env("STOCKPIPE_LLM_CANDIDATES", "50")))
    sector_cap_llm_stage: int = field(default_factory=lambda: int(_env("STOCKPIPE_SECTOR_CAP_LLM", "4")))
    sector_cap_final: int = field(default_factory=lambda: int(_env("STOCKPIPE_SECTOR_CAP_FINAL", "3")))
    picks: int = 10

    # LLM (LM Studio, OpenAI-compatible)
    llm_base_url: str = field(default_factory=lambda: _env("STOCKPIPE_LLM_BASE_URL", "http://localhost:1234/v1"))
    llm_model: str = field(default_factory=lambda: _env("STOCKPIPE_LLM_MODEL", ""))  # "" = whatever is loaded
    llm_max_tool_calls: int = field(default_factory=lambda: int(_env("STOCKPIPE_LLM_MAX_TOOL_CALLS", "60")))
    sql_row_cap: int = field(default_factory=lambda: int(_env("STOCKPIPE_SQL_ROW_CAP", "200")))

    # Scheduler (IST)
    snapshot_time_ist: str = field(default_factory=lambda: _env("STOCKPIPE_SNAPSHOT_TIME_IST", "19:30"))
    refresh_weekday: int = field(default_factory=lambda: int(_env("STOCKPIPE_REFRESH_WEEKDAY", "6")))  # 6 = Sunday
    report_weekday: int = field(default_factory=lambda: int(_env("STOCKPIPE_REPORT_WEEKDAY", "6")))

    # Paths
    db_path: Path = field(default_factory=lambda: Path(_env("STOCKPIPE_DB", str(ROOT / "data" / "stocks.duckdb"))))
    reports_dir: Path = field(default_factory=lambda: Path(_env("STOCKPIPE_REPORTS", str(ROOT / "reports"))))
    logs_dir: Path = field(default_factory=lambda: Path(_env("STOCKPIPE_LOGS", str(ROOT / "logs"))))
    prompts_dir: Path = ROOT / "prompts"

    @property
    def plan_credits(self) -> int:
        return PLAN_CREDITS[self.plan]

    @property
    def budget(self) -> int:
        return self.monthly_budget if self.monthly_budget is not None else int(self.plan_credits * 0.95)

    @property
    def lock_dir(self) -> Path:
        return self.logs_dir / "locks"


def get_settings() -> Settings:
    s = Settings()
    if s.plan not in PLAN_CREDITS:
        raise ValueError(f"DALALOS_PLAN must be one of {sorted(PLAN_CREDITS)}, got {s.plan!r}")
    return s
