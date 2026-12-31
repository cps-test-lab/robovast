# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""``run_rtf_view``: the realtime factor per simulated second, from a run's clock map."""

import random

import duckdb
import pytest

from robovast.results_processing.data_query import describe_data_db
from robovast_data import Engine, Scope
from robovast_data.views import run_rtf_sql
from robovast_decode.values import ClockDecimator


def _windows(samples):
    """The view's rows over a ``clock_map`` holding *samples* ``(wall_ts, sim_ts)`` of one run."""
    con = duckdb.connect()
    con.execute("CREATE TABLE clock_map (campaign_id TEXT, config_name TEXT, run_id BIGINT, "
                "wall_ts DOUBLE, sim_ts DOUBLE)")
    for wall, sim in samples:
        con.execute("INSERT INTO clock_map VALUES ('c', 'cfg', 0, ?, ?)", [wall, sim])
    return con.execute(f"SELECT * FROM ({run_rtf_sql()}) ORDER BY sim_start").fetchall()


def test_each_window_carries_the_factor_measured_inside_it():
    # 0..1 s of sim time in 1 s of wall time, then 1..2 s in 2 s of wall time.
    rows = _windows([(0.0, 0.0), (1.0, 1.0), (3.0, 2.0)])
    assert [r[3:] for r in rows] == [(0.0, 1.0, 1.0, 1.0, 1.0), (1.0, 2.0, 2.0, 1.0, 0.5)]


def test_a_rate_that_changes_inside_a_window_is_shared_by_time():
    # Sim 0..1.5 at rate 1, then 1.5..3 at a quarter of it: 1..2 s takes 0.5 + 2 s of wall time.
    rows = _windows([(0.0, 0.0), (1.5, 1.5), (7.5, 3.0)])
    assert [r[7] for r in rows] == pytest.approx([1.0, 1 / 2.5, 0.25])


def test_the_first_and_last_window_hold_only_what_the_run_covered():
    rows = _windows([(10.0, 0.25), (13.0, 3.25)])
    assert [r[3] for r in rows] == [0.0, 1.0, 2.0, 3.0]
    assert [r[6] for r in rows] == pytest.approx([0.75, 1.0, 1.0, 0.25])
    assert [r[7] for r in rows] == pytest.approx([1.0] * 4)


def test_a_pause_counts_in_the_window_it_stands_in():
    rows = _windows([(0.0, 0.0), (1.5, 1.5), (4.5, 1.5), (5.0, 2.0)])
    assert [r[5] for r in rows] == pytest.approx([1.0, 4.0])
    assert [r[7] for r in rows] == pytest.approx([1.0, 0.25])


def test_a_restarted_clock_is_no_negative_factor():
    rows = _windows([(0.0, 0.0), (2.0, 2.0), (3.0, 0.0), (4.0, 1.0)])
    assert [r[7] for r in rows] == pytest.approx([1.0, 1.0])


@pytest.mark.parametrize("jitter_s", [0.0, 0.004, 0.010])
def test_a_slow_stretch_shows_through_the_decimated_map(jitter_s):
    """What a build stores: 60 s of a 100 Hz clock whose seconds 20 to 30 ran at a fifth of
    the rate, thinned by the decimator, its receipts late by up to *jitter_s*."""
    late = random.Random(1)
    samples, wall = [], 0.0
    for tick in range(6001):
        samples.append((wall + late.uniform(0, jitter_s), tick / 100))
        wall += 0.05 if 2000 <= tick < 3000 else 0.01
    kept = ClockDecimator().run(sorted(samples))
    assert len(kept) < len(samples) / 2

    factor = {int(r[3]): r[7] for r in _windows(kept)}

    assert set(factor) >= set(range(60))
    assert all(factor[s] == pytest.approx(0.2, abs=0.02) for s in range(20, 30))
    assert all(factor[s] == pytest.approx(1.0, abs=0.05) for s in range(60) if not 20 <= s < 30)


def test_no_clock_map_rows_give_no_rows():
    assert _windows([]) == []


def test_a_campaign_reads_the_view(campaign):
    # Each fixture run's clock runs at 1.25 and holds at 1.875 s for 0.2 s of wall time.
    rows = Engine([Scope(str(campaign))], workers=1).arrow(
        "SELECT config_name, run_id, sim_start, sim_span_s, wall_span_s, realtime_factor "
        "FROM run_rtf_view ORDER BY 1, 2, 3").to_pylist()
    assert {(r["config_name"], r["run_id"]) for r in rows} == {
        ("cfg-a", 0), ("cfg-a", 1), ("cfg-b", 0)}
    for r in rows:
        paused = 0.2 if r["sim_start"] == 1.0 else 0.0
        assert r["wall_span_s"] == pytest.approx(r["sim_span_s"] / 1.25 + paused)
        assert r["realtime_factor"] == pytest.approx(1.0 if paused else 1.25)


def test_describe_lists_the_view_with_its_column_notes(campaign):
    Engine([Scope(str(campaign))], workers=1).ensure(["clock_map"])
    (entry,) = [t for t in describe_data_db(str(campaign))["tables"]
                if t["table"] == "run_rtf_view"]
    assert entry["kind"] == "view" and entry["description"]
    assert {"realtime_factor", "sim_start"} <= set(entry["column_notes"])
