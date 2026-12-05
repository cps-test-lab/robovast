# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The tables of the simulator's topics, read from roqsim's recording where the run's bag does
not hold them.

The ``bridge_run`` fixture (``fixtures/make_bridge_run.py``) is one recording and three bags of
it: every topic, only what a recorder keeps once the recording gives the rest, and that over a
shorter span.
"""

import shutil
import sys
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from robovast_decode.build import available_tables, build
from robovast_decode.registry import ROQSIM_TOPICS

FIXTURE = Path(__file__).parent / "fixtures" / "bridge_run"
SIMULATOR_TABLES = ["rosbag2_odom", "rosbag2_scan"]


def _campaign(root: Path, bag: str) -> Path:
    run = root / "cfg" / "0"
    (run / "roqsim_bag").mkdir(parents=True)
    shutil.copy(FIXTURE / "roqsim.mcap", run / "roqsim_bag" / "roqsim.mcap")
    shutil.copytree(FIXTURE / bag, run / "rosbag2")
    (run / "test.xml").write_text("<testsuite/>")
    (root / "_transient").mkdir()
    (root / "_transient" / "job_links.yaml").write_text("{}\n")
    return root


def _rows(campaign: Path, table: str, columns=None) -> list:
    rows = pq.read_table(campaign / ".cache" / "tables" / table / "cfg" / "0.parquet").to_pylist()
    drop = {"campaign_id", "config_name", "run_id"}
    return [{k: v for k, v in r.items() if k not in drop and (columns is None or k in columns)}
            for r in rows]


def _recording(campaign: Path) -> dict:
    return {(r["recording"], r["topic"]): r for r in _rows(campaign, "_recording")}


@pytest.fixture
def needs_converter():
    pytest.importorskip("roqsim_ros_messages.export")
    from roqsim_ros_messages.export import Export
    if not hasattr(Export, "messages"):
        pytest.skip("roqsim_ros_messages without Export.messages")


def test_a_simulator_topic_the_bag_lacks_is_its_table_read_from_the_recording(
        tmp_path, needs_converter):
    full = _campaign(tmp_path / "full", "rosbag2_all")
    live = _campaign(tmp_path / "live", "rosbag2_live")
    for campaign in (full, live):
        report = build(str(campaign), tables=SIMULATOR_TABLES)
        assert not report.failed, report.failed
    for table in SIMULATOR_TABLES:
        assert _rows(live, table) == _rows(full, table) != []
    recording = _recording(live)
    assert recording[(ROQSIM_TOPICS, "/odom")]["table"] == "rosbag2_odom"
    assert recording[(ROQSIM_TOPICS, "/odom")]["messages"] == 150


def test_a_topic_the_bag_holds_is_read_from_the_bag(tmp_path, needs_converter):
    full = _campaign(tmp_path / "full", "rosbag2_all")
    build(str(full), tables=SIMULATOR_TABLES)
    recording = _recording(full)
    assert recording[("rosbag2", "/odom")]["table"] == "rosbag2_odom"
    assert (ROQSIM_TOPICS, "/odom") not in recording


def test_the_rows_are_cut_to_the_span_the_bag_covers(tmp_path, needs_converter):
    late = _campaign(tmp_path / "late", "rosbag2_late")
    assert not build(str(late), tables=["rosbag2_odom"]).failed
    stamps = [r["timestamp"] for r in _rows(late, "rosbag2_odom")]
    assert stamps and min(stamps) >= 1_000_000_000 - 1 and max(stamps) <= 2_000_000_001
    assert len(stamps) == 50                                  # 50 Hz on the odd 10 ms steps


def test_the_tables_are_listed_without_the_converter(tmp_path, monkeypatch):
    live = _campaign(tmp_path / "live", "rosbag2_live")
    monkeypatch.setitem(sys.modules, "roqsim_ros_messages", None)
    tables = available_tables(str(live))
    for table in SIMULATOR_TABLES:
        assert tables[table]["runs"] == 1


def test_without_the_converter_each_table_fails_by_name(tmp_path, monkeypatch):
    live = _campaign(tmp_path / "live", "rosbag2_live")
    monkeypatch.setitem(sys.modules, "roqsim_ros_messages", None)
    monkeypatch.setitem(sys.modules, "roqsim_ros_messages.export", None)
    report = build(str(live), tables=SIMULATOR_TABLES)
    for table in SIMULATOR_TABLES:
        assert "roqsim_ros_messages" in report.failed[table]["cfg/0"]


def test_a_topic_the_live_bag_left_out_is_named_with_how_to_get_it(tmp_path):
    import yaml
    from robovast.common.execution import RECORDING_CONFIG_FILE
    from robovast_decode.recording_topics import RECORDING_CONFIG, left_out, left_out_note
    assert RECORDING_CONFIG == RECORDING_CONFIG_FILE
    (tmp_path / "goal-1" / "_config").mkdir(parents=True)
    (tmp_path / "goal-1" / "_config" / RECORDING_CONFIG).write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "given_as": "stored"}, {"topic": "/cam"}]}}))
    assert left_out(str(tmp_path), "goal-1") == {"/odom": "stored", "/cam": "on_demand"}
    assert left_out(str(tmp_path), "goal-2") == {}
    note = left_out_note(str(tmp_path), "goal-1", "goal-1/0", "/cam", {})
    assert "only while subscribed" in note and "--bags mcap --run goal-1/0" in note
    assert left_out_note(str(tmp_path), "goal-1", "goal-1/0", "/odom", {"/odom": "x"}) is None
    assert left_out_note(str(tmp_path), "goal-1", "goal-1/0", "/other", {}) is None
