# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A campaign directory assembled from the ``nav_run`` fixture recording, and one from a
recording in roqsim's own shape."""

import json
import os
import shutil
from pathlib import Path

import pytest
import yaml

FIXTURE = Path(__file__).parent / "fixtures" / "nav_run"

#: The decoder configuration the fixture's expected tables were produced with.
NAV_CONFIG = {"groups": [
    {"bag_dir": "rosbag2", "plugins": [
        {"type": "tf_to_csv", "frames": "all", "require": ["base_link", "robot_gt"]},
        {"type": "nav2_bt_to_csv"},
        {"type": "costmap_to_csv", "topics": ["/global_costmap/costmap"]},
        {"type": "to_csv", "topics": ["/collision", "/scan"]},
        {"type": "action_to_csv", "action": "navigate_to_pose"}]},
    {"bag_dir": "logs/rosout_bag", "plugins": [
        {"type": "rosout_to_csv"}, {"type": "clock_to_csv"}]}]}


def make_campaign(root: Path, runs=(("cfg", 0),), shared_job=False, verdict=True) -> Path:
    """A campaign whose every run carries the fixture recording and its job's.

    Jobs are linked the way a campaign links them before any job has ended: through
    ``_transient/job_links.yaml`` alone, with no ``job`` symlink beside the run.
    """
    links = {}
    for i, (config, run_id) in enumerate(runs):
        run = root / config / str(run_id)
        run.mkdir(parents=True)
        shutil.copytree(FIXTURE / "0" / "rosbag2", run / "rosbag2")
        job = root / "_jobs" / ("job-0" if shared_job else f"job-{i}")
        if not (job / "logs" / "rosout_bag").exists():
            (job / "logs").mkdir(parents=True, exist_ok=True)
            shutil.copytree(FIXTURE / "0" / "logs" / "rosout_bag", job / "logs" / "rosout_bag")
        links[f"{config}/{run_id}/job"] = os.path.relpath(job, run)
        if verdict:
            (run / "test.xml").write_text("<testsuite/>")
    (root / "_transient").mkdir(parents=True, exist_ok=True)
    (root / "_transient" / "job_links.yaml").write_text(yaml.safe_dump(links))
    return root


@pytest.fixture
def campaign(tmp_path) -> Path:
    return make_campaign(tmp_path / "nav-2026-01-01-00000000")


# -- roqsim's own recording -------------------------------------------------------------------

#: What the fixture recording holds: the bodies and joints, the sample rate as ``[num, den]``,
#: and the wall clock it starts at.
ROQSIM_BODIES = ("robot", "box", "shelf")
ROQSIM_JOINTS = ("wheel_left", "wheel_right")
ROQSIM_FPS = (50, 1)
ROQSIM_SAMPLES = 50
ROQSIM_WALL_START = 1_786_224_804.0
#: The recording's provenance as roqsim writes it at start; the closing record adds to it.
ROQSIM_META = {
    "format_version": 3, "seed": 7, "episode": 0, "world": "worlds/open_space.yaml",
    "overrides": {"robot.speed": 0.5}, "packages": {"roqsim": "0.9.0", "mujoco": "3.2.0"},
    "state_size": 4, "state_fields": ["qpos", "qvel"], "dtype": "float32",
    "capture_fps": list(ROQSIM_FPS), "capture_every_steps": 10, "timestep": 0.002,
    "camera_track": None, "wall_clock_origin": 0.0, "wall_start_epoch": ROQSIM_WALL_START,
    "model": {"nbody": 3, "njnt": 2},
}
ROQSIM_META_CLOSE = {**ROQSIM_META, "endpoint_rates": {"poses": 50.0},
                     "model": {"nbody": 3, "njnt": 2, "nq": 2}}
ROQSIM_ROSTER_START = [{"name": n, "kind": "prop" if n != "robot" else "robot", "body": n,
                        "present": True} for n in ROQSIM_BODIES]
