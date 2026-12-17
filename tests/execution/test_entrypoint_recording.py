# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""RoboVAST records the run: the entrypoint starts the scenario's bag recorder itself.

What a run records is a property of the campaign (its ``execution.recording`` block, arriving in
the container as the ``RECORD_*`` variables) and not of the scenario text. The entrypoint builds
the recorder line from those variables, starts it before the runner in a campaign job, which
names the run's directory, and the cleanup scripts close it -- INT, a bounded wait, KILL --
before the definitions are dumped. Both recorders write through and split, from one storage
preset that ships with the run scripts.

The argument builder and the start function are cut out of the *shipped* script and run
through a real bash, with a fake ``ros2`` on PATH where a recorder has to be started: what
matters is the argv the recorder receives, and no assertion on the script's text shows that.
"""

import os
import shutil
import subprocess
import sys
import textwrap
from importlib.resources import files

import pytest

from robovast.common import execution
from robovast.common.execution import MCAP_STORAGE_CONFIG, render_entrypoint

PRESET = "/config/mcap_writethrough.yaml"
WRITE_THROUGH = ["--storage", "mcap", "--max-cache-size", "0",
                 "--storage-config-file", PRESET, "-d", "10"]


def _recording_block() -> str:
    """The recorder functions as shipped, with the options line they read."""
    rendered = render_entrypoint(cluster=False)
    options = next(line for line in rendered.splitlines()
                   if line.lstrip().startswith("RECORD_OPTIONS="))
    start = rendered.index("    scenario_record_args() {")
    end = rendered.index('    if [ -z "${RUN_OUTPUT_DIR:-}" ]', start)
    return textwrap.dedent(options + "\n" + rendered[start:end])


def _record_args(env: dict) -> list:
    """The argv the entrypoint hands ``ros2`` for the scenario recorder under *env*."""
    script = "\n".join([
        "set -e", 'log() { echo "$*"; }', _recording_block(),
        "scenario_record_args", 'printf "%s\\n" "${SCENARIO_RECORD_ARGS[@]}"'])
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                         env={"PATH": os.environ["PATH"], "RUN_OUTPUT_DIR": "/out/cell/0",
                              **env})
    return out.stdout.splitlines()


# Hidden topics are always included: an action's feedback and status topics are hidden.
HEAD = ["bag", "record", "-o", "/out/cell/0/rosbag2"] + WRITE_THROUGH + ["--include-hidden-topics"]


# -- the recorder line ------------------------------------------------------------------------

def test_absent_variables_record_everything_in_wall_time():
    assert _record_args({}) == HEAD + ["-a"]


def test_all_with_sim_time():
    assert _record_args({"RECORD_TOPICS": "all", "RECORD_USE_SIM_TIME": "true"}) == \
        HEAD + ["--use-sim-time", "-a"]


def test_use_sim_time_false_adds_nothing():
    assert _record_args({"RECORD_USE_SIM_TIME": "false"}) == HEAD + ["-a"]


def test_topic_names_go_to_topics():
    assert _record_args({"RECORD_TOPICS": "/odom /scan"}) == HEAD + ["--topics", "/odom", "/scan"]


def test_regexes_are_joined_into_one_pattern():
    """One ``-e`` pattern, and the regex reaches the recorder as it was written -- its
    parentheses, anchors and alternation are one argument, not words for the shell."""
    assert _record_args({"RECORD_TOPICS": "^/tf(_static)?$ ^/cmd_.*"}) == \
        HEAD + ["-e", "^/tf(_static)?$|^/cmd_.*"]


def test_names_and_regexes_together():
    assert _record_args({"RECORD_TOPICS": "/odom ^/tf.* /scan"}) == \
        HEAD + ["--topics", "/odom", "/scan", "-e", "^/tf.*"]


def test_an_exclude_regex():
    assert _record_args({"RECORD_EXCLUDE": "^/camera/|^/depth/"}) == \
        HEAD + ["-a", "--exclude-regex", "^/camera/|^/depth/"]


def test_excluded_types():
    assert _record_args({"RECORD_EXCLUDE_TYPES":
                         "sensor_msgs/msg/Image sensor_msgs/msg/PointCloud2"}) == \
        HEAD + ["-a", "--exclude-topic-types", "sensor_msgs/msg/Image",
                "sensor_msgs/msg/PointCloud2"]


def test_every_flag_at_once():
    assert _record_args({"RECORD_TOPICS": "/odom ^/tf.*", "RECORD_EXCLUDE": "^/tf_static",
                         "RECORD_EXCLUDE_TYPES": "sensor_msgs/msg/Image",
                         "RECORD_USE_SIM_TIME": "true"}) == \
        HEAD + ["--use-sim-time", "--topics", "/odom", "-e", "^/tf.*",
                "--exclude-regex", "^/tf_static", "--exclude-topic-types",
                "sensor_msgs/msg/Image"]


def test_empty_excludes_add_nothing():
    assert _record_args({"RECORD_EXCLUDE": "", "RECORD_EXCLUDE_TYPES": ""}) == HEAD + ["-a"]


# -- the infrastructure recorder ----------------------------------------------------------------

def test_the_infrastructure_recorder_writes_through_and_splits():
    rendered = render_entrypoint(cluster=True)
    line = next(l for l in rendered.splitlines() if "rosout_bag ${RECORD_OPTIONS}" in l)
    assert "exec ros2 bag record -o ${OUTPUT_DIR}/logs/rosout_bag ${RECORD_OPTIONS} --topics ${LOG_TOPICS}" in line
    assert f'RECORD_OPTIONS="{" ".join(WRITE_THROUGH)}"' in rendered


# -- starting it --------------------------------------------------------------------------------

needs_ssd = pytest.mark.skipif(shutil.which("start-stop-daemon") is None,
                               reason="the entrypoint starts daemons with start-stop-daemon")


def _fake_ros2(tmp_path, body: str) -> None:
    """A ``ros2`` on PATH that records its argv to ``ros2.argv`` and then runs *body*."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "ros2").write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$@" > "{tmp_path}/ros2.argv"\n'
        + body, encoding="utf-8")
    (bindir / "ros2").chmod(0o755)


