"""LM Studio (OpenAI-compatible) tool-calling report generator with Pydantic validation."""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from typing import Any

import duckdb
from openai import OpenAI, OpenAIError
from pydantic import BaseModel, Field, ValidationError, field_validator

from stockpipe import stepkit
from stockpipe.config import Settings, get_settings
from stockpipe.report.dossier import build_dossier
from stockpipe.store import db

_LEADING_SQL_RE = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)
_DATE_STR_RE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_candidates",
            "description": "List the screened llm_candidates from the latest screen_results run.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_dossier",
            "description": "Get a compact markdown dossier with dated numbers for one candidate symbol.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string", "description": "NSE symbol, e.g. TCS"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": "Run a read-only SELECT or WITH DuckDB SQL query (row-capped).",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string", "description": "Read-only SELECT/WITH SQL query"}},
                "required": ["sql"],
            },
        },
    },
]


class KeyNumber(BaseModel):
    metric: str
    value: str | float | int
    table: str
    date: str

    @field_validator("metric", "table")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("must be non-empty")
        return s

    @field_validator("date")
    @classmethod
    def _valid_date_citation(cls, v: str) -> str:
        s = v.strip()
        if not s or not _DATE_STR_RE.search(s):
            raise ValueError("must cite a date in YYYY-MM-DD (or YYYY-MM) format")
        return s


