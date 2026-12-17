# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0

"""A world-varying campaign, from ``.vast`` to what each job actually starts.

The unit tests pin the pieces; this pins the seam between them -- that a configuration's
resolved world survives composition, staging, job building and manifest rendering, and arrives
in the container it belongs to.
"""

import json
import os
import textwrap

import pytest
import yaml

from robovast.common.config_generation import generate_scenario_variations
from robovast.common.execution import prepare_campaign_configs
from robovast.common.simulators import SIM_CONFIG_FILE, SIM_OVERRIDES_MOUNT

pytest.importorskip("robovast_sim_roqsim",
                    reason="the roqsim backend extra is not installed")

_SCENARIO = """\
import osc.robotics

scenario nav:
    goal_pose: pose_3d = pose_3d()
    do serial:
        wait elapsed(1s)
"""

_WORLD = "sim: {pacing: realtime}\n"



#: Every test here drives a simulator backend end to end.
pytestmark = pytest.mark.requires_simulator


#: A stream the image reports roqsim renders only on demand.
CAMERA = {"topic": "/robot/camera/image_raw", "type": "sensor_msgs/msg/Image",
          "given_as": "on_demand"}

#: What `roqsim check --json` reports of such a world: the camera, rendered only while
#: subscribed, and a scan the recording does not keep, which stays in the bag.
CHECK_REPORT = {"ok": True, "problems": [], "world": {"endpoints": [
    {"name": "image", "direction": "out", "namespace": "robot", "topic": "camera/image_raw",
     "type": "sensor_msgs.msg.Image", "lazy": True, "cost": "render", "rebuildable": True,
     "record": "not_recorded"},
    {"name": "scan", "direction": "out", "namespace": "", "topic": "scan",
     "type": None, "lazy": False, "cost": "raycast", "rebuildable": True,
     "record": "not_recorded"}]}}


class _InputsRunner:
    """Answers the backend's ``roqsim scenes inputs`` and ``roqsim check`` as its image would.

    What a world is made of is the simulator's to say, so composing a roqsim campaign asks
    it -- which needs a container, which a unit test has no business starting. The worlds
    here are one file each, so the image's answer is that file, named where the query named
    it: under the mount, since that is the path the command carries.
    """

    def __init__(self, command_sink):
        self._sink = command_sink

    def run(self, command, emit):
        self._sink.append(list(command))
        if command[:2] == ["roqsim", "check"]:
            # Indented, as `roqsim check --json` prints its report.
            for line in json.dumps(CHECK_REPORT, indent=2).splitlines():
                emit(line)
            return
        emit(json.dumps({"packaged": False, "inputs": [command[-1]]}))

    def image_digest(self):
        return "sha256:" + "0" * 64

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _simulator_answers(monkeypatch):
    """Install that runner for the composition, and hand back what it was asked."""
    from robovast.common import config_generation

    asked: list = []
    monkeypatch.setattr(config_generation, "_make_container_runner",
                        lambda _spec, **_kwargs: _InputsRunner(asked))
    return asked


def _project(tmp_path, configuration):
    (tmp_path / "scenario.osc").write_text(_SCENARIO)
    worlds = tmp_path / "worlds"
    worlds.mkdir()
    for name in ("depot.yaml", "warehouse.yaml"):
        (worlds / name).write_text(_WORLD)
    vast = tmp_path / "campaign.vast"
    vast.write_text(textwrap.dedent(f"""\
        version: 7
        metadata: {{name: sim-channel}}
        configuration:
        {configuration}
        execution:
          mode: ros2
          containers:
            simulation:
              backend: roqsim
              config: worlds/depot.yaml
              image: sim:latest
            scenario: {{image: scen:latest}}
          runs: 1
          scenario_file: scenario.osc
        """))
    return vast


def _compose(vast, tmp_path):
    data = generate_scenario_variations(
        str(vast), progress_update_callback=lambda m: None,
        output_dir=str(tmp_path / "gen"), use_cache=False)
    return data


def test_a_world_sweep_gives_each_configuration_its_own_world(tmp_path):
    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: sweep
          variations:
          - ParameterVariationList:
              sim: config
              values: [worlds/depot.yaml, worlds/warehouse.yaml]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)

    worlds = [c["sim"]["config"] for c in data["configs"]]
    assert worlds == ["worlds/depot.yaml", "worlds/warehouse.yaml"]
    # Both travel. The campaign default is only a default; a world that is not staged is a
    # run that cannot start, and it fails after the image pull.
    assert {"worlds/depot.yaml", "worlds/warehouse.yaml"} <= set(data["_run_files"])


def test_the_files_a_world_is_made_of_come_from_the_image_that_runs_it(tmp_path,
                                                                       _simulator_answers):
    """Every world the campaign owns is asked about, and what comes back travels.

    Not only the ones a test in the backend suspects of being more than one file: which
    files a world needs is the simulator's rule -- a parent it extends, the MJCF it
    compiles, a mesh a plugin points at -- and the part of that rule no caller can see is
    exactly the part that fails silently, by staging too little.
    """
    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: sweep
          variations:
          - ParameterVariationList:
              sim: config
              values: [worlds/depot.yaml, worlds/warehouse.yaml]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)

    # Asked of the image, in the spelling the container will resolve: the campaign's files
    # are mounted at /config, and the authored path is relative to the .vast.
    assert ["roqsim", "scenes", "inputs", "/config/worlds/depot.yaml"] in _simulator_answers
    assert ["roqsim", "scenes", "inputs", "/config/worlds/warehouse.yaml"] in _simulator_answers
    # And the answer is what the campaign stages, translated back out of the mount.
    assert {"worlds/depot.yaml", "worlds/warehouse.yaml"} <= set(data["_run_files"])


