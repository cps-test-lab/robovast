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
import yaml

from robovast_decode.build import available_tables, build
from robovast_decode.registry import ROQSIM_TOPICS
from robovast_decode.tables import read_manifest
from .conftest import run_table_file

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
    rows = pq.read_table(run_table_file(campaign, table, "cfg", 0)).to_pylist()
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


def test_a_stored_topic_a_handler_is_configured_for_is_read_from_the_recording(
        tmp_path, needs_converter):
    """``rosbags_to_csv`` naming ``/odom``, which the live bag left out: the table is the
    recording's, not an empty claim of the live bag's."""
    live = _campaign(tmp_path / "live", "rosbag2_live")
    full = _campaign(tmp_path / "full", "rosbag2_all")
    config = {"groups": [{"bag_dir": "rosbag2",
                          "plugins": [{"type": "to_csv", "topics": ["/odom"]}]}]}
    for campaign in (live, full):
        report = build(str(campaign), tables=["rosbag2_odom"], config=config)
        assert not report.failed and "cfg/0" in report.built.get("rosbag2_odom", []), report
    assert _rows(live, "rosbag2_odom") == _rows(full, "rosbag2_odom") != []


def test_while_the_live_bag_is_open_the_simulator_tables_wait_for_it(tmp_path, needs_converter):
    """Their span is the live bag's, which is not known until the recorder closes the bag: the
    tables fail by name meanwhile, and are built once it is closed."""
    live = _campaign(tmp_path / "live", "rosbag2_live")
    meta = live / "cfg" / "0" / "rosbag2" / "metadata.yaml"
    closed = meta.read_text()
    meta.unlink()
    report = build(str(live), tables=["rosbag2_odom"])
    assert "not closed" in report.failed["rosbag2_odom"]["cfg/0"]
    entry = read_manifest(str(live))[
        "tables"]["rosbag2_odom"]["runs"]["cfg/0"]
    assert not entry.get("complete") and "cfg/0/rosbag2" in entry["sources"]
    meta.write_text(closed)
    report = build(str(live), tables=["rosbag2_odom"])
    assert not report.failed and len(_rows(live, "rosbag2_odom")) == 150


def test_on_a_bag_recorded_on_wall_time_the_rows_are_on_its_clock(tmp_path, needs_converter):
    """``use_sim_time: false``: the simulator tables' ``timestamp`` is the wall time of the step,
    as the stack's tables of the run are on the recorder's wall clock, and the span is the
    bag's mapped onto sim time."""
    wall = _campaign(tmp_path / "wall", "rosbag2_live_wall")
    full = _campaign(tmp_path / "full", "rosbag2_all")
    for campaign in (wall, full):
        assert not build(str(campaign), tables=["rosbag2_odom"]).failed
    info = yaml.safe_load((FIXTURE / "rosbag2_live_wall" / "metadata.yaml").read_text())[
        "rosbag2_bagfile_information"]
    start = info["starting_time"]["nanoseconds_since_epoch"]
    stop = start + info["duration"]["nanoseconds"]
    rows = _rows(wall, "rosbag2_odom")
    assert rows and all(start - 10**6 <= r["timestamp"] <= stop + 10**6 for r in rows)
    stamps = [r["timestamp"] for r in rows]
    assert stamps == sorted(stamps)
    def other(rs):
        return [{k: v for k, v in r.items() if k != "timestamp"} for r in rs]
    assert other(rows) == other(_rows(full, "rosbag2_odom"))


def _with_map(bag: Path) -> None:
    """Give *bag* a localiser's ``map -> odom`` on ``/tf_static``, as the stack would publish
    it, in a second segment of the bag."""
    from mcap.writer import Writer
    from rosbags.typesys import Stores, get_typestore
    store = get_typestore(Stores.ROS2_JAZZY)
    types = store.types
    msg = types["tf2_msgs/msg/TFMessage"](transforms=[types["geometry_msgs/msg/TransformStamped"](
        header=types["std_msgs/msg/Header"](stamp=types["builtin_interfaces/msg/Time"](sec=0, nanosec=0),
                                        frame_id="map"),
        child_frame_id="odom",
        transform=types["geometry_msgs/msg/Transform"](
            translation=types["geometry_msgs/msg/Vector3"](x=1.0, y=2.0, z=0.0),
            rotation=types["geometry_msgs/msg/Quaternion"](x=0.0, y=0.0, z=0.0, w=1.0)))])
    data = bytes(store.serialize_cdr(msg, "tf2_msgs/msg/TFMessage"))
    info_path = bag / "metadata.yaml"
    doc = yaml.safe_load(info_path.read_text())
    info = doc["rosbag2_bagfile_information"]
    start = info["starting_time"]["nanoseconds_since_epoch"]
    name = f"{bag.name}_1.mcap"
    with open(bag / name, "wb") as fh:
        writer = Writer(fh)
        writer.start(profile="ros2", library="test")
        sid = writer.register_schema("tf2_msgs/msg/TFMessage", "ros2msg",
                                     store.generate_msgdef("tf2_msgs/msg/TFMessage")[0].encode())
        cid = writer.register_channel("/tf_static", "cdr", sid, {})
        writer.add_message(cid, start, data, start)
        writer.finish()
    info["relative_file_paths"].append(name)
    info["topics_with_message_count"].append({"message_count": 1, "topic_metadata": {
        "name": "/tf_static", "type": "tf2_msgs/msg/TFMessage", "serialization_format": "cdr"}})
    info_path.write_text(yaml.safe_dump(doc))


