# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The ``roqsim`` extra's packaging, which nothing else notices when it breaks.

Deliberately its own file. ``test_simulators.py`` drives the backend *API* through a
stub, on the rule that RoboVAST's own suite never imports a simulator; what is under
test here is the opposite thing -- that the shipped ``robovast-sim-roqsim``
distribution registers its entry point and that loading it still imports no simulator.

Why it is worth a test at all: a wrong ``packages =``, a dropped path dependency, or an
extra missing from the image's ``poetry install`` produces nothing locally and then
"Unknown robovast.simulators plugin 'roqsim'" at campaign start, far from the cause.
"""

import subprocess  # nosec B404 - fixed argv, no shell
import sys
from importlib.metadata import entry_points

import pytest

from robovast.common.simulators import (SHAPE_ROS, SHAPE_STEPPED, SIMULATOR_GROUP, SimulatorBackend,
                                        resolve_backend)

pytestmark = pytest.mark.skipif(
    "roqsim" not in {ep.name for ep in entry_points().select(group=SIMULATOR_GROUP)},
    reason="the 'roqsim' extra is not installed (pip install 'robovast[roqsim]')")


def test_the_extra_registers_the_backend_entry_point():
    ep = {e.name: e for e in entry_points().select(group=SIMULATOR_GROUP)}["roqsim"]
    assert ep.value == "robovast_sim_roqsim.backend:RoqsimBackend"


def test_the_entry_point_resolves_to_a_backend_serving_both_shapes():
    backend = resolve_backend("roqsim")
    assert isinstance(backend, SimulatorBackend)
    # Both, and this is the campaign-visible contract: `mode: ros2` gives the simulator
    # its own container, `mode: base` folds it into the scenario's.
    assert set(backend.SUPPORTED_SHAPES) == {SHAPE_ROS, SHAPE_STEPPED}


def test_the_backend_asks_roqsim_to_stamp_its_log_lines():
    """roqsim's CLI prints `INFO roqsim.engine: msg` by default, on purpose: standalone it is a
    command a person watches, and roqsim is published on its own. In a campaign the reader
    is the merged run log, where a line with no timestamp cannot be ordered against anything.

    Measured on a three-container run before this: five roqsim lines (the drawn seed, the
    recording summary) had no time of their own and folded into the entrypoint line above
    them rather than standing as their own events. The opt-in existed; nothing set it.
    """
    from robovast.common.execution import sidecar_backend_env
    from robovast.common.simulators import apply_backend

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim",
                                               "config": "pkg:world"}}}
    applied = apply_backend(dict(execution))
    assert applied["_backend_env"]["ROQSIM_LOG_FORMAT"] == "stamped"
    # Through the plumbing too, since `roqsim sim` runs in the simulation *sidecar* and the
    # main container's env cannot reach it.
    assert sidecar_backend_env(applied, "simulation")["ROQSIM_LOG_FORMAT"] == "stamped"


def test_a_campaign_can_still_ask_for_plain_roqsim_logs():
    """The backend supplies a default, not a decision -- the same precedence every other key
    here follows, so a project that wants roqsim's terminal format keeps saying so."""
    from robovast.common.execution import sidecar_backend_env

    execution = {"mode": "ros2", "_backend_env": {"ROQSIM_LOG_FORMAT": "stamped"},
                 "env": [{"ROQSIM_LOG_FORMAT": "plain"}]}
    assert "ROQSIM_LOG_FORMAT" not in sidecar_backend_env(execution, "simulation")


def test_a_ros_run_names_the_control_socket_for_the_simulator_and_the_scenario_alike():
    """`roqsim sim` serves its control socket in one container and the scenario's roqsim actions
    look for it in another. Both read ROQSIM_CONTROL, so the backend states the address once, on
    the /ipc directory every container of the job shares -- not in the run's result directory,
    which a job holding several runs does not set."""
    from robovast.common.execution import IPC_DIR, sidecar_backend_env
    from robovast.common.simulators import apply_backend
    from robovast_sim_roqsim.backend import ROQSIM_CONTROL_URI

    assert ROQSIM_CONTROL_URI == f"ipc://{IPC_DIR}/roqsim-control.sock"
    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "config": "pkg:world"}}}
    applied = apply_backend(dict(execution))
    assert applied["_backend_env"]["ROQSIM_CONTROL"] == ROQSIM_CONTROL_URI
    assert sidecar_backend_env(applied, "simulation")["ROQSIM_CONTROL"] == ROQSIM_CONTROL_URI


def test_a_stepped_run_serves_no_control_socket_address():
    """In-process: the scenario holds the simulator, so there is no socket to name."""
    from robovast.common.simulators import apply_backend

    execution = {"mode": "base",
                 "containers": {"scenario": {"backend": "roqsim", "config": "pkg:world"}}}
    applied = apply_backend(dict(execution))
    assert "ROQSIM_CONTROL" not in applied.get("_backend_env", {})