ROQSIM_ROSTER_END = [{**e, "present": e["name"] != "box"} for e in ROQSIM_ROSTER_START]


def roqsim_wall_time(t: float, span: float) -> float:
    """The wall epoch of sim second *t* in a recording spanning *span* sim seconds.

    Sim runs at 1.25x wall time for the first half, then pauses half a wall second and runs
    at wall rate: a rate change and a pause, so the decimated clock map keeps more than its
    two ends and a reader can tell the two stretches apart.
    """
    half = span / 2
    if t <= half:
        return ROQSIM_WALL_START + t / 1.25
    return ROQSIM_WALL_START + half / 1.25 + 0.5 + (t - half)


#: The rows of a ``cbor`` ``poses`` message's array, as the channel's ``fields`` states them.
ROQSIM_POSE_FIELDS = ["x", "y", "z", "qx", "qy", "qz", "qw", "vx", "vy", "vz", "wx", "wy", "wz"]
#: The decimals a track value is rounded to, and a ``cbor`` track's integers are in.
ROQSIM_DECIMALS = 6


def _cbor_head(major: int, value: int) -> bytes:
    import struct

    if value < 24:
        return bytes([(major << 5) | value])
    for info, fmt, limit in ((24, ">B", 1 << 8), (25, ">H", 1 << 16), (26, ">I", 1 << 32)):
        if value < limit:
            return bytes([(major << 5) | info]) + struct.pack(fmt, value)
    return bytes([(major << 5) | 27]) + struct.pack(">Q", value)


def _cbor_text(text: str) -> bytes:
    data = text.encode()
    return _cbor_head(3, len(data)) + data


def _cbor_int64s(values) -> bytes:
    """An RFC 8746 little-endian int64 typed array (tag 79)."""
    import struct

    data = struct.pack(f"<{len(values)}q", *values)
    return _cbor_head(6, 79) + _cbor_head(2, len(data)) + data


def roqsim_cbor_sample(t: float, w: float, key: str, micro) -> bytes:
    """A ``cbor`` track message ``{"t", "w", key}``, written here byte by byte so the tests
    import no simulator. *micro* is a list of integers, or a list of rows for a 2-D array
    (RFC 8746 tag 40 around the row-major int64 array)."""
    import struct

    if micro and isinstance(micro[0], list):
        dims = _cbor_head(4, 2) + _cbor_head(0, len(micro)) + _cbor_head(0, len(micro[0]))
        array = (_cbor_head(6, 40) + _cbor_head(4, 2) + dims
                 + _cbor_int64s([v for row in micro for v in row]))
    else:
        array = _cbor_int64s(list(micro))
    return (_cbor_head(5, 3) + _cbor_text("t") + b"\xfb" + struct.pack(">d", t)
            + _cbor_text("w") + b"\xfb" + struct.pack(">d", w) + _cbor_text(key) + array)


def _micro(value: float) -> int:
    """*value*, already rounded to :data:`ROQSIM_DECIMALS`, as that many decimals' integer."""
    return int(round(value * 10 ** ROQSIM_DECIMALS))