def test_poses_from_the_live_tf_beside_tables_from_the_recording(tmp_path, needs_converter):
    """The bridge's ``/tf`` stays in the live bag beside the stack's: ``poses`` is the same from
    a live bag that leaves the simulator's topics to the recording as from the full one."""
    live = _campaign(tmp_path / "live", "rosbag2_live")
    full = _campaign(tmp_path / "full", "rosbag2_all")
    for campaign in (live, full):
        _with_map(campaign / "cfg" / "0" / "rosbag2")
        report = build(str(campaign), tables=["poses", "rosbag2_odom"])
        assert not report.failed, report.failed
    def key(r):
        return (r["frame"], r["stamp"] or 0.0, r["timestamp"])
    poses = sorted(_rows(live, "poses"), key=key)
    assert poses == sorted(_rows(full, "poses"), key=key)
    assert {r["frame"] for r in poses} >= {"odom", "base_link"}
    assert _rows(live, "rosbag2_odom") == _rows(full, "rosbag2_odom")


REBUILT = Path(__file__).parent / "fixtures" / "bridge_run_rebuilt"


def test_a_topic_the_recording_keeps_as_rebuilt_is_its_table_drawn_again(tmp_path, monkeypatch,
                                                                       needs_converter):
    """``/rear/scan`` costs more than a recording stores, so roqsim keeps it as rebuilt: its
    table is drawn again from the recorded state, the rows the bag of every topic gives."""
    from roqsim.recording import Recording

    # The world rebuilt from the fixture's copy, here, rather than from where it was recorded.
    world = tmp_path / "world"
    world.mkdir()
    for name in ("w.yaml", "s.xml"):
        shutil.copy(REBUILT / name, world / name)
    build_world = Recording.build
    monkeypatch.setattr(Recording, "build", lambda self, target=None, **kw: build_world(
        self, target or str(world / "w.yaml"), **kw))
    campaigns = {}
    for name, bag in (("full", "rosbag2_all"), ("live", "rosbag2_live")):
        run = tmp_path / name / "cfg" / "0"
        (run / "roqsim_bag").mkdir(parents=True)
        shutil.copy(REBUILT / "roqsim.mcap", run / "roqsim_bag" / "roqsim.mcap")
        shutil.copytree(REBUILT / bag, run / "rosbag2")
        (run / "test.xml").write_text("<testsuite/>")
        (tmp_path / name / "_transient").mkdir()
        (tmp_path / name / "_transient" / "job_links.yaml").write_text("{}\n")
        campaigns[name] = tmp_path / name
    assert available_tables(str(campaigns["live"]))["rosbag2_rear_scan"]["runs"] == 1
    for campaign in campaigns.values():
        report = build(str(campaign), tables=["rosbag2_rear_scan"])
        assert not report.failed, report.failed
    rows = _rows(campaigns["live"], "rosbag2_rear_scan")
    assert rows == _rows(campaigns["full"], "rosbag2_rear_scan") != []
    assert _recording(campaigns["live"])[(ROQSIM_TOPICS, "/rear/scan")]["messages"] == len(rows)


def test_a_recording_never_closed_fails_the_tables_the_live_bag_left_out_to_it(tmp_path):
    """A run stopped while roqsim recorded leaves its recording without a footer: nothing can be
    listed from it, but the live bag still left /odom and /scan out to it, so their tables are
    named and fail saying why, rather than the run having none."""
    live = _campaign(tmp_path / "live", "rosbag2_live")
    recording = live / "cfg" / "0" / "roqsim_bag" / "roqsim.mcap"
    data = recording.read_bytes()
    recording.write_bytes(data[:len(data) // 2])
    (live / "cfg" / "_config").mkdir(parents=True)
    (live / "cfg" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"},
                     {"topic": "/scan", "type": "sensor_msgs/msg/LaserScan",
                      "given_as": "stored"}]}}))
    tables = available_tables(str(live))
    for table in SIMULATOR_TABLES:
        assert tables[table]["runs"] == 1
    report = build(str(live))
    for table in SIMULATOR_TABLES:
        assert "was not closed" in report.failed[table]["cfg/0"]


@pytest.mark.parametrize("bag", ["rosbag2_live", "rosbag2_live_wall"])
def test_a_damaged_recording_fails_its_tables_by_name(tmp_path, needs_converter, bag):
    """The recording ends as a finished one does, but nothing before its footer can be read:
    the build does not stop, and the tables of the topics the live bag left out to it fail,
    each naming the file and why -- also where a live bag on wall time is mapped through the
    recording's clock."""
    live = _campaign(tmp_path / "live", bag)
    recording = live / "cfg" / "0" / "roqsim_bag" / "roqsim.mcap"
    data = bytearray(recording.read_bytes())
    footer = len(data) - 8 - 29                      # the footer record and the closing magic
    data[8:footer] = b"\xff" * (footer - 8)          # all between the magic and the footer
    recording.write_bytes(bytes(data))
    (live / "cfg" / "_config").mkdir(parents=True)
    (live / "cfg" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"}]}}))
    report = build(str(live), tables=["rosbag2_odom"])
    assert "roqsim.mcap" in report.failed["rosbag2_odom"]["cfg/0"]