def test_a_campaign_can_still_name_its_own_control_address():
    from robovast.common.execution import sidecar_backend_env

    execution = {"mode": "ros2", "_backend_env": {"ROQSIM_CONTROL": "ipc:///ipc/roqsim-control.sock"},
                 "env": [{"ROQSIM_CONTROL": "tcp://:5555"}]}
    assert "ROQSIM_CONTROL" not in sidecar_backend_env(execution, "simulation")


def test_importing_the_backend_pulls_in_no_simulator():
    """The non-negotiable rule for a backend, checked rather than asserted in prose.

    It is imported in the long-lived service process and in the controller image, which
    carry no MuJoCo -- so this is what makes the extra affordable there. Run in a fresh
    interpreter because this one may have imported ``mujoco`` for unrelated reasons.
    """
    proc = subprocess.run(  # nosec B603 - fixed argv, no shell
        [sys.executable, "-c",
         "import robovast_sim_roqsim, sys; "
         "assert 'mujoco' not in sys.modules, sorted(sys.modules)"],
        capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_a_sim_destination_that_addresses_no_part_of_a_world_is_refused():
    """A factor whose destination names nothing fails while the campaign is composed.

    Such a destination merges into the block as an ``overrides`` root roqsim ignores, so every
    cell of the sweep would run the identical world -- a factor with no effect, which reads as
    a result rather than as a mistake and which no amount of repetition reveals.
    """
    from robovast.common.simulators import merge_sim_block

    execution = {"containers": {"simulation": {"backend": "roqsim",
                                               "config": "world/world.yaml"}}}
    with pytest.raises(ValueError, match="box_offset_y"):
        merge_sim_block(execution, {"box_offset_y": 0.03})

    merged = merge_sim_block(execution, {"components.workpiece.pose.position.y": 0.03})
    assert merged["overrides"]["components"]["workpiece"]["pose"]["position"]["y"] == 0.03


def test_the_backend_asks_for_one_mcap_recording_and_nothing_it_no_longer_reads():
    """The recording is one MCAP under the run's ``roqsim_bag/``, asked for by the same name
    ``run_state_file`` later looks for; no pose CSV and no capture export directory beside it,
    since the MCAP is both."""
    from robovast.common.simulators import apply_backend, run_state_filename

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "config": "pkg:world"}}}
    env = apply_backend(dict(execution))["_backend_env"]
    assert env["ROQSIM_RECORD"] == "roqsim_bag/roqsim.mcap"
    assert run_state_filename(apply_backend(dict(execution))) == env["ROQSIM_RECORD"]
    for gone in ("ROQSIM_SIM_POSES", "ROQSIM_CAPTURE_EXPORT_DIR"):
        assert gone not in env
    # No block: the simulator's own defaults, and no knob stated.
    for knob in ("ROQSIM_CAPTURE_FPS", "ROQSIM_RECORD_TRACKS", "ROQSIM_RECORD_EXCLUDE"):
        assert knob not in env


def test_the_recording_block_becomes_the_simulators_knobs():
    from robovast.common.execution import sidecar_backend_env
    from robovast.common.simulators import apply_backend

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "config": "pkg:world"}}}
    recording = {"roqsim": {"rate_hz": 25, "tracks": ["robot/**", "box/*"],
                            "exclude": ["robot/wheel_*"]}}
    applied = apply_backend({**execution, "recording": recording})
    env = sidecar_backend_env(applied, "simulation")
    assert env["ROQSIM_CAPTURE_FPS"] == "25"
    assert env["ROQSIM_RECORD_TRACKS"] == "robot/**,box/*"
    assert env["ROQSIM_RECORD_EXCLUDE"] == "robot/wheel_*"
    # Only what the block sets: `tracks: all` is the simulator's default, not a variable.
    partial = apply_backend({**execution, "recording": {"roqsim": {"rate_hz": 12.5}}})
    assert partial["_backend_env"]["ROQSIM_CAPTURE_FPS"] == "12.5"
    assert "ROQSIM_RECORD_TRACKS" not in partial["_backend_env"]
    # A block with no roqsim section says nothing to roqsim.
    ros_only = apply_backend({**execution, "recording": {"ros2": {"use_sim_time": True}}})
    assert "ROQSIM_CAPTURE_FPS" not in ros_only["_backend_env"]