# Runs argv as a child subreaper that waits for that child only: an orphaned daemon is
# reparented here and stays a zombie, as under a container's PID 1 that reaps nothing.
_NON_REAPING_PARENT = (
    "import ctypes, subprocess, sys\n"
    "if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:\n"
    "    sys.exit('PR_SET_CHILD_SUBREAPER refused')\n"
    "sys.exit(subprocess.Popen(sys.argv[1:]).wait())\n")


def _start(tmp_path, env: dict, *, reaped: bool = True) -> subprocess.CompletedProcess:
    """Run the shipped start function with the pidfile under *tmp_path*; with ``reaped``
    false, under a parent that leaves an exited daemon a zombie."""
    pidfile = tmp_path / "scenario_bag.pid"
    block = _recording_block().replace("/tmp/scenario_bag.pid", str(pidfile))
    script = "\n".join(["set -e", 'log() { echo "$*"; }', block, "start_scenario_recorder"])
    argv = ["bash", "-c", script]
    if not reaped:
        argv = [sys.executable, "-c", _NON_REAPING_PARENT] + argv
    return subprocess.run(
        argv, capture_output=True, text=True, check=False, timeout=60,
        env={"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
             "RUN_OUTPUT_DIR": str(tmp_path / "out" / "cell" / "0"), **env})


def _stop(tmp_path) -> None:
    pidfile = tmp_path / "scenario_bag.pid"
    if pidfile.exists():
        subprocess.run(["start-stop-daemon", "--stop", "--signal", "TERM", "--pidfile",
                        str(pidfile), "--retry", "TERM/5/KILL/1"], check=False)


