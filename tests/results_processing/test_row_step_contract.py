# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A step that hands rows over reads only what it is handed, so it gives the same rows
wherever its driver runs it: over the campaign, or over a part of it staged for a Job.

Each shipped row step is run twice -- over a campaign for one part's runs, and over that part
as a table-building pod stages it (``table_parts.part_skip``) -- and must give equal rows. A
step that reads anything else of the campaign than its arguments (its runs' tables, their
directories with their configuration's ``_config/``, the ``.vast``'s directory) fails here.
"""

import importlib.util
import pathlib

import pytest

from robovast.results_processing.postprocessing import StepData, _row_scopes, derive_step
from robovast.results_processing.table_parts import plan_parts, write_part
from robovast_decode.build import find_runs
from tests.examples.nav_search_fixtures import write_scenario_config
from tests.results_processing.test_table_parts import _stage
from tests.robovast_data.conftest import nav_campaign, write_store

EXAMPLES = pathlib.Path(__file__).resolve().parents[2] / "configs" / "examples"

_XML = """<root main_tree_to_execute="Main">
  <BehaviorTree ID="Main"><Sequence name="node_0"><Action name="node_1"/></Sequence>
  </BehaviorTree>
</root>
"""


def _example(path: pathlib.Path, cls: str):
    spec = importlib.util.spec_from_file_location(f"contract_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, cls)()


def _nav2_bt_tree(tmp_path):
    from robovast_nav.postprocessing import Nav2BtTree

    campaign = nav_campaign(tmp_path / "nav-2026-01-01-00000000",
                            runs=(("cfg", 0), ("cfg", 1), ("cfg-b", 0)))
    config = tmp_path / "config"
    (config / "files").mkdir(parents=True)
    (config / "files" / "bt.xml").write_text(_XML)
    return campaign, Nav2BtTree(), {"bt_xml": "files/bt.xml"}, config


def _nav_metrics(tmp_path):
    campaign = tmp_path / "nav-2026-01-01-00000000"
    runs = {"near": (1.0, 1.0), "far": (-1.5, 1.5)}
    for name, (gx, gy) in runs.items():
        for run_id in (0, 1):
            run = campaign / name / str(run_id)
            run.mkdir(parents=True)
            (run / "poses.csv").write_text("timestamp,frame,position.x,position.y\n"
                                           "0.0,base_link_gt,-2.5,0.0\n"
                                           f"9.0,base_link_gt,{gx - 0.1 * run_id},{gy}\n")
            (run / "rosbag2_collision.csv").write_text("data\nfalse\n")
            (run / "rosbag2_clearance.csv").write_text(f"data\n0.4{run_id}\n")
            (run / "test.xml").write_text("<testsuite/>")
        write_scenario_config(campaign / name, goal=(gx, gy))
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")
    write_store(campaign, {name: {"runs": {0: "passed", 1: "passed"}} for name in runs})
    step = _example(EXAMPLES / "nav_search" / "search" / "nav_metrics.py", "NavMetrics")
    return campaign, step, {}, EXAMPLES / "nav_search"


def _quad_metrics(tmp_path):
    campaign = tmp_path / "quad-2026-01-01-00000000"
    for name in ("c1", "c2"):
        for run_id in (0, 1):
            run = campaign / name / str(run_id)
            run.mkdir(parents=True)
            (run / "trajectory.csv").write_text("t,x,z,vx,vz,tilt\n0,0,5,0,-1,0.1\n"
                                                f"1,{0.1 * run_id},0,0,-0.5,0.2\n")
            (run / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")
    write_store(campaign, {name: {"runs": {0: "passed", 1: "passed"}} for name in ("c1", "c2")})
    step = _example(EXAMPLES / "quadrotor_landing" / "search" / "metrics.py", "QuadMetrics")
    return campaign, step, {}, EXAMPLES / "quadrotor_landing"


def _rows(step, campaign, keys, params, config_dir):
    # As a batch's driver hands them: the runs, and their tables only.
    runs = find_runs(str(campaign), keys=keys)
    handed = derive_step(step, type(step).__name__, dict(params),
                         StepData(_row_scopes(str(campaign), runs), {}, trace=False), runs,
                         str(config_dir), campaign.name)
    out = {}
    for table, rows in handed.items():
        frame = rows.to_pandas().drop(columns=["campaign_id"])
        out[table] = frame.sort_values(["config_name", "run_id"]).reset_index(drop=True)
    return out


@pytest.mark.parametrize("make", [_nav2_bt_tree, _nav_metrics, _quad_metrics],
                         ids=["nav2_bt_tree", "nav_metrics", "quad_metrics"])
def test_a_row_step_gives_the_same_rows_over_a_staged_part(tmp_path, make):
    campaign, step, params, config_dir = make(tmp_path)
    part = plan_parts(str(campaign), runs_per_part=2)[0]
    write_part(str(campaign), part)
    staged = _stage(campaign, part.name, tmp_path / "pod")
    over_campaign = _rows(step, campaign, part.runs, params, config_dir)
    over_part = _rows(step, staged, None, params, config_dir)
    assert set(over_campaign) == set(over_part) == set(step.outputs)
    for table, rows in over_campaign.items():
        assert len(rows), f"{table}: the step measured nothing to compare"
        assert rows.equals(over_part[table]), table