def test_a_ros_campaign_runs_its_scenario_on_roqsims_clock():
    """roqsim's ROS 2 bridge publishes /clock, so the ROS shape starts the runner on it; the
    stepped shape runs on scenario-execution's step clock and passes nothing."""
    from robovast.common.execution import scenario_env
    from robovast.common.simulators import apply_backend

    def clock(mode, **extra):
        execution = {"mode": mode, **extra,
                     "containers": {"simulation": {"backend": "roqsim", "config": "pkg:world"}}}
        return scenario_env({"execution": apply_backend(execution)})["SCENARIO_USE_SIM_TIME"]

    assert clock("ros2") == "true"
    assert clock("ros2", use_sim_time=False) == "false"
    assert clock("base") == "false"


def test_the_control_socket_reaches_the_scenario_and_the_per_job_simulator():
    """The scenario container is told the same socket as the simulator, and so is a
    simulator started from a per-job overlay."""
    from robovast.common.execution import scenario_env
    from robovast.common.simulators import apply_backend, sim_job_overlay
    from robovast_sim_roqsim.backend import ROQSIM_CONTROL_URI

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "config": "pkg:world"}}}
    applied = apply_backend(dict(execution))
    assert scenario_env({"execution": applied})["ROQSIM_CONTROL"] == ROQSIM_CONTROL_URI
    overlay = sim_job_overlay(execution, execution["containers"]["simulation"])
    assert overlay["env"]["ROQSIM_CONTROL"] == ROQSIM_CONTROL_URI


def test_roqsim_is_asked_its_on_demand_streams_with_the_configurations_overrides():
    """Which streams a world renders only on demand, and under which topics, is settled once
    the world is loaded with this configuration's overrides -- so roqsim checks it, in the
    campaign's image, with the same override document a run gets."""
    from robovast.common.simulators import SIM_QUERY_OVERRIDES_MOUNT, ContainerQuery
    from robovast_sim_roqsim.backend import RoqsimBackend, RoqsimConfig

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "image": "sim:1"}}}
    backend = RoqsimBackend()
    plain = backend.on_demand_streams(RoqsimConfig(config="worlds/depot.yaml"), execution)
    assert isinstance(plain, ContainerQuery)
    assert plain.command == ["roqsim", "check", "/config/worlds/depot.yaml", "--json"]
    assert plain.spec.image == "sim:1" and plain.documents == {}

    overrides = {"components": {"robot": {"camera": {"rate_hz": 5}}}}
    varied = backend.on_demand_streams(
        RoqsimConfig(config="roqsim_scenes:depot", overrides=overrides), execution)
    assert varied.command == ["roqsim", "check", "roqsim_scenes:depot", "--json",
                              "--override", SIM_QUERY_OVERRIDES_MOUNT]
    assert varied.documents == {SIM_QUERY_OVERRIDES_MOUNT: overrides}


def test_roqsim_writes_a_runs_bag_from_its_recording_in_the_campaigns_image():
    """The part a run's bag left out is written by roqsim's own rebuild, in the image the
    campaign ran, over the topics and the span asked for."""
    from robovast.common.simulators import ContainerQuery, sim_rebuild_bag
    from robovast_sim_roqsim.backend import RoqsimBackend, RoqsimConfig

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "image": "sim:1"}}}
    query = RoqsimBackend().rebuild_bag(
        RoqsimConfig(config="worlds/depot.yaml"), execution, state="/w/r/roqsim.mcap",
        out="/w/sim/r", topics=["/odom", "/scan"], start=1.5, stop=99.25)
    assert isinstance(query, ContainerQuery) and query.spec.image == "sim:1"
    assert query.command == ["roqsim", "rebuild", "--state", "/w/r/roqsim.mcap", "--format",
                             "rosbag", "--output", "/w/sim/r", "--stream", "/odom", "/scan",
                             "--from", "1.5", "--to", "99.25"]
    assert sim_rebuild_bag(execution, {"config": "worlds/depot.yaml"}, state="s", out="o",
                           topics=["/odom"]).command[-2:] == ["--stream", "/odom"]


def test_a_backend_that_cannot_write_a_bag_says_none():
    from robovast.common.simulators import SimulatorBackend
    assert SimulatorBackend().rebuild_bag(None, {}, state="s", out="o", topics=[]) is None


def _endpoint(topic, *, namespace="", lazy=True, cost="render", type_=None, direction="out",
              record="not_recorded"):
    return {"name": topic.rsplit("/", 1)[-1], "direction": direction, "namespace": namespace,
            "topic": topic, "type": type_, "lazy": lazy, "cost": cost, "rebuildable": True,
            "record": record}


