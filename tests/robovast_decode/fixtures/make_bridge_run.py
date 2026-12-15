# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Write the ``bridge_run`` fixture: a roqsim recording whose ROS 2 bridge published odometry, a
scan and the transform odometry implies, and the bag of what that bridge published.

Run where roqsim and roqsim_ros_messages (with ``Export.messages``) are installed, from the
repository root::

    python3 tests/robovast_decode/fixtures/make_bridge_run.py

It writes ``bridge_run/roqsim.mcap`` (a format-5 recording of 300 steps at 100 Hz) and
``rosbag2_all/``, the bag of every topic the bridge published, by ``roqsim rebuild --format
rosbag``, every message logged at its stamp. Derived from that bag (``--derived`` writes these
alone): ``rosbag2_live/`` holds only ``/tf`` -- the bridge's, which the stack shares -- and
``/clock``, what the run's recorder keeps once the recording gives the rest; ``rosbag2_late/`` the
same from 1 s to 2 s; ``rosbag2_live_wall/`` ``rosbag2_live/`` as a recorder on wall time
(``use_sim_time: false``) logs it, each message at the simulator's wall time of its step, read
from the recording's ``clock`` channel. ``bridge_run_rebuilt/`` (``--rebuilt`` writes it alone)
is a run whose recording keeps a lidar as rebuilt (:func:`rebuilt_run`).
The tests build the tables of the bridge's topics from the recording and from ``rosbag2_all``
and hold them equal; a recorder that logged on receipt
would differ only in ``timestamp``.

The bridge is a stand-in that binds and records as roqsim's ROS 2 bridge does, without rclpy --
the type table's resolution, the frame prefix, the transform it derives, the clock -- as
roqsim_ros_messages' own export tests use it.
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

import yaml
from roqsim import endpoint
from roqsim import types as T
from roqsim.bridge import BridgeBase
from roqsim.capture import StateRecorder, snap_fps
from roqsim.config import load_config
from roqsim.endpoint import path_of
from roqsim.engine import Engine
from roqsim.plugin import Plugin
from roqsim_ros_messages import fills, typemap
from roqsim_ros_messages import msg as M
from roqsim_ros_messages.export import run_export

HERE = Path(__file__).resolve().parent / "bridge_run"


class _Dumper(yaml.SafeDumper):  # pylint: disable=too-many-ancestors
    """Indents a list inside a mapping, as the repository's YAML linter wants it."""

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


def dump(doc, sort_keys: bool = False) -> str:
    """*doc* as YAML in the repository's style."""
    return yaml.dump(doc, Dumper=_Dumper, sort_keys=sort_keys)

SCENE = """
<mujoco>
  <option timestep="0.01"/>
  <worldbody>
    <geom type="plane" size="5 5 .1"/>
    <body name="box" pos="2 0 .4"><freejoint/><geom type="box" size=".3 .3 .3"/></body>
    <body name="base" pos="0 0 .3"><site name="scan" pos="0 0 .3"/></body>
  </worldbody>
</mujoco>
"""


class Wheels(Plugin):
    """Odometry that only the stepping knows, with the transform the bridge derives from it."""

    def configure(self, ctx) -> None:
        self._ctx = ctx

    @endpoint.out(rate=50.0, ros2={"emit_tf": True})
    def odom(self) -> T.Odometry:
        """An integral of the run, as a wheel odometry is."""
        t = self._ctx.sim_time
        return T.Odometry.planar(0.1 * t, 0.0, 0.05 * t, 0.1, 0.0, 0.05)


class Ros2Bridge(BridgeBase):
    """Binds and records as roqsim's ROS 2 bridge does."""

    BACKEND = "ros2"

    def _setup(self, ctx) -> None:
        self.prefix = self.config.get("frame_prefix", "")

    def _hints_for(self, ep):
        binding = typemap.resolve(ep)
        return None if binding is None or binding.hints is None else binding.hints

    def _make_output(self, ep, hints):
        binding = typemap.resolve(ep)
        topic = "/" + "/".join(p for p in (ep.namespace, hints["topic"].lstrip("/")) if p)
        self._names[id(ep)] = {"topic": topic, "type": hints["type"], "qos": hints["qos"]}
        return {"ep": ep, "hints": {**binding.hints, "frame_prefix": self.prefix},
                "fill": binding.fill, "emit_tf": bool(binding.hints.get("emit_tf"))}

    def _make_input(self, ep, hints, on_payload):
        self._names[id(ep)] = {"topic": "/" + hints["topic"], "type": hints["type"]}

    def _publish(self, handle, payload, stamp):
        mtype = M.canonical(self._names[id(handle["ep"])]["type"])
        handle["fill"](M.new(mtype), payload, fills.to_time(stamp), handle["hints"])

    def record(self) -> dict:
        out = super().record()
        for o in self._outputs:
            row = out["bindings"][path_of(o.endpoint)]
            row["hints"] = {k: v for k, v in o.handle["hints"].items() if k != "qos"}
            row["emit_tf"] = o.handle["emit_tf"]
            row["static"] = False
        out["ros2"] = {"node_namespace": "/", "clock": {"topic": "/clock", "every_steps": 1},
                       "tf_topic": "/tf", "tf_static_topic": "/tf_static",
                       "publish_static_tf": False, "static_tf": [], "merged_joint_states": []}
        return out