def write_roqsim_mcap(path: Path, samples: int = ROQSIM_SAMPLES, chunk_size: int = 2048,
                      finish: bool = True, meta: dict | None = None,
                      times: list | None = None, encoding: str = "json",
                      pose_metadata: dict | None = None) -> Path:
    """A recording in roqsim's shape: its four channels, chunked zstd, its metadata at start
    and again at close, the entity roster changing halfway.

    *encoding* is that of the ``poses`` and ``joints`` channels: ``json``, a document naming
    every value; ``cbor``, integers in micro-units with the names in the channel's metadata.
    Both hold the same values, rounded to six decimals. *pose_metadata* replaces the ``cbor``
    ``poses`` channel's metadata.

    *chunk_size* is small so the file is many chunks and a reader following it sees the rows
    arrive in batches. With *finish* false the writer is dropped without its footer, as a
    killed run leaves it. *meta* overrides fields of the provenance record (``world``,
    ``overrides``, ``format_version``), in both the opening and the closing copy. *times* gives
    each sample's sim time, in place of the capture rate's.
    """
    import struct

    from mcap.writer import CompressionType, Writer

    num, den = ROQSIM_FPS
    meta_start = {**ROQSIM_META, **(meta or {})}
    meta_close = {**ROQSIM_META_CLOSE, **(meta or {})}
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        writer = Writer(fh, chunk_size=chunk_size, compression=CompressionType.ZSTD)
        writer.start(profile="roqsim", library="test")
        writer.add_metadata("roqsim.recording", {"json": json.dumps(meta_start)})
        writer.add_metadata("roqsim.entities",
                            {"json": json.dumps({"entities": ROQSIM_ROSTER_START})})
        state = writer.register_channel("state", "roqsim.state", 0)
        channels = {}
        track_metadata = {
            "poses": {"bodies": json.dumps(list(ROQSIM_BODIES)),
                      "fields": json.dumps(ROQSIM_POSE_FIELDS),
                      "decimals": str(ROQSIM_DECIMALS)},
            "joints": {"joints": json.dumps(list(ROQSIM_JOINTS)),
                       "decimals": str(ROQSIM_DECIMALS)},
        }
        if pose_metadata is not None:
            track_metadata["poses"] = pose_metadata
        for name in ("poses", "joints", "clock"):
            sid = writer.register_schema(f"roqsim.{name}", "jsonschema", b'{"type": "object"}')
            if name == "clock" or encoding == "json":
                channels[name] = writer.register_channel(name, "json", sid)
            else:
                channels[name] = writer.register_channel(name, encoding, sid,
                                                         track_metadata[name])
        for i in range(samples if times is None else len(times)):
            t = i * den / num if times is None else times[i]
            w = roqsim_wall_time(t, samples * den / num)
            log, pub = int(round(t * 1e9)), int(round(w * 1e9))
            if i == samples // 2:
                writer.add_metadata("roqsim.entities",
                                    {"json": json.dumps({"entities": ROQSIM_ROSTER_END})})
            bodies = {b: [round(v, ROQSIM_DECIMALS) for v in (
                          k + 0.1 * i, 2.0 * k, -1e-9 * i, 0.0, 0.0, 0.0, 1.0,
                          0.1 * num / den, 0.0, 0.0, 0.0, 0.0, 1 / 3)]
                      for k, b in enumerate(ROQSIM_BODIES)}
            q = {j: round(0.01 * i * (k + 1), ROQSIM_DECIMALS)
                 for k, j in enumerate(ROQSIM_JOINTS)}
            if encoding == "json":
                poses = json.dumps({"t": t, "w": w, "bodies": bodies}).encode()
                joints = json.dumps({"t": t, "w": w, "q": q}).encode()
            else:
                rows = [[_micro(bodies[b][f]) for b in ROQSIM_BODIES]
                        for f in range(len(ROQSIM_POSE_FIELDS))]
                poses = roqsim_cbor_sample(t, w, "pose", rows)
                joints = roqsim_cbor_sample(t, w, "q", [_micro(q[j]) for j in ROQSIM_JOINTS])
            writer.add_message(channels["poses"], log, poses, pub, i)
            writer.add_message(channels["joints"], log, joints, pub, i)
            writer.add_message(channels["clock"], log,
                               json.dumps({"wall_ts": w, "sim_ts": t}).encode(), pub, i)
            writer.add_message(state, log, struct.pack("<dd4f", t, w, 1.0, 2.0, 3.0, 4.0),
                               pub, i)
        if finish:
            writer.add_metadata("roqsim.recording", {"json": json.dumps(meta_close)})
            writer.finish()
    return path