class Pick(BaseModel):
    symbol: str
    sector: str | None = None
    thesis: str
    risks: list[str] = Field(min_length=1)
    key_numbers: list[KeyNumber] = Field(min_length=1)

    @field_validator("symbol")
    @classmethod
    def _norm_symbol(cls, v: str) -> str:
        s = v.strip().upper()
        if not s:
            raise ValueError("symbol must be non-empty")
        return s

    @field_validator("thesis")
    @classmethod
    def _non_empty_thesis(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("thesis must be non-empty")
        return s

    @field_validator("risks", mode="before")
    @classmethod
    def _normalize_risks(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            raise TypeError("risks must be a non-empty list of strings")
        cleaned = [str(item).strip() for item in v if str(item).strip()]
        if not cleaned:
            raise ValueError("risks must contain at least one non-empty risk")
        return cleaned


class ReportOutput(BaseModel):
    picks: list[Pick]


def validate_readonly_sql(sql: str) -> str:
    """Validate that sql is a single statement starting with SELECT or WITH."""
    if not sql or not sql.strip():
        raise ValueError("SQL query is empty")

    # Strip SQL comments and string literals before checking statement count and leading keyword.
    no_comments = re.sub(r"--[^\n]*", " ", sql)
    no_comments = re.sub(r"/\*[\s\S]*?\*/", " ", no_comments)
    without_strings = re.sub(r"'(?:''|[^'])*'", "''", no_comments).strip()
    if without_strings.endswith(";"):
        without_strings = without_strings[:-1].strip()
    if ";" in without_strings:
        raise ValueError("Multiple SQL statements are not allowed")
    if not _LEADING_SQL_RE.match(without_strings):
        raise ValueError("Only SELECT or WITH queries are allowed")
    return sql.strip().rstrip(";")


def run_sql(conn_ro: duckdb.DuckDBPyConnection, sql: str, row_cap: int = 200) -> dict[str, Any]:
    """Execute a validated read-only SELECT/WITH query with a strict row cap."""
    try:
        clean_sql = validate_readonly_sql(sql)
        cur = conn_ro.execute(clean_sql)
        cols = [desc[0] for desc in (cur.description or [])]
        fetched = cur.fetchmany(row_cap + 1)
        truncated = len(fetched) > row_cap
        rows = [list(r) for r in fetched[:row_cap]]
        return {
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
        }
    except (ValueError, duckdb.Error) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _load_candidates(conn_ro: duckdb.DuckDBPyConnection) -> tuple[date | None, list[dict[str, Any]]]:
    row = conn_ro.execute("SELECT max(run_date) FROM screen_results").fetchone()
    run_dt = row[0] if row else None
    if run_dt is None:
        return None, []
    rows = conn_ro.execute(
        """
        SELECT
            sr.symbol,
            COALESCE(ds.name, sec.name) AS name,
            COALESCE(ds.sector, sec.sector) AS sector,
            sr.rank,
            sr.score,
            ds.market_cap_cr,
            ds.pe,
            ds.pb,
            ds.roe,
            ds.roce,
            sr.flags_json
        FROM screen_results sr
        LEFT JOIN daily_snapshot ds
            ON sr.symbol = ds.symbol AND sr.run_date = ds.trade_date
        LEFT JOIN securities sec
            ON sr.symbol = sec.symbol
        WHERE sr.run_date = ? AND (sr.list_name = 'llm_candidates' OR sr.passed = TRUE)
        ORDER BY sr.rank ASC NULLS LAST, sr.symbol ASC
        """,
        [run_dt],
    ).fetchall()
    candidates = [
        {
            "symbol": r[0],
            "name": r[1],
            "sector": r[2],
            "rank": r[3],
            "score": r[4],
            "market_cap_cr": r[5],
            "pe": r[6],
            "pb": r[7],
            "roe": r[8],
            "roce": r[9],
            "flags": json.loads(r[10]) if r[10] else [],
        }
        for r in rows
    ]
    return run_dt, candidates


def _extract_json_payload(text: str) -> Any:
    raw = text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.IGNORECASE)
    if fence:
        raw = fence.group(1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end > start:
            return json.loads(raw[start : end + 1])
        raise


def _validate_report_json(
    raw_content: str,
    candidate_sectors: dict[str, str | None],
    cfg: Settings,
) -> ReportOutput:
    payload = _extract_json_payload(raw_content)
    parsed = ReportOutput.model_validate(payload)

    errors: list[str] = []
    if len(parsed.picks) != cfg.picks:
        errors.append(f"expected exactly {cfg.picks} picks, got {len(parsed.picks)}")

    seen: set[str] = set()
    sector_counts: Counter[str] = Counter()
    normalized_picks: list[Pick] = []

    for pick in parsed.picks:
        sym = pick.symbol
        if sym in seen:
            errors.append(f"duplicate symbol {sym}")
        seen.add(sym)

        if sym not in candidate_sectors:
            errors.append(f"symbol {sym} is not in screened llm_candidates")
            normalized_picks.append(pick)
            continue

        db_sector = (candidate_sectors[sym] or "").strip() or "Unknown"
        sector_counts[db_sector] += 1
        if sector_counts[db_sector] > cfg.sector_cap_final:
            errors.append(
                f"sector {db_sector!r} exceeds cap {cfg.sector_cap_final} ({sector_counts[db_sector]})"
            )
        normalized_picks.append(pick.model_copy(update={"sector": db_sector}))

    if errors:
        raise ValueError("; ".join(errors))
    return ReportOutput(picks=normalized_picks)


def _resolve_model(client: Any, cfg: Settings) -> str:
    if cfg.llm_model:
        return cfg.llm_model
    try:
        models = client.models.list()
    except (OpenAIError, AttributeError, TypeError):
        return "local-model"
    data = getattr(models, "data", None) or []
    return str(data[0].id) if data else "local-model"


def _load_system_prompt(cfg: Settings, candidate_symbols: list[str]) -> str:
    prompt_path = cfg.prompts_dir / "report.md"
    base = prompt_path.read_text() if prompt_path.is_file() else "Select the top Indian stocks from llm_candidates."
    schema_note = (
        f"\n\n## Output Constraints\n"
        f"- Select exactly {cfg.picks} unique symbols from: {', '.join(candidate_symbols)}.\n"
        f"- Maximum {cfg.sector_cap_final} picks in any single sector.\n"
        f"- Return ONLY valid JSON matching:\n"
        f'{{"picks": [{{"symbol": "...", "sector": "...", "thesis": "...", "risks": ["..."], '
        f'"key_numbers": [{{"metric": "...", "value": "...", "table": "...", "date": "YYYY-MM-DD"}}]}}]}}\n'
    )
    return base + schema_note


def _render_markdown(
    report_dt: date,
    model_id: str,
    report: ReportOutput,
    candidate_count: int,
    cfg: Settings,
) -> str:
    lines = [
        f"# Stockpipe Equity Report — {report_dt.isoformat()}",
        "",
        f"- Model: `{model_id}`",
        (
            f"- Screened candidate pool: {candidate_count} | Final picks: {len(report.picks)} "
            f"| Sector cap: {cfg.sector_cap_final}"
        ),
        "",
        "## Summary",
        "",
        "| # | Symbol | Sector | Key Cited Numbers |",
        "|---:|---|---|---|",
    ]
    for idx, p in enumerate(report.picks, start=1):
        nums = "; ".join(f"{kn.metric}={kn.value} ({kn.table} {kn.date})" for kn in p.key_numbers[:3])
        lines.append(f"| {idx} | {p.symbol} | {p.sector or 'n/a'} | {nums} |")

    lines.append("")
    for idx, p in enumerate(report.picks, start=1):
        lines.append(f"## {idx}. {p.symbol} ({p.sector or 'n/a'})")
        lines.append("")
        lines.append(f"**Thesis:** {p.thesis}")
        lines.append("")
        lines.append("**Key Numbers:**")
        for kn in p.key_numbers:
            lines.append(f"- {kn.metric}: {kn.value} (`{kn.table}`, {kn.date})")
        lines.append("")
        lines.append("**Risks:**")
        for risk in p.risks:
            lines.append(f"- {risk}")
        lines.append("")
    return "\n".join(lines)


def generate_report(
    conn_ro: duckdb.DuckDBPyConnection,
    settings: Settings | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Run LM Studio tool loop on read-only DuckDB, validate 10 picks, and write report markdown + DB row."""
    cfg = settings or get_settings()
    run_dt, candidates = _load_candidates(conn_ro)
    if run_dt is None or len(candidates) < cfg.picks:
        return stepkit.result(
            "report",
            "blocked",
            f"need at least {cfg.picks} llm_candidates in screen_results, found {len(candidates)}",
            counts={"candidates": len(candidates), "picks": 0},
        )

    candidate_sectors = {c["symbol"]: c["sector"] for c in candidates}
    candidate_symbols = [c["symbol"] for c in candidates]

    llm_client = client or OpenAI(base_url=cfg.llm_base_url, api_key="lm-studio")
    model_id = _resolve_model(llm_client, cfg)
    system_prompt = _load_system_prompt(cfg, candidate_symbols)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Screen date is {run_dt.isoformat()}. Analyze the {len(candidates)} llm_candidates using the tools "
                f"and return the final JSON with exactly {cfg.picks} picks."
            ),
        },
    ]

    tool_calls_used = 0
    repairs = 0
    validated: ReportOutput | None = None
    last_error = ""

    while True:
        use_tools = tool_calls_used < cfg.llm_max_tool_calls
        kwargs: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "temperature": 0.2,
        }
        if use_tools and repairs == 0:
            kwargs["tools"] = TOOLS

        response = llm_client.chat.completions.create(**kwargs)
        msg = response.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []

        if tool_calls and use_tools:
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in tool_calls
                ],
            }
            messages.append(assistant_msg)

            for tc in tool_calls:
                tool_calls_used += 1
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}

                if name == "list_candidates":
                    out = json.dumps({"run_date": run_dt.isoformat(), "candidates": candidates}, default=str)
                elif name == "get_dossier":
                    out = build_dossier(conn_ro, str(args.get("symbol", "")))
                elif name == "run_sql":
                    res = run_sql(conn_ro, str(args.get("sql", "")), row_cap=cfg.sql_row_cap)
                    out = json.dumps(res, default=str)
                else:
                    out = json.dumps({"error": f"unknown tool {name!r}"})

                messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})

            if tool_calls_used >= cfg.llm_max_tool_calls:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Tool call budget ({cfg.llm_max_tool_calls}) reached. "
                            f"Output ONLY the final JSON now with exactly {cfg.picks} picks."
                        ),
                    }
                )
            continue

        content = msg.content or ""
        try:
            validated = _validate_report_json(content, candidate_sectors, cfg)
            break
        except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if repairs >= 1:
                return stepkit.result(
                    "report",
                    "failed",
                    f"invalid report JSON after repair retry: {last_error}",
                    counts={"picks": 0, "tool_calls": tool_calls_used, "repairs": repairs},
                )
            repairs += 1
            messages.append({"role": "assistant", "content": content})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your JSON failed validation: {last_error}. "
                        f"Return ONLY corrected valid JSON matching the schema with exactly {cfg.picks} unique "
                        f"candidates and max {cfg.sector_cap_final} per sector."
                    ),
                }
            )

    assert validated is not None
    cfg.reports_dir.mkdir(parents=True, exist_ok=True)
    md_path = cfg.reports_dir / f"{run_dt.isoformat()}.md"
    md_text = _render_markdown(run_dt, model_id, validated, len(candidates), cfg)
    md_path.write_text(md_text)

    picks_json = json.dumps([p.model_dump() for p in validated.picks], ensure_ascii=False)
    report_row = {
        "report_date": run_dt,
        "created_at": db.now_utc(),
        "model": model_id,
        "picks_json": picks_json,
        "markdown_path": str(md_path),
    }

    return stepkit.result(
        "report",
        "ok",
        f"wrote {md_path.name} with {len(validated.picks)} picks",
        counts={"picks": len(validated.picks), "tool_calls": tool_calls_used, "repairs": repairs},
        report_date=run_dt.isoformat(),
        markdown_path=str(md_path),
        model=model_id,
        report_row=report_row,
    )
