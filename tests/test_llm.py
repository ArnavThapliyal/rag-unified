"""Tests for stockpipe.report.llm (mocked OpenAI client + DuckDB connect_llm security & report_row)."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

from stockpipe.config import Settings
from stockpipe.report.llm import generate_report, run_sql, validate_readonly_sql
from stockpipe.store import db

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def _seed_candidates(conn, run_dt: date, n: int = 12, *, sectors: list[str] | None = None) -> list[str]:
    sec_list = sectors or ["IT", "Banks", "Pharma", "Auto", "Capital Goods"]
    snap_rows = []
    screen_rows = []
    syms = []
    for i in range(n):
        sym = f"STK{i:02d}"
        syms.append(sym)
        snap_rows.append(
            {
                "trade_date": run_dt,
                "symbol": sym,
                "name": f"Stock {i} Ltd",
                "sector": sec_list[i % len(sec_list)] if sec_list[i % len(sec_list)] else None,
                "series": "EQ",
                "close": 100.0 + i,
                "market_cap_cr": 5000.0 + i * 100,
                "pe": 15.0 + i,
                "roe": 22.0,
                "fetched_at": NOW,
            }
        )
        screen_rows.append(
            {
                "run_date": run_dt,
                "symbol": sym,
                "passed": True,
                "score": 90.0 - i,
                "rank": i + 1,
                "flags_json": "[]",
                "list_name": "llm_candidates",
            }
        )
    db.upsert(conn, "daily_snapshot", snap_rows)
    db.upsert(conn, "screen_results", screen_rows)
    return syms


def _make_valid_payload(symbols: list[str], n: int = 10, *, override_sector: str | None = None) -> str:
    picks = []
    for sym in symbols[:n]:
        p: dict = {
            "symbol": sym,
            "thesis": f"Strong ROCE and cash generation for {sym}.",
            "risks": [f"Margin cyclicality risk for {sym}."],
            "key_numbers": [
                {"metric": "ROE", "value": "22.0", "table": "daily_snapshot", "date": "2026-12-11"}
            ],
        }
        if override_sector is not None:
            p["sector"] = override_sector
        picks.append(p)
    return json.dumps({"picks": picks})


def _make_response(content: str = "", tool_calls: list | None = None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _make_tool_call(tc_id: str, name: str, args: dict):
    return SimpleNamespace(
        id=tc_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


class _FakeOpenAI:
    def __init__(self, responses: list):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.models = SimpleNamespace(list=lambda: SimpleNamespace(data=[SimpleNamespace(id="qwen-local")]))
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


def test_run_sql_connect_llm_blocks_external_access_and_allows_replace(tmp_path: Path) -> None:
    db_path = tmp_path / "llm_sec.duckdb"
    rw = db.connect(db_path)
    _seed_candidates(rw, date(2026, 12, 11), n=8)
    rw.close()

    conn_llm = db.connect_llm(db_path)
    try:
        # External file read must fail via enable_external_access=false / lock_configuration=true
        ext_res = run_sql(conn_llm, "SELECT * FROM read_text('/etc/hosts')")
        assert "error" in ext_res

        # Multi-statement and non-SELECT/WITH still blocked
        for bad in (
            "",
            "DROP TABLE daily_snapshot",
            "DELETE FROM screen_results",
            "SELECT 1; DROP TABLE daily_snapshot",
        ):
            assert "error" in run_sql(conn_llm, bad, row_cap=5)

        # Harmless SQL function replace() and WITH CTEs work; row_cap enforced
        assert validate_readonly_sql("WITH cte AS (SELECT symbol FROM daily_snapshot) SELECT * FROM cte")
        ok_res = run_sql(
            conn_llm,
            "SELECT replace(symbol, 'STK', 'S') AS s FROM daily_snapshot ORDER BY 1",
            row_cap=5,
        )
        assert "error" not in ok_res
        assert ok_res["row_count"] == 5
        assert ok_res["truncated"] is True
        assert ok_res["rows"][0] == ["S00"]
    finally:
        conn_llm.close()


def test_generate_report_tool_loop_returns_report_row_without_opening_rw(tmp_path: Path) -> None:
    db_path = tmp_path / "stocks.duckdb"
    reports_dir = tmp_path / "reports"
    run_dt = date(2026, 12, 11)

    rw = db.connect(db_path)
    syms = _seed_candidates(rw, run_dt, n=12)
    rw.close()

    conn_ro = db.connect_llm(db_path)
    cfg = Settings(db_path=db_path, reports_dir=reports_dir, picks=10, sector_cap_final=3)

    fake_client = _FakeOpenAI(
        [
            _make_response(tool_calls=[_make_tool_call("t1", "list_candidates", {})]),
            _make_response(
                tool_calls=[
                    _make_tool_call("t2", "get_dossier", {"symbol": "STK00"}),
                    _make_tool_call("t3", "run_sql", {"sql": "SELECT symbol, roe FROM daily_snapshot ORDER BY symbol"}),
                ]
            ),
            _make_response(content=_make_valid_payload(syms, n=10)),
        ]
    )

    try:
        res = generate_report(conn_ro, settings=cfg, client=fake_client)
    finally:
        conn_ro.close()

    assert res["status"] == "ok"
    assert res["counts"]["picks"] == 10
    assert res["counts"]["tool_calls"] == 3
    assert res["counts"]["repairs"] == 0
    assert res["model"] == "qwen-local"

    md_path = reports_dir / "2026-12-11.md"
    assert md_path.is_file()
    md_text = md_path.read_text()
    assert "STK00" in md_text
    assert "daily_snapshot" in md_text

    row = res["report_row"]
    assert row["report_date"] == run_dt
    assert row["model"] == "qwen-local"
    assert len(json.loads(row["picks_json"])) == 10
    assert row["markdown_path"] == str(md_path)

    # Caller (steps.step_report) writes report_row after closing read-only conn
    rw2 = db.connect(db_path)
    try:
        db.upsert(rw2, "reports", [row])
        stored = rw2.execute("SELECT count(*) FROM reports").fetchone()[0]
        assert stored == 1
    finally:
        rw2.close()


def test_generate_report_repair_retry_and_db_sector_cap_enforcement(tmp_path: Path) -> None:
    conn = db.connect(":memory:")
    run_dt = date(2026, 12, 11)
    syms = _seed_candidates(conn, run_dt, n=12)
    cfg = Settings(reports_dir=tmp_path / "reports", picks=10, sector_cap_final=3)

    # First answer has wrong count (2 picks) -> triggers 1 repair retry -> valid 10 picks
    bad_json = _make_valid_payload(syms, n=2)
    good_json = _make_valid_payload(syms, n=10)
    fake_client = _FakeOpenAI([_make_response(content=bad_json), _make_response(content=good_json)])

    res = generate_report(conn, settings=cfg, client=fake_client)
    assert res["status"] == "ok"
    assert res["counts"]["repairs"] == 1
    assert len(fake_client.calls) == 2

    # Even if model labels every pick with distinct fake sectors, DB sector ('IT') cap must still fail!
    conn.execute("UPDATE daily_snapshot SET sector = 'IT' WHERE symbol = 'STK01'")
    sector_bad = _make_valid_payload(
        ["STK00", "STK01", "STK05", "STK10", "STK02", "STK03", "STK04", "STK06", "STK07", "STK08"],
        override_sector="Diversified",
    )
    bad_client = _FakeOpenAI([_make_response(content=sector_bad), _make_response(content=sector_bad)])
    fail_res = generate_report(conn, settings=cfg, client=bad_client)
    assert fail_res["status"] == "failed"
    assert "sector 'IT' exceeds cap 3" in fail_res["reason"]

    # Missing DB sector -> bucketed as 'Unknown' and subject to sector_cap_final
    conn2 = db.connect(":memory:")
    unk_syms = _seed_candidates(conn2, run_dt, n=12, sectors=["", "", "", "", "Banks", "Auto"])
    unk_bad = _make_valid_payload(unk_syms[:10], override_sector="FakeUnique")
    unk_client = _FakeOpenAI([_make_response(content=unk_bad), _make_response(content=unk_bad)])
    unk_fail = generate_report(conn2, settings=cfg, client=unk_client)
    assert unk_fail["status"] == "failed"
    assert "sector 'Unknown' exceeds cap 3" in unk_fail["reason"]


def test_generate_report_blocked_when_insufficient_candidates(tmp_path: Path) -> None:
    conn = db.connect(":memory:")
    _seed_candidates(conn, date(2026, 12, 11), n=3)
    res = generate_report(conn, settings=Settings(reports_dir=tmp_path / "reports", picks=10), client=_FakeOpenAI([]))
    assert res["status"] == "blocked"