def make_roqsim_campaign(root: Path, runs=(("cfg", 0),), verdict=True, samples=ROQSIM_SAMPLES,
                         finish=True, encoding="json") -> Path:
    """A stepped-run campaign: every run carries roqsim's recording and nothing else -- no
    scenario bag, no job. *encoding* is that of its track channels."""
    for config, run_id in runs:
        run = root / config / str(run_id)
        write_roqsim_mcap(run / "roqsim_bag" / "roqsim.mcap", samples=samples, finish=finish,
                          encoding=encoding)
        if verdict:
            (run / "test.xml").write_text("<testsuite/>")
    (root / "_transient").mkdir(parents=True, exist_ok=True)
    (root / "_transient" / "job_links.yaml").write_text("{}\n")
    return root


# -- a recording with topics a decoder cannot read ---------------------------------------------

def string_cdr(text: str) -> bytes:
    """A ``std_msgs/msg/String`` as rosbag2 records it."""
    from rosbags.typesys import Stores, get_typestore

    store = get_typestore(Stores.ROS2_JAZZY)
    typename = "std_msgs/msg/String"
    return bytes(store.serialize_cdr(store.types[typename](data=text), typename))


def write_bag(bag_dir: Path, topics: dict) -> Path:
    """A closed rosbag2 recording of *topics*, ``{topic: (type, [payload, ...])}``.

    No schema record carries a definition, so a type is decodable only where the ROS
    distribution's standard set defines it.
    """
    from mcap.writer import Writer

    bag_dir.mkdir(parents=True, exist_ok=True)
    with open(bag_dir / "rosbag2_0.mcap", "wb") as fh:
        writer = Writer(fh)
        writer.start(profile="ros2", library="test")
        stamp = 1_000_000_000
        for topic, (typename, payloads) in topics.items():
            schema = writer.register_schema(typename, "ros2msg", b"")
            channel = writer.register_channel(topic, "cdr", schema)
            for i, payload in enumerate(payloads):
                stamp += 10_000_000
                writer.add_message(channel, stamp, payload, stamp, i)
        writer.finish()
    (bag_dir / "metadata.yaml").write_text(yaml.safe_dump({"rosbag2_bagfile_information": {
        "topics_with_message_count": [
            {"topic_metadata": {"name": topic, "type": typename, "serialization_format": "cdr"},
             "message_count": len(payloads)}
            for topic, (typename, payloads) in topics.items()]}}))
    return bag_dir


#: ``/opaque`` has a type nothing defines; ``/torn``'s second message does not decode;
#: ``/fine`` decodes whole.
UNDECODABLE_TOPICS = {
    "/opaque": ("example_msgs/msg/Opaque", [b"\x00\x01\x00\x00"] * 3),
    "/torn": ("std_msgs/msg/String", [string_cdr("a"), b"\x00\x01", string_cdr("c")]),
    "/fine": ("std_msgs/msg/String", [string_cdr("a"), string_cdr("b"), string_cdr("c")]),
}


def run_table_file(campaign, table: str, config_name: str, run_id):
    """The file *table* of one run is read from, as the catalog names it; ``None`` when the
    run has none. Every build writes a run's file under a name of its own."""
    from robovast_decode.tables import cache_root, read_manifest

    key = f"{config_name}/{run_id}"
    entry = read_manifest(str(campaign), keys=[key]).get("tables", {}).get(table, {}).get(
        "runs", {}).get(key) or {}
    files = entry.get("files") or []
    return Path(cache_root(str(campaign))) / files[0] if files else None


def is_run_file(rel: str, table: str, config_name: str, run_id) -> bool:
    """Whether *rel* (relative to the cache root) is a finished file of that run's table."""
    import re

    return re.fullmatch(rf"tables/{re.escape(table)}/{re.escape(config_name)}/"
                        rf"{run_id}-[0-9a-f]{{12}}\.parquet", rel) is not None
