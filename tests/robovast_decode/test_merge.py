# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A run's live bag and the simulator's part written from its recording, merged into one bag.

``fixtures/bridge_run`` holds the bag of every topic the run's bridge published (``rosbag2_all``)
and the one a recorder keeps once the recording gives the rest (``rosbag2_live``: ``/tf`` and
``/clock``, both also the bridge's). Merging the second with the first must give the first.
"""

import json
import shutil
import struct
from pathlib import Path

import pytest
import yaml

from robovast_decode.cli import main
from robovast_decode.decode import segments
from robovast_decode.definitions import SIDECAR_NAME
from robovast_decode.framing import McapTail, Message
from robovast_decode.merge import merge_bags, simulator_part

FIXTURE = Path(__file__).parent / "fixtures" / "bridge_run"


def _messages(bag: Path) -> list:
    out = []
    for path in segments(str(bag)):
        tail = McapTail(path)
        for record in tail.read():
            if isinstance(record, Message):
                out.append((record.log_time, tail.channels[record.channel_id].topic,
                            bytes(record.data)))
    return out


def test_the_live_bag_and_the_simulators_part_merge_into_the_whole_bag(tmp_path):
    counts = merge_bags(str(FIXTURE / "rosbag2_live"), str(FIXTURE / "rosbag2_all"),
                        str(tmp_path / "merged"))
    whole = _messages(FIXTURE / "rosbag2_all")
    assert sorted(_messages(tmp_path / "merged")) == sorted(whole)
    assert counts == {t: sum(1 for _, topic, _ in whole if topic == t)
                      for t in {topic for _, topic, _ in whole}}
    info = yaml.safe_load((tmp_path / "merged" / "metadata.yaml").read_text())
    info = info["rosbag2_bagfile_information"]
    assert info["message_count"] == len(whole)
    assert info["relative_file_paths"] == ["merged_0.mcap"]
    assert {t["topic_metadata"]["name"] for t in info["topics_with_message_count"]} == set(counts)


def _tf_cdr(pairs) -> bytes:
    """A tf2_msgs/msg/TFMessage of identity transforms between *pairs*, in CDR."""
    from rosbags.typesys import Stores, get_typestore
    store = get_typestore(Stores.ROS2_JAZZY)
    types = store.types
    stamp = types["builtin_interfaces/msg/Time"](sec=1, nanosec=0)
    identity = types["geometry_msgs/msg/Transform"](
        translation=types["geometry_msgs/msg/Vector3"](x=0.0, y=0.0, z=0.0),
        rotation=types["geometry_msgs/msg/Quaternion"](x=0.0, y=0.0, z=0.0, w=1.0))
    msg = types["tf2_msgs/msg/TFMessage"](transforms=[
        types["geometry_msgs/msg/TransformStamped"](
            header=types["std_msgs/msg/Header"](stamp=stamp, frame_id=parent),
            child_frame_id=child, transform=identity)
        for parent, child in pairs])
    return bytes(store.serialize_cdr(msg, "tf2_msgs/msg/TFMessage"))


def _write_bag(bag: Path, messages, split_name=None) -> Path:
    """A one-file rosbag2 bag of ``(log_time, topic, type, cdr)`` messages, or
    ``(log_time, topic, type, cdr, publish_time)``."""
    from mcap.writer import Writer
    from rosbags.typesys import Stores, get_typestore
    store = get_typestore(Stores.ROS2_JAZZY)
    bag.mkdir(parents=True, exist_ok=True)
    path = bag / (split_name or f"{bag.name}_0.mcap")
    with open(path, "wb") as fh:
        writer = Writer(fh)
        writer.start(profile="ros2", library="test")
        channels = {}
        for log_time, topic, mtype, data, *publish in messages:
            if topic not in channels:
                text = store.generate_msgdef(mtype)[0]
                sid = writer.register_schema(mtype, "ros2msg", text.encode())
                channels[topic] = writer.register_channel(topic, "cdr", sid, {})
            writer.add_message(channels[topic], log_time, data,
                               publish[0] if publish else log_time)
        writer.finish()
    return bag


def test_on_the_shared_tf_only_messages_wholly_the_bridges_are_dropped(tmp_path):
    tf = "tf2_msgs/msg/TFMessage"
    live = _write_bag(tmp_path / "live", [
        (1, "/tf", tf, _tf_cdr([("odom", "base_link")])),                  # the bridge's
        (2, "/tf", tf, _tf_cdr([("map", "odom")])),                        # the localiser's
        (3, "/tf", tf, _tf_cdr([("odom", "base_link"), ("map", "odom")])),  # both
    ])
    rebuilt = _write_bag(tmp_path / "rebuilt", [(1, "/tf", tf, _tf_cdr([("odom", "base_link")]))])
    merge_bags(str(live), str(rebuilt), str(tmp_path / "merged"))
    got = [(t, data) for t, topic, data in _messages(tmp_path / "merged")]
    assert [t for t, _ in got] == [1, 2, 3]
    assert got[0][1] == _tf_cdr([("odom", "base_link")])


def test_at_one_log_time_the_simulators_message_comes_first(tmp_path):
    u32 = "std_msgs/msg/UInt32"
    live = _write_bag(tmp_path / "live", [(5, "/stack", u32, b"\0\1\0\0" + struct.pack("<I", 1))])
    rebuilt = _write_bag(tmp_path / "rebuilt",
                         [(5, "/sim", u32, b"\0\1\0\0" + struct.pack("<I", 2))])
    merge_bags(str(live), str(rebuilt), str(tmp_path / "merged"))
    assert [topic for _, topic, _ in _messages(tmp_path / "merged")] == ["/sim", "/stack"]


def test_a_split_live_bag_is_read_in_numeric_order(tmp_path):
    u32 = "std_msgs/msg/UInt32"
    live = tmp_path / "live"
    for index, t in ((10, 30), (2, 20)):
        _write_bag(live, [(t, "/stack", u32, b"\0\1\0\0" + struct.pack("<I", t))],
                   split_name=f"live_{index}.mcap")
    rebuilt = _write_bag(tmp_path / "rebuilt",
                         [(25, "/sim", u32, b"\0\1\0\0" + struct.pack("<I", 0))])
    merge_bags(str(live), str(rebuilt), str(tmp_path / "merged"))
    assert [t for t, _, _ in _messages(tmp_path / "merged")] == [20, 25, 30]


def test_the_live_definitions_are_kept_and_the_bag_says_what_its_frames_are(tmp_path):
    live = tmp_path / "live"
    shutil.copytree(FIXTURE / "rosbag2_live", live)
    (live / SIDECAR_NAME).write_text(json.dumps({"my_msgs/msg/Thing": "int32 a\n"}))
    record = {"gl": {"run": [{"device": "llvmpipe"}], "rebuild": [{"device": "llvmpipe"}],
                     "same_device": True},
              "topics": [{"topic": "/cam/image", "source": "rebuilt", "messages": 3},
                         {"topic": "/cam/depth", "source": "rebuilt", "messages": 3},
                         {"topic": "/odom", "source": "stored", "messages": 9}]}
    (tmp_path / "record.json").write_text(json.dumps(record))
    (tmp_path / "recording.config").write_text(yaml.safe_dump({"ros2": {"left_out": [
        {"topic": "/cam/image", "type": "sensor_msgs/msg/Image", "given_as": "rebuilt"},
        {"topic": "/cam/depth", "type": "sensor_msgs/msg/Image", "given_as": "on_demand"}]}}))
    assert main(["merge", str(live), str(FIXTURE / "rosbag2_all"), str(tmp_path / "merged"),
                 "--record", str(tmp_path / "record.json"),
                 "--recording-config", str(tmp_path / "recording.config")]) == 0
    sidecar = json.loads((tmp_path / "merged" / SIDECAR_NAME).read_text())
    assert sidecar["my_msgs/msg/Thing"] == "int32 a\n" and "nav_msgs/msg/Odometry" in sidecar
    custom = yaml.safe_load((tmp_path / "merged" / "metadata.yaml").read_text())[
        "rosbag2_bagfile_information"]["custom_data"]
    assert custom["robovast.frames./cam/image"] == "run"
    assert custom["robovast.frames./cam/depth"] == "as_run_would"


def test_a_recording_config_without_the_record_it_labels_is_refused(tmp_path, capsys):
    (tmp_path / "recording.config").write_text("ros2: {}\n")
    with pytest.raises(SystemExit) as exc:
        main(["merge", str(FIXTURE / "rosbag2_live"), str(FIXTURE / "rosbag2_all"),
              str(tmp_path / "merged"), "--recording-config", str(tmp_path / "recording.config")])
    assert exc.value.code == 2
    assert "--record" in capsys.readouterr().err
    assert not (tmp_path / "merged").exists()


@pytest.mark.parametrize("same, label", [(False, "rerendered"), (None, "unknown")])
def test_frames_drawn_elsewhere_or_unknowably_say_so(same, label):
    record = {"gl": {"run": [{"device": "a"}], "rebuild": [{"device": "b"}], "same_device": same},
              "topics": [{"topic": "/cam/image", "source": "rebuilt", "messages": 1}]}
    custom = simulator_part(record, {"/cam/image": "rebuilt"})
    assert custom["robovast.frames./cam/image"] == label
    assert ("robovast.frames.devices" in custom) == (same is False)


@pytest.mark.parametrize("same, given_as, label", [
    (True, "rebuilt", "run"), (True, "on_demand", "as_run_would"),
    (False, "rebuilt", "rerendered"), (None, "rebuilt", "unknown")])
def test_the_bag_says_what_its_frames_were_drawn_on_whichever_label(same, given_as, label):
    row = {"backend": "osmesa", "device": "llvmpipe", "software": True, "threads": 1}
    record = {"gl": {"run": [dict(row, threads=None)], "rebuild": [row], "same_device": same},
              "topics": [{"topic": "/cam/image", "source": "rebuilt", "messages": 1}]}
    custom = simulator_part(record, {"/cam/image": given_as})
    assert custom["robovast.frames./cam/image"] == label
    assert json.loads(custom["robovast.frames.renderer"]) == [row]
    # Nothing drawn, nothing to say.
    record["topics"][0]["messages"] = 0
    assert "robovast.frames.renderer" not in simulator_part(record, {"/cam/image": given_as})


def test_a_merge_never_writes_over_a_bag(tmp_path):
    (tmp_path / "merged").mkdir()
    (tmp_path / "merged" / "x").write_text("")
    with pytest.raises(FileExistsError):
        merge_bags(str(FIXTURE / "rosbag2_live"), str(FIXTURE / "rosbag2_all"),
                   str(tmp_path / "merged"))


def test_on_a_bag_recorded_on_wall_time_the_simulators_part_is_put_on_its_clock(tmp_path):
    """The rebuilt part logs sim time, a wall-time live bag the recorder's clock: merged on one
    clock, every message's log time and the bag's span are the live bag's."""
    from robovast_decode.build import bag_clock
    live = FIXTURE / "rosbag2_live_wall"
    clock = bag_clock(str(live), str(FIXTURE))
    rebuilt = tmp_path / "rebuilt"
    rebuilt.mkdir()
    for path in (FIXTURE / "rosbag2_all").iterdir():
        if path.suffix == ".mcap" or path.name == "metadata.yaml":
            shutil.copy(path, rebuilt / path.name)
    merge_bags(str(live), str(rebuilt), str(tmp_path / "merged"), clock=clock)
    merged = _messages(tmp_path / "merged")
    times = [t for t, _, _ in merged]
    wall = {topic: [t for t, top, _ in _messages(live) if top == topic] for topic in ("/clock",)}
    assert times == sorted(times)
    assert min(times) >= min(wall["/clock"]) - 10**7 and max(times) <= max(wall["/clock"]) + 10**7
    info = yaml.safe_load((tmp_path / "merged" / "metadata.yaml").read_text())[
        "rosbag2_bagfile_information"]
    assert info["starting_time"]["nanoseconds_since_epoch"] == min(times)
    assert info["duration"]["nanoseconds"] == max(times) - min(times)
    assert {topic for _, topic, _ in merged} >= {"/odom", "/scan", "/tf", "/clock"}


def test_a_wall_time_live_bag_without_the_runs_recording_is_refused_by_name(tmp_path, capsys):
    """Merged as it is, the wall-time live bag and the sim-time part would interleave as if on
    one clock; the merge says what it lacks and writes nothing."""
    out = tmp_path / "merged"
    assert main(["merge", str(FIXTURE / "rosbag2_live_wall"), str(FIXTURE / "rosbag2_all"),
                 str(out)]) == 2
    err = capsys.readouterr().err
    assert "wall time" in err and "--recording" in err
    assert not any(out.glob("*.mcap"))


def test_each_message_keeps_its_publish_time(tmp_path):
    """A live recorder logs a message when it receives it and keeps when it was sent: the
    merged bag keeps the sending time, not the log time in its place."""
    u32 = "std_msgs/msg/UInt32"
    live = _write_bag(tmp_path / "live", [(50, "/stack", u32, b"\0\1\0\0" + struct.pack("<I", 1),
                                           42)])
    rebuilt = _write_bag(tmp_path / "rebuilt",
                         [(40, "/sim", u32, b"\0\1\0\0" + struct.pack("<I", 2))])
    merge_bags(str(live), str(rebuilt), str(tmp_path / "merged"))
    published = {}
    for path in segments(str(tmp_path / "merged")):
        tail = McapTail(path)
        for record in tail.read():
            if isinstance(record, Message):
                published[tail.channels[record.channel_id].topic] = (record.log_time,
                                                                     record.publish_time)
    assert published == {"/stack": (50, 42), "/sim": (40, 40)}
