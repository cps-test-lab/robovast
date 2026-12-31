# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""``nav2_bt_tree``: nav2's transition log joined with its BT XML into a ``behaviors`` table.

The transitions are the decoder fixture recording's ``/behavior_tree_log``, read as the
``nav2_behavior_tree`` table; what the step hands over is each run's ``nav2_behaviors`` rows,
which the campaign's end keeps as each run's ``nav2_behaviors.csv``.
"""

import pytest

from robovast.results_processing.postprocessing import StepData, derive_step
from robovast_data import Campaign, Scope
from robovast_decode.build import find_runs
from robovast_nav.postprocessing import Nav2BtTree
from tests.robovast_data.conftest import nav_campaign, write_store

#: Two of the three node names the fixture log carries, so one is name drift.
_XML = """<root main_tree_to_execute="Main">
  <BehaviorTree ID="Main">
    <Sequence name="node_0">
      <Action name="node_1"/>
    </Sequence>
  </BehaviorTree>
</root>
"""


@pytest.fixture(name="campaign")
def _campaign(tmp_path):
    root = nav_campaign(tmp_path / "nav-2026-01-01-00000000", runs=(("cfg", 0), ("cfg", 1)))
    config = tmp_path / "config"
    (config / "files").mkdir(parents=True)
    (config / "files" / "bt.xml").write_text(_XML)
    return root, config


def _derive(root, config, reported=None, **params):
    runs = find_runs(str(root))
    data = StepData([Scope(str(root))], {}, (reported if reported is not None else []).append)
    handed = derive_step(Nav2BtTree(), "nav2_bt_tree", params, data, runs, str(config),
                         root.name)
    return handed["nav2_behaviors"].to_pandas()


def test_each_run_gets_its_tree_as_the_nav2_behaviors_table(campaign):
    root, config = campaign
    reported = []
    rows = _derive(root, config, reported, bt_xml="files/bt.xml")
    assert sorted(set(rows["run_id"])) == [0, 1]
    assert any("name drift" in line for line in reported), "drift is said where the pass says"

    behaviors = rows[(rows["config_name"] == "cfg") & (rows["run_id"] == 0)]
    raw = Campaign(str(root)).table("nav2_behavior_tree", config="cfg", run=0)
    assert set(behaviors["behavior_name"]) == {"node_0", "node_1"}
    assert set(behaviors.loc[behaviors["behavior_name"] == "node_1", "parent_id"]) == {0}
    baseline = behaviors[behaviors["status_name"] == "INVALID"]
    assert len(baseline) >= 2 and baseline["timestamp"].min() == raw["timestamp"].min()
    ticked = raw["node_name"].isin(["node_0", "node_1"]) & raw["current_status"].str.upper(
    ).isin(["RUNNING", "SUCCESS", "FAILURE"])
    assert (behaviors["status_name"] != "INVALID").sum() == ticked.sum() > 0
    assert not list(root.glob("*/*/nav2_behaviors.csv")), "a step writes nothing into a run"


def test_a_campaign_without_the_log_is_refused_by_name(tmp_path):
    root = tmp_path / "nav-2026-01-01-00000000"
    (root / "cfg" / "0").mkdir(parents=True)
    write_store(root, {"cfg": {"runs": {0: "passed"}}})
    (tmp_path / "bt.xml").write_text(_XML)
    with pytest.raises(LookupError, match="nav2_behavior_tree"):
        _derive(root, tmp_path, bt_xml="bt.xml")


def test_bt_xml_is_required(campaign):
    root, config = campaign
    with pytest.raises(ValueError, match="bt_xml"):
        _derive(root, config)


@pytest.mark.parametrize("param", ["file", "force"])
def test_a_parameter_the_step_does_not_take_is_refused_by_name(campaign, param):
    root, config = campaign
    with pytest.raises(TypeError, match=param):
        _derive(root, config, bt_xml="files/bt.xml", **{param: "x"})


def test_the_bt_xml_is_staged_where_the_campaigns_end_reads_it(campaign):
    _root, config = campaign
    assert Nav2BtTree().get_files_to_copy(str(config), {"bt_xml": "files/bt.xml"}) == [
        "files/bt.xml"]
    assert Nav2BtTree().get_files_to_copy(str(config), {"bt_xml": "missing.xml"}) == []


def test_validation_refuses_a_parameter_the_step_does_not_take_by_name(tmp_path):
    from robovast.common.config_validation import _postprocessing_problems

    problems = _postprocessing_problems(
        [{"nav2_bt_tree": {"bt_xml": "bt.xml", "file": "x.csv", "force": True}}],
        str(tmp_path), "search.postprocessing", rows_only=True)
    named = sorted(str(p) for p in problems)
    assert len(named) == 2
    assert "'file'" in named[0] and "'force'" in named[1]
    assert _postprocessing_problems([{"nav2_bt_tree": {"bt_xml": "bt.xml"}}], str(tmp_path),
                                    "results_processing.postprocessing") == []


def test_the_campaigns_end_writes_the_steps_own_earlier_files_anew(campaign):
    """A campaign whose runs hold the step's files without a mark or record of them."""
    from robovast.results_processing.postprocessing import run_postprocessing

    root, _config = campaign
    (root / "_config" / "files").mkdir(parents=True)
    (root / "_config" / "files" / "bt.xml").write_text(_XML)
    (root / "_config" / "campaign.vast").write_text(
        "version: 7\nexecution:\n  containers: {}\nresults_processing:\n  postprocessing:\n"
        "  - nav2_bt_tree: {bt_xml: files/bt.xml}\n")
    header = "timestamp,behavior_name,behavior_id,parent_id,status,status_name,class_name"
    for run in ("0", "1"):
        (root / "cfg" / run / "nav2_behaviors.csv").write_bytes(f"{header}\r\n".encode())
    ok, message = run_postprocessing(str(root.parent), campaign=root.name, skip_metadata=True)
    assert ok, message
    for run in (0, 1):
        assert len(Campaign(str(root)).table("nav2_behaviors", config="cfg", run=run)) > 0
