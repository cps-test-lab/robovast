# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Write the ``bridge_run`` fixture: a roqsim recording whose ROS 2 bridge published odometry, a
scan and the transform odometry implies, and the bag of what that bridge published.

Run where roqsim and roqsim_ros_messages (with ``Export.messages``) are installed, from the
repository root::

    python3 tests/robovast_decode/fixtures/make_bridge_run.py

It writes ``bridge_run/roqsim.mcap`` (a format-5 recording of 300 steps at 100 Hz) and three
bags of it by ``roqsim rebuild --format rosbag``, every message logged at its stamp:
``rosbag2_all/`` holds every topic the bridge published, ``rosbag2_live/`` only ``/tf`` and
``/clock`` -- what the run's recorder keeps once the recording gives the rest -- and
``rosbag2_late/`` the same from 1 s to 2 s. The tests build the tables of the bridge's topics from
the recording and from ``rosbag2_all`` and hold them equal; a recorder that logged on receipt
would differ only in ``timestamp``.

The bridge is a stand-in that binds and records as roqsim's ROS 2 bridge does, without rclpy --
the type table's resolution, the frame prefix, the transform it derives, the clock -- as
roqsim_ros_messages' own export tests use it.
"""

import os
import shutil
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
    run_export(state, Path("rosbag2_live"), patterns=["/tf", "/clock"])
    run_export(state, Path("rosbag2_late"), patterns=["/tf", "/clock"], start=1.0, stop=2.0)


if __name__ == "__main__":
    main()