def _clock_to_wall(recording: Path):
    """``(sim ns) -> wall ns`` through the recording's ``clock`` channel, linear between its
    samples and along the nearest two beyond them."""
    import bisect
    import json

    from mcap.reader import make_reader

    with open(recording, "rb") as fh:
        pairs = sorted((json.loads(m.data)["sim_ts"], json.loads(m.data)["wall_ts"])
                       for _s, c, m in make_reader(fh).iter_messages() if c.topic == "clock")
    sims = [p[0] for p in pairs]

    def to_wall(ns):
        t = ns / 1e9
        i = min(max(bisect.bisect_left(sims, t), 1), len(pairs) - 1)
        (s0, w0), (s1, w1) = pairs[i - 1], pairs[i]
        return int(round((w0 + (w1 - w0) * (t - s0) / (s1 - s0)) * 1e9))
    return to_wall


def derive_bag(src: Path, dst: Path, topics, start=None, stop=None, to_log=None) -> None:
    """*src* narrowed to *topics* and to the span *start*..*stop* (seconds of its log time), each
    log time mapped through *to_log* where given; ``metadata.yaml`` likewise."""
    from mcap.reader import make_reader
    from mcap.writer import CompressionType, Writer

    shutil.rmtree(dst, ignore_errors=True)
    dst.mkdir()
    name = f"{dst.name}_0.mcap"
    bounds, counts = [], {}
    with open(next(src.glob("*.mcap")), "rb") as fi, open(dst / name, "wb") as fo:
        writer = Writer(fo, compression=CompressionType.ZSTD)
        writer.start(profile="ros2", library="make_bridge_run")
        schemas, channels = {}, {}
        for schema, channel, message in make_reader(fi).iter_messages(log_time_order=True):
            t = message.log_time
            if channel.topic not in topics or (start is not None and t < start * 1e9 - 1) or (
                    stop is not None and t > stop * 1e9 + 1):
                continue
            if schema.id not in schemas:
                schemas[schema.id] = writer.register_schema(schema.name, schema.encoding,
                                                            schema.data)
            if channel.id not in channels:
                channels[channel.id] = writer.register_channel(
                    channel.topic, channel.message_encoding, schemas[schema.id], channel.metadata)
            t = to_log(t) if to_log is not None else t
            writer.add_message(channels[channel.id], t, message.data, t)
            counts[channel.topic] = counts.get(channel.topic, 0) + 1
            bounds = [min(bounds[0], t), max(bounds[1], t)] if bounds else [t, t]
        writer.finish()
    doc = yaml.safe_load((src / "metadata.yaml").read_text())
    info = doc["rosbag2_bagfile_information"]
    span = {"duration": {"nanoseconds": bounds[1] - bounds[0]},
            "starting_time": {"nanoseconds_since_epoch": bounds[0]}}
    info.update(span)
    info["topics_with_message_count"] = [
        {**t, "message_count": counts[t["topic_metadata"]["name"]]}
        for t in info["topics_with_message_count"] if t["topic_metadata"]["name"] in counts]
    info["message_count"] = sum(counts.values())
    info["relative_file_paths"] = [name]
    info["files"] = [{"path": name, **span, "message_count": info["message_count"]}]
    (dst / "metadata.yaml").write_text(dump(doc))


def derived_bags() -> None:
    """The bags derived from ``rosbag2_all``: what a recorder keeps once the recording gives the
    rest (``/tf`` -- the bridge's, which the stack shares -- and ``/clock``), over the whole run,
    from 1 s to 2 s, and on wall time."""
    live = ["/tf", "/clock"]
    derive_bag(HERE / "rosbag2_all", HERE / "rosbag2_live", live)
    derive_bag(HERE / "rosbag2_all", HERE / "rosbag2_late", live, start=1.0, stop=2.0)
    derive_bag(HERE / "rosbag2_all", HERE / "rosbag2_live_wall", live,
               to_log=_clock_to_wall(HERE / "roqsim.mcap"))


#: The scene of ``bridge_run_rebuilt``: ``SCENE`` with a second lidar site, behind the first.
SCENE_REBUILT = SCENE.replace('<site name="scan" pos="0 0 .3"/>',
                              '<site name="scan" pos="0 0 .3"/><site name="rear" pos="0 0 .4"/>')

