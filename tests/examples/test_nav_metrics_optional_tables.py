# Copyright (C) 2026 Frederik Pasch
#
# SPDX-License-Identifier: Apache-2.0

"""A run that recorded no recovery behaviours is still measurable.

``NavMetrics`` reads three recorded tables and treats them differently on purpose: the
collision oracle is refused when absent (a fabricated ``collided = 0`` is the single most
misleading value this plugin could write), clearance degrades to no value so the
extractor drops that margin, and the behaviour transitions are optional -- a run that needed
no recovery records none, and ``recovery_count`` is a QD measure rather than part of the
verdict. The transitions also mark the navigation's start, so a run without any has no
duration, in the same way a run without clearance has none: no value, not a number.

The third was written as a guard inside a generator expression::

    sum(1 for r in _rows(behaviour_csv) if behaviour_csv ...)

which guards nothing: the source expression is evaluated before any condition runs, so
``_rows(None)`` was called every time and raised ``AttributeError: 'NoneType' object has no
attribute 'exists'``. ``NavMetrics`` runs as ``search.postprocessing``, before each batch is
scored, so on a campaign whose bags carry no behaviour topic that aborted every batch -- and
the traceback named ``NoneType``, nowhere near the missing table.

Each run here carries its tables as its own files and no recording, so ``poses.csv`` is its
``poses`` table -- whose ``*_gt`` frame is its ``ground_truth_poses`` -- and
``rosbag2_collision.csv`` its ``rosbag2_collision`` table.
"""

import csv
import importlib.util
import pathlib

import pytest

from robovast_data import open_data
from tests.examples.nav_search_fixtures import derive, write_scenario_config
from tests.robovast_data.conftest import write_store

EXAMPLE = pathlib.Path(__file__).resolve().parents[2] / "configs" / "examples" / "nav_search"


def _module():
    if not (EXAMPLE / "search" / "nav_metrics.py").is_file():
        pytest.skip("nav_search example not present")
    spec = importlib.util.spec_from_file_location(
        "nav_metrics_under_test", EXAMPLE / "search" / "nav_metrics.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _metrics(module, run):
    """One run's metrics, read through the run's tables as a batch's step reads them."""
    return module._metrics_for_run(open_data(str(run)), run, "ground_truth_poses", (2.5, 0.0))


def _run_dir(tmp_path, *, clearance=True, collision=True, behaviours=False):
    campaign = tmp_path / "nav-2026-01-01-00000000"
    run = campaign / "c0" / "0"
    run.mkdir(parents=True)
    write_store(campaign, {"c0": {"runs": {0: "passed"}}})
    write_scenario_config(campaign / "c0", goal=(2.5, 0.0))
    (run / "poses.csv").write_text(
        "timestamp,frame,position.x,position.y\n"
        "0.0,base_link_gt,-2.5,0.0\n"
        "9.0,base_link_gt,2.4,0.0\n", encoding="utf-8")
    if collision:
        (run / "rosbag2_collision.csv").write_text("data\nfalse\n", encoding="utf-8")
    if clearance:
        (run / "rosbag2_clearance.csv").write_text("data\n0.42\n", encoding="utf-8")
    if behaviours:
        with open(run / "nav2_behaviors.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["timestamp", "behavior_name",
                                                        "status_name"])
            writer.writeheader()
            writer.writerow({"timestamp": 2.0, "behavior_name": "spin", "status_name": "RUNNING"})
            writer.writerow({"timestamp": 4.0, "behavior_name": "backup", "status_name": "RUNNING"})
            writer.writerow({"timestamp": 5.0, "behavior_name": "spin", "status_name": "SUCCEEDED"})
    return run


def test_a_run_without_a_behaviours_table_is_measured_with_no_recoveries(tmp_path):
    module = _module()
    run = _run_dir(tmp_path, behaviours=False)

    metrics = _metrics(module, run)

    assert metrics is not None
    assert metrics["recovery_count"] == 0
    assert metrics["min_clearance"] == 0.42
    # The transitions are also where the navigation's start is read from, so without them
    # the run has clearance and arrival but no duration.
    assert metrics["duration_s"] is None


def test_a_behaviours_table_is_still_counted_when_present(tmp_path):
    module = _module()
    run = _run_dir(tmp_path, behaviours=True)

    metrics = _metrics(module, run)

    assert metrics["recovery_count"] == 2      # the two RUNNING transitions, not the third
    assert metrics["duration_s"] == 3.0        # from the first transition to the last


def test_the_step_hands_over_a_metrics_row_for_such_a_run(tmp_path):
    """End to end through the step, as a batch's postprocessing calls it."""
    module = _module()
    run = _run_dir(tmp_path, behaviours=False)

    rows = derive(module.NavMetrics(), run.parent.parent)["nav_metrics"]

    assert rows[["config_name", "run_id"]].values.tolist() == [["c0", 0]]
    assert rows["recovery_count"].tolist() == [0]
    assert not (run / "nav_metrics.csv").exists(), "a step writes nothing into the run"


def test_the_recorded_tables_are_read_from_the_recording(tmp_path):
    """The decoder's fixture recording: its ``/collision`` topic is the collision table."""
    from tests.robovast_data.conftest import nav_campaign

    module = _module()
    run = nav_campaign(tmp_path / "nav-2026-01-01-00000000") / "cfg" / "0"

    metrics = _metrics(module, run)

    assert metrics is not None and metrics["collided"] == 1  # it records True twice
    assert metrics["min_clearance"] is None


def test_a_missing_collision_oracle_is_still_refused(tmp_path):
    """The distinction under test: optional is not the same as absent-and-fine. The
    collision table decides the verdict, so its absence must stay an error."""
    module = _module()
    run = _run_dir(tmp_path, collision=False)

    with pytest.raises(FileNotFoundError):
        _metrics(module, run)


def test_a_missing_clearance_table_still_leaves_an_empty_cell(tmp_path):
    module = _module()
    run = _run_dir(tmp_path, clearance=False)

    metrics = _metrics(module, run)

    assert metrics["min_clearance"] is None