@needs_ssd
def test_the_recorder_is_started_with_the_line_built_from_the_environment(tmp_path):
    """The fake opens the bag directory the way rosbag2 does, and stays: the entrypoint must
    see it open, log where it records, and go on to the runner."""
    # The daemon keeps the entrypoint's stdio (that is how its output reaches the run log),
    # which here is the test's capture pipe; the fake lets go of it so the entrypoint's
    # shell can be waited for while the recorder stays up.
    _fake_ros2(tmp_path, f'exec > "{tmp_path}/ros2.out" 2>&1\n'
                         'out=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
                         'trap "exit 0" TERM INT\n'
                         'mkdir -p "$out"\n'
                         'sleep 30 & wait $!\n')
    try:
        out = _start(tmp_path, {"RECORD_TOPICS": "/odom ^/tf.*", "RECORD_USE_SIM_TIME": "true"})
        assert out.returncode == 0, out.stdout + out.stderr
        argv = (tmp_path / "ros2.argv").read_text().splitlines()
        run_dir = str(tmp_path / "out" / "cell" / "0")
        assert argv == ["bag", "record", "-o", f"{run_dir}/rosbag2"] + WRITE_THROUGH + \
            ["--include-hidden-topics", "--use-sim-time", "--topics", "/odom", "-e", "^/tf.*"]
        assert (tmp_path / "out" / "cell" / "0" / "rosbag2").is_dir()
        assert f"Scenario recording -> {run_dir}/rosbag2 (PID=" in out.stdout
        pid = int((tmp_path / "scenario_bag.pid").read_text())
        os.kill(pid, 0)  # still recording: the entrypoint left it running
    finally:
        _stop(tmp_path)


@needs_ssd
@pytest.mark.parametrize("reaped", [
    pytest.param(True, id="reaped"),
    pytest.param(False, id="left-a-zombie", marks=pytest.mark.skipif(
        not sys.platform.startswith("linux"), reason="a child subreaper is Linux's")),
])
def test_a_recorder_that_exits_before_opening_its_bag_fails_the_run(tmp_path, reaped):
    """A daemon that refused its arguments would otherwise leave a run that looks fine and has
    no bag, whether its exit is reaped or it stays a zombie. Its complaint reaches the log (the
    daemon keeps the entrypoint's stdio)."""
    _fake_ros2(tmp_path, 'echo "ros2 bag record: error: unrecognized arguments" >&2\nexit 2\n')
    out = _start(tmp_path, {}, reaped=reaped)
    assert out.returncode == 1
    assert "ERROR: The scenario recorder (PID=" in out.stdout
    assert "exited before it opened" in out.stdout
    assert "unrecognized arguments" in out.stdout + out.stderr


@pytest.mark.parametrize("cluster", [False, True])
def test_a_container_with_no_run_directory_starts_no_scenario_recorder_and_says_so(cluster):
    rendered = render_entrypoint(cluster=cluster)
    block = rendered[rendered.index('    if [ -z "${RUN_OUTPUT_DIR:-}" ]'):]
    block = block[:block.index("    fi\n") + len("    fi\n")]
    assert 'log "No scenario recording: no run directory (RUN_OUTPUT_DIR)' in block
    assert "start_scenario_recorder" in block
    assert rendered.index("start_scenario_recorder\n") < rendered.index("run_scenario ${RUNNER_CMD}"), \
        "the recorder is started before the runner"


@pytest.mark.parametrize("env, said", [
    ({"OUTPUT_RESULT_PER_SCENARIO": "true"}, "this job holds several runs (execution.runs_per_job)"),
    ({}, "no run directory (RUN_OUTPUT_DIR) outside a campaign job"),
    ({"OUTPUT_RESULT_PER_SCENARIO": "true", "RUN_OUTPUT_DIR": "/out/cell/0"}, "STARTED"),
])
def test_a_job_of_several_runs_records_no_scenario_bag_and_says_why(env, said):
    """A campaign job that names no run directory holds several runs; it is not told it ran
    outside a campaign, and no recorder is started for it."""
    rendered = render_entrypoint(cluster=True)
    block = rendered[rendered.index('    if [ -z "${RUN_OUTPUT_DIR:-}" ]'):]
    block = block[:block.index("    fi\n") + len("    fi\n")]
    script = "\n".join(['log() { echo "$*"; }', "start_scenario_recorder() { echo STARTED; }",
                        "ros2() { :; }", textwrap.dedent(block)])
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                         env={"PATH": os.environ["PATH"], **env})
    assert said in out.stdout
    if said != "STARTED":
        assert "STARTED" not in out.stdout


# -- stopping it: the cleanup scripts, in a pod and outside one ------------------------------------