#: Where ``bridge_run_rebuilt``'s world is loaded from when it is recorded, under the temporary
#: directory; a reader rebuilds it from the fixture's own ``w.yaml`` and ``s.xml``.
REBUILT_WORLD = "bridge_run_rebuilt_world"


#: ``bridge_run_rebuilt``'s world: the lidar of ``bridge_run`` and one behind it.
REBUILT_WORLD_YAML = {
    "sim": {"world": "s.xml"},
    "components": [{"lidar": {"site": "scan", "range_stddev": 0.05, "rate_hz": 10},
                    "name": "front"},
                   {"lidar": {"site": "rear", "rays": 4000, "rate_hz": 20, "namespace": "rear"},
                    "name": "rear"}]}


def rebuilt_run() -> None:
    """``bridge_run_rebuilt/``: a run whose bridge also published a lidar costing more than a
    recording stores (``/rear/scan``, 4000 rays at 20 Hz), so its recording keeps it as
    rebuilt -- drawn again from the recorded state -- beside the stored odometry and scan.
    ``rosbag2_all/`` is the bag of every topic, ``rosbag2_live/`` its ``/tf`` and ``/clock``,
    ``w.yaml`` and ``s.xml`` the world, which a reader that rebuilds the lidar loads."""
    here = HERE.parent / "bridge_run_rebuilt"
    shutil.rmtree(here, ignore_errors=True)
    here.mkdir(parents=True)
    work = Path(tempfile.gettempdir()) / REBUILT_WORLD
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    (work / "s.xml").write_text(SCENE_REBUILT)
    (here / "s.xml").write_text(SCENE_REBUILT)
    world = work / "w.yaml"
    world.write_text(yaml.safe_dump(REBUILT_WORLD_YAML))
    (here / "w.yaml").write_text(dump(REBUILT_WORLD_YAML, sort_keys=True))
    engine = Engine(load_config(str(world)))
    engine.plugins.append(Wheels({}, name="wheels"))
    engine.plugins.append(Ros2Bridge({"frame_prefix": ""}, name="ros2_bridge"))
    engine.ctx.seed = 9
    engine.setup()
    engine.reset()
    rec = StateRecorder(engine.ctx, here / "roqsim.mcap", snap_fps(25, 0.01), world="w.yaml",
                        config=engine.config)
    for _ in range(100):
        engine.step()
        rec.sample(engine.ctx)
    rec.close()
    engine.shutdown()
    cwd = os.getcwd()
    os.chdir(here)
    try:
        run_export(Path("roqsim.mcap"), Path("rosbag2_all"))
    finally:
        os.chdir(cwd)
        shutil.rmtree(work)
    derive_bag(here / "rosbag2_all", here / "rosbag2_live", ["/tf", "/clock"])


def main():
    shutil.rmtree(HERE, ignore_errors=True)
    HERE.mkdir(parents=True)
    # The recording keeps the directory its world was loaded from and the path of the recording
    # each bag was written from: the world goes to a scratch directory of a fixed name, and the
    # bags are written from the recording by a relative path, so the fixture names no directory
    # of the machine that made it.
    work = Path(tempfile.gettempdir()) / "bridge_run_world"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    (work / "s.xml").write_text(SCENE)
    world = work / "w.yaml"
    world.write_text(yaml.safe_dump({
        "sim": {"world": "s.xml"},
        "components": [{"lidar": {"site": "scan", "range_stddev": 0.05, "rate_hz": 10},
                         "name": "front"}]}))
    engine = Engine(load_config(str(world)))
    engine.plugins.append(Wheels({}, name="wheels"))
    engine.plugins.append(Ros2Bridge({"frame_prefix": ""}, name="ros2_bridge"))
    engine.ctx.seed = 9
    engine.setup()
    engine.reset()
    rec = StateRecorder(engine.ctx, HERE / "roqsim.mcap", snap_fps(25, 0.01), world="w.yaml",
                        config=engine.config)
    for _ in range(300):
        engine.step()
        rec.sample(engine.ctx)
    rec.close()
    engine.shutdown()
    shutil.rmtree(work)
    os.chdir(HERE)
    state = Path("roqsim.mcap")
    # The bag a recorder of every topic would hold; the one a recorder that leaves out what the
    # recording gives would hold; and that one over a shorter span, as a recorder that subscribed
    # late and stopped early.
    run_export(state, Path("rosbag2_all"))
    derived_bags()


if __name__ == "__main__":
    if sys.argv[1:] == ["--derived"]:     # the derived bags alone, from the fixture as it is
        derived_bags()
        sys.exit(0)
    if sys.argv[1:] == ["--rebuilt"]:     # bridge_run_rebuilt alone
        rebuilt_run()
        sys.exit(0)
    main()
    rebuilt_run()