#: A TurtleBot 4 world as `roqsim check --json` reports it: the OAK-D's colour, compressed and
#: depth images are rendered while subscribed; its camera_info costs nothing and is stored; the
#: lidar scan and the internal cliff sensors are ray casts the recording stores; the imu is lazy,
#: cheap and stored; a status output nothing records; a rendered stream drawn every tick.
TB4_REPORT = {"ok": True, "problems": [], "world": {"endpoints": [
    _endpoint("oakd/rgb/preview/image_raw"),
    _endpoint("oakd/rgb/preview/image_raw/compressed",
              type_="sensor_msgs.msg.CompressedImage"),
    _endpoint("oakd/rgb/preview/depth"),
    _endpoint("oakd/rgb/preview/camera_info", lazy=False, cost=None, record="stored"),
    _endpoint("scan", lazy=False, cost="raycast", record="stored"),
    _endpoint("_internal/cliff_front_left/scan", lazy=True, cost="raycast", record="stored"),
    _endpoint("imu", lazy=True, cost=None, record="stored"),
    _endpoint("status", lazy=False, cost=None, record="not_recorded"),
    _endpoint("front_camera/image", lazy=False, cost="render", record="rebuilt"),
    _endpoint("cmd_vel", direction="in", cost=None, record="input"),
    {"name": "tf", "direction": "out", "namespace": "", "topic": None, "type": None,
     "lazy": False, "cost": None, "rebuildable": False, "record": "stored"}]}}


def test_roqsim_leaves_out_what_its_recording_gives_and_what_it_renders_on_demand():
    from robovast.common.simulators import sim_on_demand_streams

    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "image": "sim:1"}}}
    streams = sim_on_demand_streams(
        execution, {"backend": "roqsim", "config": "worlds/depot.yaml"},
        run_query=lambda query: TB4_REPORT)
    assert {s["topic"]: s["given_as"] for s in streams} == {
        "/_internal/cliff_front_left/scan": "stored",
        "/front_camera/image": "rebuilt",
        "/imu": "stored",
        "/oakd/rgb/preview/camera_info": "stored",
        "/oakd/rgb/preview/depth": "on_demand",
        "/oakd/rgb/preview/image_raw": "on_demand",
        "/oakd/rgb/preview/image_raw/compressed": "on_demand",
        "/scan": "stored"}
    assert {s["topic"]: s["type"] for s in streams}[
        "/oakd/rgb/preview/image_raw/compressed"] == "sensor_msgs/msg/CompressedImage"


def test_the_topics_the_bridge_shares_with_the_stack_stay_in_the_bag():
    from robovast_sim_roqsim.backend import RoqsimBackend

    report = {"ok": True, "world": {"endpoints": [
        _endpoint("tf", lazy=False, cost=None, record="stored"),
        _endpoint("clock", lazy=False, cost=None, record="stored"),
        _endpoint("odom", lazy=False, cost=None, record="stored")]}}
    rows = RoqsimBackend().on_demand_from_reply(None, {}, report)
    assert [r["topic"] for r in rows] == ["/odom"]


def test_a_roqsim_that_cannot_say_how_it_records_an_endpoint_is_refused():
    from robovast_sim_roqsim.backend import RoqsimBackend

    report = {"ok": True, "world": {"endpoints": [
        {k: v for k, v in _endpoint("odom", lazy=False, cost=None).items() if k != "record"}]}}
    with pytest.raises(ValueError, match="how its recording keeps each endpoint"):
        RoqsimBackend().on_demand_from_reply(None, {}, report)


def test_a_namespaced_robots_streams_are_named_as_ros_resolves_them():
    from robovast_sim_roqsim.backend import RoqsimBackend

    report = {"ok": True, "world": {"endpoints": [
        _endpoint("camera/image_raw", namespace="robot1"),
        _endpoint("/global/image", namespace="robot1")]}}
    rows = RoqsimBackend().on_demand_from_reply(None, {}, report)
    assert [r["topic"] for r in rows] == ["/robot1/camera/image_raw", "/global/image"]


def test_a_roqsim_that_cannot_say_what_an_endpoint_costs_is_refused():
    """An image whose roqsim predates the cost fields must not read as "nothing is on demand"."""
    from robovast.common.simulators import sim_on_demand_streams

    old = {"ok": True, "world": {"endpoints": [
        {"name": "image", "direction": "out", "namespace": "", "topic": "camera/image_raw",
         "type": None}]}}
    execution = {"mode": "ros2",
                 "containers": {"simulation": {"backend": "roqsim", "image": "sim:1"}}}
    with pytest.raises(ValueError, match="does not report what its endpoints cost"):
        sim_on_demand_streams(execution, {"backend": "roqsim", "config": "w.yaml"},
                              run_query=lambda query: old)
    with pytest.raises(ValueError, match="reported no world"):
        sim_on_demand_streams(execution, {"backend": "roqsim", "config": "w.yaml"},
                              run_query=lambda query: {"ok": False, "world": None,
                                                       "problems": [{"message": "bad mesh"}]})