@pytest.mark.parametrize("cluster", [False, True])
def test_the_cleanup_stops_the_scenario_recorder_before_the_definitions_dump(cluster):
    rendered = render_entrypoint(cluster=cluster)
    cleanup = rendered[rendered.index("CLEANUP_EOF'") + len("CLEANUP_EOF'"):]
    cleanup = cleanup[:cleanup.index("\nCLEANUP_EOF")]
    scenario_stop = cleanup.index("/tmp/scenario_bag.pid")
    infra_stop = cleanup.index("/tmp/rosbag.pid")
    dump = cleanup.index("dump_message_definitions.py")
    monitor = cleanup.index("/tmp/monitor.pid")
    assert scenario_stop < infra_stop < dump < monitor


def test_the_cleanup_outside_a_pod_gives_a_recorder_a_bounded_wait_then_kills():
    """INT, up to 30 s for the close, KILL: the same shape as the pod's retry schedule, so a
    bag that closes slowly is closed rather than killed with no metadata."""
    rendered = render_entrypoint(cluster=False)
    helper = rendered[rendered.index("_stop_recorder() {"):rendered.index('_stop_recorder "scenario_bag"')]
    assert "--signal INT" in helper
    assert "-lt 300" in helper
    assert "kill -KILL" in helper


def test_the_cluster_cleanup_uses_the_retry_schedule_for_both_recorders():
    rendered = render_entrypoint(cluster=True)
    assert '_stop_daemon "scenario_bag" "/tmp/scenario_bag.pid" "INT" "INT/30/KILL/5"' in rendered
    assert '_stop_daemon "rosbag" "/tmp/rosbag.pid" "INT" "INT/30/KILL/5"' in rendered


# -- the storage preset ---------------------------------------------------------------------------

def test_the_preset_is_write_through_and_ships_with_the_run_scripts():
    preset = files("robovast.execution.data").joinpath(MCAP_STORAGE_CONFIG)
    assert preset.is_file()
    settings = [l for l in preset.read_text(encoding="utf-8").splitlines()
                if l.strip() and not l.lstrip().startswith("#")]
    assert settings == ["noChunking: true"]
    assert MCAP_STORAGE_CONFIG in execution.RESERVED_CONFIG_MOUNT_NAMES
    assert PRESET == f"/config/{MCAP_STORAGE_CONFIG}"


@pytest.mark.parametrize("cluster", [False, True])
def test_a_campaign_stages_the_preset_into_its_transient_dir(tmp_path, cluster):
    (tmp_path / "s.vast").write_text("version: 5\n", encoding="utf-8")
    (tmp_path / "s.osc").write_text("scenario x:\n    do serial:\n        wait elapsed(1s)\n",
                                    encoding="utf-8")
    out = tmp_path / "campaign"
    execution.prepare_campaign_configs(str(out), {
        "vast": str(tmp_path / "s.vast"), "scenario_file": str(tmp_path / "s.osc"),
        "configs": [{"name": "c1", "config": {}, "_config_block": {"name": "c1"},
                     "_read_files": []}], "execution": {"runs": 1}}, cluster=cluster)
    staged = out / "_transient" / MCAP_STORAGE_CONFIG
    assert staged.read_bytes() == \
        files("robovast.execution.data").joinpath(MCAP_STORAGE_CONFIG).read_bytes()


# -- a job of several runs needs an image that gives each run its directory ----------------------

def _packing_check(tmp_path, env, *, marker, reset_args, simulation="fakesim:Sim",
                   runner_base=None):
    """The shipped check, against a fake scenario-execution and simulation on PYTHONPATH."""
    pkg = tmp_path / "scenario_execution"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    if runner_base is None:
        runner_base = "RUNNER_RESET_ARGS = ('output_dir',)\n" if marker else ""
    (pkg / "scenario_execution_base.py").write_text(runner_base)
    (tmp_path / "fakesim.py").write_text(
        f"class Sim:\n    def reset(self, {reset_args}):\n        pass\n")
    rendered = render_entrypoint(cluster=True)
    start = rendered.index('    SIMULATION="${SIMULATION:-}"')
    end = rendered.index("    # Behaviour tree status log", start)
    script = "\n".join(['log() { echo "$*"; }', textwrap.dedent(rendered[start:end]),
                        "echo PASSED"])
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False,
                          env={"PATH": os.environ["PATH"], "PYTHONPATH": str(tmp_path),
                               "SIMULATION": simulation, **env})


_PACKED = {"OUTPUT_RESULT_PER_SCENARIO": "true"}


