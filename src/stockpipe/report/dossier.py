"""Compact per-stock markdown dossier builder for LLM analysis."""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

import duckdb

from stockpipe.screen.rules import select_statement_ttm

MAX_DOSSIER_CHARS = 4800


def _fmt_num(val: float | None, suffix: str = "", decimals: int = 2) -> str:
    if val is None:
        return "n/a"
    return f"{val:.{decimals}f}{suffix}"


def _fmt_date(val: Any) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val)[:10]


def _truncate_text(text: str, limit: int = 240) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


def build_dossier(conn: duckdb.DuckDBPyConnection, symbol: str, max_chars: int = MAX_DOSSIER_CHARS) -> str:
    """Build a compact markdown dossier (<= ~1500 tokens) with dated numbers from DuckDB."""
    sym = symbol.strip().upper()
    lines: list[str] = []

    sec = conn.execute(
        "SELECT name, isin, bse_code, sector, industry, series FROM securities WHERE symbol = ?",
        [sym],
    ).fetchone()
    snap = conn.execute(
        """
        SELECT trade_date, name, sector, series, close, market_cap_cr, pe, pb, roe, roce,
               debt_to_equity, revenue_growth, profit_growth, promoter_pct, pledge_pct, surveillance
        FROM daily_snapshot
        WHERE symbol = ?
        ORDER BY trade_date DESC
        LIMIT 1
        """,
        [sym],
    ).fetchone()
    prof = conn.execute(
        "SELECT body_json, fetched_at FROM profile WHERE symbol = ?",
        [sym],
    ).fetchone()

    if not sec and not snap and not prof:
        has_any = any(
            conn.execute(f"SELECT 1 FROM {tbl} WHERE symbol = ? LIMIT 1", [sym]).fetchone()
            for tbl in ("financials", "shareholding", "price_history", "events", "corporate_actions", "metric_series")
        )
        if not has_any:
            return f"# {sym}\n\nNo data found in DuckDB for `{sym}`."

    name = (sec[0] if sec and sec[0] else None) or (snap[1] if snap and snap[1] else sym)
    sector = (sec[3] if sec and sec[3] else None) or (snap[2] if snap and snap[2] else "n/a")
    industry = sec[4] if sec and sec[4] else "n/a"
    series = (sec[5] if sec and sec[5] else None) or (snap[3] if snap and snap[3] else "n/a")
    isin = sec[1] if sec and sec[1] else "n/a"

    lines.append(f"# {sym} — {name}")
    lines.append(f"- Identity (`securities`): ISIN={isin}, Series={series}, Sector={sector}, Industry={industry}")

    if prof and prof[0]:
        try:
            pdata = json.loads(prof[0])
            desc = pdata.get("description") or pdata.get("about") or pdata.get("summary") or ""
            if desc:
                lines.append(f"- Profile (`profile`, fetched {_fmt_date(prof[1])}): {_truncate_text(str(desc), 220)}")
        except json.JSONDecodeError:
            lines.append(f"- Profile (`profile`, fetched {_fmt_date(prof[1])}): {_truncate_text(str(prof[0]), 220)}")

    # Latest snapshot + bracket + screen_results
    if snap:
        td = _fmt_date(snap[0])
        lines.append(f"\n## Snapshot & Screen (`daily_snapshot` {td})")
        lines.append(
            f"- Close={_fmt_num(snap[4])} | Mcap={_fmt_num(snap[5])} Cr | PE={_fmt_num(snap[6])} | PB={_fmt_num(snap[7])}"
        )
        lines.append(
            f"- As reported: ROE={_fmt_num(snap[8])} | ROCE={_fmt_num(snap[9])} | D/E={_fmt_num(snap[10])} "
            f"| RevG={_fmt_num(snap[11])} | ProfG={_fmt_num(snap[12])}"
        )
        lines.append(
            f"- Promoter={_fmt_num(snap[13], '%')} | Pledge={_fmt_num(snap[14], '%')} "
            f"| Surveillance={snap[15] or 'none'}"
        )

    brk = conn.execute(
        """
        SELECT trade_date, z_factor_mcap, size_bracket, equivalent_mcap_cr, in_target_bracket
        FROM bracket_daily WHERE symbol = ? ORDER BY trade_date DESC LIMIT 1
        """,
        [sym],
    ).fetchone()
    if brk:
        lines.append(
            f"- Bracket (`bracket_daily` {_fmt_date(brk[0])}): {brk[2]} | Z={_fmt_num(brk[1])} "
            f"| EqMcap={_fmt_num(brk[3])} Cr | InTarget={brk[4]}"
        )

    scr = conn.execute(
        """
        SELECT run_date, list_name, rank, score, flags_json
        FROM screen_results WHERE symbol = ? ORDER BY run_date DESC LIMIT 1
        """,
        [sym],
    ).fetchone()
    if scr:
        flag_summary = "none"
        if scr[4]:
            try:
                fl = json.loads(scr[4])
                if fl:
                    flag_summary = "; ".join(f"{f['rule']}({f['severity']})" for f in fl[:6])
            except (json.JSONDecodeError, KeyError, TypeError):
                flag_summary = _truncate_text(str(scr[4]), 120)
        lines.append(
            f"- Screen (`screen_results` {_fmt_date(scr[0])}): list={scr[1]}, rank={scr[2]}, "
            f"score={_fmt_num(scr[3])}, flags=[{flag_summary}]"
        )

    # Financials (consolidated-first, never mixing statement types)
    as_of = snap[0] if snap and isinstance(snap[0], date) else date(9999, 12, 31)
    ttm = select_statement_ttm(conn, sym, as_of)
    if ttm["statement_type"] is not None:
        lines.append(f"\n## Financials (`financials`, {ttm['statement_type']} only)")
        if ttm["items"]:
            top_items = sorted(ttm["items"].items())[:8]
            formatted_items = ", ".join(f"{k}={_fmt_num(v)}" for k, v in top_items)
            lines.append(
                f"- {ttm['source']} as of {ttm.get('period_end', 'n/a')} "
                f"(quarters={ttm['quarters_used']}): {formatted_items}"
            )
        annuals = conn.execute(
            """
            SELECT period_end, item, value
            FROM financials
            WHERE symbol = ? AND statement_type = ? AND period_type = 'annual' AND value IS NOT NULL
            ORDER BY period_end DESC, item ASC
            LIMIT 12
            """,
            [sym, ttm["statement_type"]],
        ).fetchall()
        if annuals:
            by_yr: dict[str, list[str]] = {}
            for p_end, item, val in annuals:
                by_yr.setdefault(_fmt_date(p_end), []).append(f"{item}={_fmt_num(val)}")
            for p_str, vals in list(by_yr.items())[:3]:
                lines.append(f"- Annual {p_str}: {', '.join(vals[:5])}")

    # Shareholding (last 4 quarters)
    sh_rows = conn.execute(
        """
        SELECT quarter_end, promoter_pct, fii_pct, dii_pct, pledge_pct, shares_total
        FROM shareholding WHERE symbol = ? ORDER BY quarter_end DESC LIMIT 4
        """,
        [sym],
    ).fetchall()
    if sh_rows:
        lines.append("\n## Shareholding (`shareholding`)")
        for q_end, prom, fii, dii, pledge, shares in sh_rows:
            lines.append(
                f"- {_fmt_date(q_end)}: Prom={_fmt_num(prom, '%')}, FII={_fmt_num(fii, '%')}, "
                f"DII={_fmt_num(dii, '%')}, Pledge={_fmt_num(pledge, '%')}, Shares={_fmt_num(shares, decimals=0)}"
            )

    # Adjusted price history summary
    px_rows = conn.execute(
        """
        SELECT trade_date, close
        FROM price_history
        WHERE symbol = ? AND adjusted = TRUE AND close IS NOT NULL
        ORDER BY trade_date ASC
        """,
        [sym],
    ).fetchall()
    if px_rows:
        latest_td, latest_px = px_rows[-1]
        closes = [float(r[1]) for r in px_rows]
        recent_252 = closes[-252:]
        hi_52w, lo_52w = max(recent_252), min(recent_252)
        max_jump = 0.0
        max_jump_dt = ""
        for idx in range(1, len(px_rows)):
            prev_c = float(px_rows[idx - 1][1])
            curr_c = float(px_rows[idx][1])
            if prev_c > 0:
                jmp = (curr_c - prev_c) / prev_c
                if abs(jmp) > abs(max_jump):
                    max_jump = jmp
                    max_jump_dt = _fmt_date(px_rows[idx][0])
        ret_parts: list[str] = []
        for label, lookback in (("1M", 21), ("3M", 63), ("1Y", 252)):
            if len(px_rows) > lookback and px_rows[-1 - lookback][1] > 0:
                r_pct = (latest_px / px_rows[-1 - lookback][1] - 1.0) * 100.0
                ret_parts.append(f"{label}={r_pct:+.1f}%")
        lines.append(f"\n## Price History (`price_history`, adjusted, as of {_fmt_date(latest_td)})")
        ret_str = f" | Returns: {', '.join(ret_parts)}" if ret_parts else ""
        lines.append(
            f"- Close={_fmt_num(latest_px)} | 52W Range={_fmt_num(lo_52w)}–{_fmt_num(hi_52w)}{ret_str}"
        )
        if max_jump_dt:
            lines.append(f"- Max 1D adjusted move: {max_jump:+.1%} on {max_jump_dt}")

    # Corporate actions
    ca_rows = conn.execute(
        """
        SELECT ex_date, action_type, details, ratio, amount
        FROM corporate_actions WHERE symbol = ? ORDER BY ex_date DESC LIMIT 5
        """,
        [sym],
    ).fetchall()
    if ca_rows:
        lines.append("\n## Corporate Actions (`corporate_actions`)")
        for ex_dt, act, det, ratio, amt in ca_rows:
            extra = []
            if ratio is not None:
                extra.append(f"ratio={ratio}")
            if amt is not None:
                extra.append(f"amt={amt}")
            if det:
                extra.append(_truncate_text(det, 80))
            lines.append(f"- {_fmt_date(ex_dt)} {act}: {', '.join(extra) or 'n/a'}")

    # Recent events
    ev_rows = conn.execute(
        """
        SELECT event_time, filing_type, headline
        FROM events WHERE symbol = ? ORDER BY event_time DESC NULLS LAST LIMIT 6
        """,
        [sym],
    ).fetchall()
    if ev_rows:
        lines.append("\n## Recent Disclosures (`events`)")
        for ev_t, f_type, headline in ev_rows:
            lines.append(f"- {_fmt_date(ev_t)} [{f_type or 'other'}] {_truncate_text(headline or '', 110)}")

    # Metric series (latest per source+metric)
    ms_rows = conn.execute(
        """
        SELECT source, metric, obs_date, value
        FROM metric_series
        WHERE symbol = ?
        QUALIFY row_number() OVER (PARTITION BY source, metric ORDER BY obs_date DESC) = 1
        ORDER BY source, metric
        LIMIT 8
        """,
        [sym],
    ).fetchall()
    if ms_rows:
        lines.append("\n## Metric Series (`metric_series`)")
        for src, met, obs_dt, val in ms_rows:
            lines.append(f"- {src}.{met} ({_fmt_date(obs_dt)}): {_fmt_num(val)}")

    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 24].rstrip() + "\n\n...(truncated)"
    return text
