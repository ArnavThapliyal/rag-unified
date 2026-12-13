import json

import pytest

from stockpipe import steps
from stockpipe.__main__ import main
from stockpipe.probe import scenarios
from stockpipe.store import db


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCKPIPE_LOGS", str(tmp_path / "logs"))
    monkeypatch.setenv("STOCKPIPE_DB", str(tmp_path / "s.duckdb"))
    monkeypatch.delenv("DALALOS_API_KEY", raising=False)
    monkeypatch.setattr("stockpipe.config.KEYS_FILE", tmp_path / "nokeys.env")


def test_status_without_db_is_noop():
    assert steps.run("status")["status"] == "noop"


def test_status_counts_credits(tmp_path):
    conn = db.connect(tmp_path / "s.duckdb")
    db.record_api_call(conn, route="/screen", path="/screen", credits_charged=4, job="snapshot")
    db.record_api_call(conn, route="/stocks/{q}/financials", path="/stocks/X/financials", credits_charged=9,
                       job="backfill")
    conn.close()
    res = steps.run("status")
    assert res["status"] == "ok"
    assert res["credits_spent"] == 13
    assert res["credits_by_job"] == {"backfill": 9, "snapshot": 4}


@pytest.mark.parametrize("name", ["snapshot", "backfill", "refresh", "probe"])
def test_api_steps_blocked_without_key(name):
    res = steps.run(name)
    assert res["status"] == "blocked", res
    assert "key" in res["reason"]


def test_unknown_step_fails():
    assert steps.run("nope")["status"] == "failed"


def test_cli_prints_one_json_line(capsys):
    rc = main(["step", "status"])
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 0 and len(out) == 1 and json.loads(out[0])["step"] == "status"


def test_scenarios_pick_plans():
    rows = {r["scenario"]: r for r in scenarios(pack=46, snapshot_per_day=255, bracket=600, universe=5000)}
    assert rows["list"]["plan_after"] == "pro"
    assert rows["list"]["plan_month_1"] == "business"
    assert rows["all"]["plan_month_1"] == "business_plus"


def test_probe_measures_pack_with_fake_client():
    from types import SimpleNamespace

    from stockpipe.config import get_settings
    from stockpipe.probe import run_probe

    cost = {"/stocks/{q}/price-history": 9, "/stocks/{q}/financials": 9, "/stocks/{q}/shareholding": 9,
            "/stocks/{q}/events": 9, "/stocks/{q}/financial-trends": 4}

    class Fake:
        def get(self, route, params=None, **kw):
            if route == "/screen":
                c = 0 if (params or {}).get("cursor") else 4
                return SimpleNamespace(credits=c, meta={"total": 6000, "next_cursor": "x"}, data=[], pages=1)
            return SimpleNamespace(credits=cost.get(route, 1), meta={}, data=[{"a": {"b": 1}}], pages=1)

    res = run_probe(db.connect(":memory:"), Fake(), settings=get_settings(), n_stocks=2)
    assert res["status"] == "ok"
    assert res["pack_credits_per_stock"] == 59  # 55 history pack + 4 qualitative routes
    assert res["findings"]["screen_continuation_free"] is True
    assert res["findings"]["price_history_ranged"] is True
    assert res["snapshot_credits_per_day"] == 4 + 0 * 59 + 2  # first page + free pages + FII/DII + data-as-of
    assert "--screen-pages-free" in res["next_suggested"][0]