def test_an_override_sweep_keeps_one_world_and_varies_inside_it(tmp_path):
    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: friction
          variations:
          - ParameterVariationList:
              sim: components.floorplan.floor.friction
              values: [0.6, 1.4]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)

    assert [c["sim"]["overrides"]["components"]["floorplan"]["floor"]["friction"]
            for c in data["configs"]] == [0.6, 1.4]
    assert all(c["sim"]["config"] == "worlds/depot.yaml" for c in data["configs"])


def test_a_fixed_sim_block_on_a_configuration_is_merged(tmp_path):
    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: roofless
          parameters:
            sim:
              overrides: {components: {ceiling: {enabled: false}}}
          variations:
          - ParameterVariationList:
              scenario: goal_pose
              values: [[1.0], [2.0]]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)

    for config in data["configs"]:
        assert config["sim"]["overrides"]["components"]["ceiling"]["enabled"] is False
        assert config["sim"]["config"] == "worlds/depot.yaml"


def test_a_variation_wins_over_the_configurations_fixed_value(tmp_path):
    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: both
          parameters:
            sim:
              config: worlds/depot.yaml
          variations:
          - ParameterVariationList:
              sim: config
              values: [worlds/warehouse.yaml]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)
    assert data["configs"][0]["sim"]["config"] == "worlds/warehouse.yaml"


def test_every_configuration_records_what_its_simulator_was_given(tmp_path):
    """`sim.config` is a record beside `scenario.config`, written even when nothing varied.

    A reader should never have to work out whether a missing file means "no simulator" or
    "nothing varied" -- and its two values are the arguments that replay the cell by hand.
    """
    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: sweep
          variations:
          - ParameterVariationList:
              sim: config
              values: [worlds/depot.yaml, worlds/warehouse.yaml]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)
    out = tmp_path / "campaign"
    prepare_campaign_configs(str(out), data)

    for config in data["configs"]:
        recorded = yaml.safe_load(
            (out / config["name"] / "_config" / SIM_CONFIG_FILE).read_text())
        assert recorded["config"] == config["sim"]["config"]
        assert (out / config["name"] / "_config" / "scenario.config").is_file()


def test_every_configuration_records_which_streams_its_bag_left_out(tmp_path):
    """The simulator's on-demand streams are asked once per world, frozen into each
    configuration, recorded beside ``sim.config`` with the reason, and handed to its jobs."""
    from robovast.common.execution import RECORDING_CONFIG_FILE, recording_env

    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: sweep
          variations:
          - ParameterVariationList:
              sim: config
              values: [worlds/depot.yaml, worlds/warehouse.yaml]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)
    out = tmp_path / "campaign"
    prepare_campaign_configs(str(out), data)

    for config in data["configs"]:
        assert config["recording"] == {"ros2": {"left_out": [CAMERA]}}
        recorded = yaml.safe_load(
            (out / config["name"] / "_config" / RECORDING_CONFIG_FILE).read_text())
        assert recorded["ros2"]["left_out"] == [CAMERA]
        assert "only while subscribed" in recorded["ros2"]["reasons"]["on_demand"]
        assert recording_env(data["execution"], config) == {"RECORD_LEFT_OUT": CAMERA["topic"]}


def test_the_world_reaches_the_container_that_runs_it(tmp_path):
    """What each job starts: the world on argv, the overrides as a mounted document."""
    from robovast.common.simulators import sim_job_overlay

    vast = _project(tmp_path, textwrap.indent(textwrap.dedent("""\
        - name: sweep
          variations:
          - ParameterVariationList:
              sim: config
              values: [worlds/depot.yaml, worlds/warehouse.yaml]
          - ParameterVariationList:
              sim: components.floorplan.floor.friction
              values: [0.6]
        """), "        ").lstrip())
    data = _compose(vast, tmp_path)
    execution = data["execution"]

    commands = []
    for config in data["configs"]:
        overlay = sim_job_overlay(execution, config["sim"], os.path.dirname(str(vast)))
        commands.append(overlay["command"])
        # The overrides are a document, not argv: they are structured, and a command line
        # loses that to quoting while a file keeps it in the results.
        assert overlay["document"] == {
            "components": {"floorplan": {"floor": {"friction": 0.6}}}}
        assert "--override" in overlay["command"]
        assert SIM_OVERRIDES_MOUNT in overlay["command"]

    # The worlds are mounted where the campaign's run_files are, and differ per cell --
    # which is the whole point. Everything else about the command is identical.
    assert commands[0] != commands[1]
    assert "/config/worlds/depot.yaml" in commands[0]
    assert "/config/worlds/warehouse.yaml" in commands[1]
    assert [c for c in commands[0] if "worlds/" not in c] == \
           [c for c in commands[1] if "worlds/" not in c]
