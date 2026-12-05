from pipeline.leakwatch import Trend


def feed(t, values, cause_at=()):
    return [t.add(v, cause="new shape" if i in cause_at else None) for i, v in enumerate(values)]


def test_flat_series_is_quiet():
    t = Trend("x", threshold_mb=500, warmup=3, window=3)
    assert not any(feed(t, [1000, 1010, 990, 1005, 1020, 995, 1010] * 5))
    assert t.report()["suspects"] == 0


def test_explained_steps_raise_the_baseline_instead_of_warning():
    t = Trend("embedder", threshold_mb=500, warmup=3, window=3)
    values = [1000, 1000, 1000, 1800, 1800, 2600, 2600, 2600, 2600, 2600]
    assert not any(feed(t, values, cause_at={3, 5}))
    r = t.report()
    assert r["suspects"] == 0 and r["explained_mb"] == 1600 and r["baseline_mb"] == 2600


def test_steady_creep_is_flagged_once_per_threshold():
    t = Trend("worker-0", threshold_mb=500, warmup=3, window=3)
    msgs = [m for m in feed(t, [1000, 1000, 1000] + [1000 + 100 * i for i in range(1, 18)]) if m]
    assert len(msgs) == 2  # at ~+800 MB and again ~+500 MB later, not on every reading
    assert "worker-0" in msgs[0] and "possible leak" in msgs[0]
    assert t.report()["growth_mb"] == 1700


def test_one_spike_is_not_a_leak():
    t = Trend("main", threshold_mb=500, warmup=3, window=3)
    assert not any(feed(t, [1000, 1000, 1000, 3000, 1000, 1000, 1000]))


def test_missing_readings_are_ignored():
    t = Trend("x", threshold_mb=100, warmup=2, window=2)
    assert t.add(None) is None and t.add(0) is None
    assert t.report()["readings"] == 0