def test_a_job_of_several_runs_starts_on_an_image_that_gives_each_run_its_directory(tmp_path):
    out = _packing_check(tmp_path, _PACKED, marker=True, reset_args="output_dir=None")
    assert out.returncode == 0 and "PASSED" in out.stdout, out.stdout + out.stderr


@pytest.mark.parametrize("marker, reset_args", [(False, "output_dir=None"), (True, "world=None")])
def test_a_job_of_several_runs_fails_on_an_image_that_cannot(tmp_path, marker, reset_args):
    """Without scenario-execution handing reset() an output_dir, or a simulation taking it,
    every run's recording would land in the job's directory: the job fails, and says why."""
    out = _packing_check(tmp_path, _PACKED, marker=marker, reset_args=reset_args)
    assert out.returncode == 1 and "PASSED" not in out.stdout
    assert "cannot give each run its own directory" in out.stdout


def test_a_scenario_execution_that_does_not_import_is_named_as_such(tmp_path):
    """A scenario-execution that fails to import is not one lacking output_dir: the job
    names the import error."""
    out = _packing_check(tmp_path, _PACKED, marker=True, reset_args="output_dir=None",
                         runner_base="import a_dependency_that_is_missing\n")
    assert out.returncode == 1 and "PASSED" not in out.stdout
    assert "does not import here" in out.stdout, out.stdout
    assert "a_dependency_that_is_missing" in out.stdout, out.stdout


@pytest.mark.parametrize("simulation", ["{sims}/fakesim.py:Sim", "{sims}/fakesim.py"])
def test_a_simulation_given_as_a_file_is_checked_as_the_runner_loads_it(tmp_path, simulation):
    """scenario-execution takes `--simulation path/file.py[:Class]` as well as `module:Class`;
    the check resolves the same reference, so a file-path simulation can be packed."""
    sims = tmp_path / "sims"
    sims.mkdir()
    (sims / "fakesim.py").write_text("class Sim:\n    def reset(self, output_dir=None):\n"
                                     "        pass\n")
    out = _packing_check(tmp_path, _PACKED, marker=True, reset_args="output_dir=None",
                         simulation=simulation.format(sims=sims))
    assert out.returncode == 0 and "PASSED" in out.stdout, out.stdout + out.stderr


def test_a_module_with_an_empty_class_takes_its_single_class_as_the_runner_does(tmp_path):
    """scenario-execution takes `module:` as the module's single class, as it does a file."""
    out = _packing_check(tmp_path, _PACKED, marker=True, reset_args="output_dir=None",
                         simulation="fakesim:")
    assert out.returncode == 0 and "PASSED" in out.stdout, out.stdout + out.stderr


@pytest.mark.parametrize("simulation", ["{tmp}/missing.py:Sim", "missing_module:Sim",
                                        "fakesim:Missing", "fakesim"])
def test_a_simulation_that_does_not_resolve_is_named_as_such(tmp_path, simulation):
    """A reference that does not resolve is a wrong reference, not an image lacking the
    capability: the job fails naming the reference."""
    out = _packing_check(tmp_path, _PACKED, marker=True, reset_args="output_dir=None",
                         simulation=simulation.format(tmp=tmp_path))
    assert out.returncode == 1 and "PASSED" not in out.stdout
    assert "does not resolve here" in out.stdout, out.stdout


@pytest.mark.parametrize("body", ["pass", "reset = 3"])
def test_a_simulation_without_a_reset_is_named_as_such(tmp_path, body):
    """A class with no reset() to inspect fails the job in one line naming the simulation,
    not with a traceback."""
    (tmp_path / "nosim.py").write_text(f"class Sim:\n    {body}\n")
    out = _packing_check(tmp_path, _PACKED, marker=True, reset_args="output_dir=None",
                         simulation=f"{tmp_path}/nosim.py:Sim")
    assert out.returncode == 1 and "PASSED" not in out.stdout
    assert "has no reset() to inspect" in out.stdout, out.stdout
    assert "Traceback" not in out.stdout, out.stdout


def test_a_job_of_one_run_is_not_checked(tmp_path):
    out = _packing_check(tmp_path, {**_PACKED, "RUN_OUTPUT_DIR": "/out/cell/0"},
                         marker=False, reset_args="world=None")
    assert out.returncode == 0 and "PASSED" in out.stdout
