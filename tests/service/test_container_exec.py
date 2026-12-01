# Copyright (C) 2026 Frederik Pasch
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for container exec: the diagnostic that runs one command in an experiment image.

Two things these guard that are easy to lose:

- it must stay **unable to produce a campaign** — no campaign dir, no ``/out``, and an
  ``OUTPUT_DIR`` that dies with the container;
- the container's *lifetime* rules, which are subtle enough that the naive version of
  each was wrong first: a one-shot must not inherit a held container, an idle reap must
  not kill a running scenario, and replacing a container that is running something must
  be refused rather than inferred from a changed argument.

The runner is faked here (a real one needs a cluster); ``tests/service`` stays hermetic.
"""

import os
import time

import pytest

from robovast.service import container_exec as ce
from robovast.service.interface import ExecRequest

VAST = "configs/examples/ros2_basic/ros2_service.vast"
#: The slot of the container held for one source, which almost every test is about.
MINE = ce.user_slot(("workspace", "w"))


class FakeRunner:
    """Records what a runner was asked to do, and can pretend to be busy.

    Slot-aware, because the runner is: ``alive`` means :data:`MINE`'s container, which is
    what almost every test is about, ``busy`` answers for every slot, and ``live`` carries
    every slot so a test can assert that one slot's teardown left another alone.
    """

    def __init__(self):
        self.busy = False
        self.starts = []
        self.execs = []
        self.once = []
        self.stops = 0
        self.live = {}

    @property
    def alive(self):
        return self.live.get(MINE, False)

    @alive.setter
    def alive(self, value):
        self.live[MINE] = bool(value)

    def run_once(self, spec, limit_s, slot):
        self.once.append((spec.command, limit_s, slot))
        return (0, "once-out", "", False)

    def start_held(self, spec, deadline_s, slot):
        self.live[slot] = True
        self.starts.append((spec.config_name, deadline_s, slot))

    def exec_in_held(self, spec, limit_s, detach, slot):
        self.execs.append((spec.command, limit_s, detach, slot))
        return (0, "held-out", "", False)

    def stop_held(self, slot):
        self.stops += 1
        return bool(self.live.pop(slot, False))

    def held_workload_running(self, slot):
        return self.busy

    def held_container_alive(self, slot):
        return bool(self.live.get(slot, False))

    def sweep_held(self):
        gone = sorted(self.live)
        self.live.clear()
        return gone


def _spec(command="ls", config_name="", image="img:1"):
    spec = ce.ExecSpec(image=image, command=command, config_dir="", env={},
                       config_name=config_name)
    return spec


# -- request validation: refuse, never guess ---------------------------------


@pytest.mark.parametrize("kwargs, expected", [
    ({"command": "ls"}, "no source named"),
    ({"command": "ls", "workspace_id": "w", "campaign_id": "c"}, "name one source, not 2"),
    ({"command": "ls", "workspace_id": "w", "image_family": "family:robovast-roqsim"},
     "name one source, not 2"),
    ({"command": "  ", "workspace_id": "w"}, "nothing to run"),
    ({"command": "ls", "campaign_id": "c", "config_path": "p.vast"}, "needs workspace_id"),
    ({"command": "ls", "image_family": "family:robovast-roqsim", "config_name": "c"},
     "no configuration to stage"),
    ({"command": "  ", "image_family": "family:robovast-roqsim"}, "runs a command"),
])
def test_a_request_that_cannot_be_honoured_is_refused(kwargs, expected):
    with pytest.raises(ValueError, match=expected):
        ce.validate(ExecRequest(**kwargs))


@pytest.mark.parametrize("kwargs", [
    {"command": "ls", "workspace_id": "w"},
    {"command": "", "workspace_id": "w", "config_name": "c1"},
    {"command": "", "campaign_id": "c", "config_name": "c1"},
])
def test_a_well_formed_request_is_accepted(kwargs):
    ce.validate(ExecRequest(**kwargs))


# -- limits: derived, and the source is reported -----------------------------


def test_a_command_gets_the_fixed_cap_whatever_the_project_says():
    # The project's timeout bounds its *scenario*; it says nothing about how long a
    # diagnostic command may take, and a command needing longer wants a campaign.
    assert ce.derive_limit({"execution": {"timeout": 900}}, "ls") == (
        ce.COMMAND_LIMIT_S, ce.LIMIT_SOURCE_COMMAND)


def test_a_scenario_uses_the_projects_own_timeout():
    assert ce.derive_limit({"execution": {"timeout": 900}}, "") == (
        900, ce.LIMIT_SOURCE_CONFIG)


def test_an_absent_timeout_is_reported_as_a_default_not_silently_borrowed():
    # Never a cluster campaign's 1-hour fallback: an hour of life for a
    # diagnostic container is a leak. Reporting "default" is what tells the caller the
    # remedy is to set execution.timeout.
    limit, source = ce.derive_limit({"execution": {}}, "")
    assert (limit, source) == (ce.DEFAULT_SCENARIO_LIMIT_S, ce.LIMIT_SOURCE_DEFAULT)
    assert limit != 3600


def test_a_projects_long_timeout_is_not_clamped_by_the_container_deadline():
    # Clamping here would ignore a value the caller did supply.
    assert ce.deadline_for(900) > 900
    assert ce.deadline_for(60) == ce.IDLE_WAIT_CAP_S


# -- the environment a command runs under ------------------------------------


def test_output_never_points_at_the_campaign_mount():
    env = ce.build_env({}, {}, staged_config=True)
    assert env["OUTPUT_DIR"] == ce.OUTPUT_DIR
    assert not env["OUTPUT_DIR"].startswith("/out")
    assert env["SCENARIO_OUTPUT_DIR"] == ce.OUTPUT_DIR


def test_sysinfo_is_disabled_only_when_nothing_is_staged():
    # The bare-image case mounts no /config/collect_sysinfo.py, and under `set -e` the
    # entrypoint would abort on it before running the requested command. With a config
    # staged the script is there, so the run behaves like a campaign's.
    assert ce.build_env({}, {}, staged_config=False)["COLLECT_SYSINFO"] == "false"
    assert "COLLECT_SYSINFO" not in ce.build_env({}, {}, staged_config=True)


def test_the_projects_own_env_and_pre_command_still_apply():
    env = ce.build_env({}, {"env": [{"MY_VAR": "1"}], "pre_command": "/setup.sh"},
                       staged_config=True)
    assert env["MY_VAR"] == "1"
    assert env["PRE_COMMAND"] == "/setup.sh"


def test_no_virtual_display_is_started():
    assert ce.build_env({}, {}, staged_config=True)["ENABLE_X11"] == "false"


def test_no_display_is_handed_to_the_container(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":7")
    assert "DISPLAY" not in ce.build_env({}, {}, staged_config=True)


# -- argv: the run's entrypoint, not a hand-rolled prelude -------------------


def test_a_command_runs_through_the_entrypoint_via_bash():
    # Two things ride on this shape: the entrypoint sets up the run's environment (so
    # `ros2` is on PATH at all), and its stdout redirection is skipped precisely when
    # the argv mentions a shell — which is what returns a command's output to the caller.
    argv = _spec(command="ros2 pkg list").entrypoint_argv()
    assert argv == ["/config/entrypoint.sh", "bash", "-c", "ros2 pkg list"]
    assert "bash" in argv


def test_an_empty_command_runs_the_scenario_by_giving_the_entrypoint_no_argv():
    spec = _spec(command="")
    assert spec.entrypoint_argv() == ["/config/entrypoint.sh"]
    assert spec.runs_scenario


def test_a_detached_scenario_that_dies_immediately_is_reported_as_a_failure():
    """Starting is not the same as running, and the difference must not be silent."""
    script = _spec(command="").detached_start_script()
    # It checks the child is still alive, and surfaces the log when it is not.
    assert 'kill -0 "$pid"' in script
    assert "exited immediately" in script
    assert "tail -20" in script
    assert "exit 1" in script


def test_the_entrypoint_is_always_invoked_through_bash():
    """The staged ``entrypoint.sh`` is written 0644, so it must not be run directly: a
    detached start of ``/config/entrypoint.sh`` itself dies on the missing exec bit after
    the exec has returned 0, so a scenario that never ran reports as started."""
    spec = _spec(command="")
    assert "/bin/bash /config/entrypoint.sh" in spec.detached_start_script()
    foreground = _spec(command="ls").foreground_argv()
    assert "/bin/bash" in foreground
    assert foreground.index("/bin/bash") < foreground.index("/config/entrypoint.sh")


def test_the_runner_starts_a_detached_scenario_from_the_shared_script():
    """The start shell is assembled once, on the spec, so a fix to the liveness check
    reaches the runner rather than a copy of it."""
    import inspect

    from robovast.execution.cluster_execution.kube_exec_runner import KubeExecRunner
    source = inspect.getsource(KubeExecRunner.exec_in_held)
    assert "detached_start_script()" in source, "the runner rolls its own"
    assert "foreground_argv()" in source
    # ``nohup``/``mkdir -p`` only appear where the shell is actually assembled, so
    # this catches a reintroduced copy without tripping over prose about it.
    for built_inline in ("nohup", "mkdir -p", "kill -0"):
        assert built_inline not in source, \
            f"the runner builds the start script inline again ({built_inline})"


# -- lifetime: at most one container per slot --------------------------------


def test_a_one_shot_leaves_nothing_behind():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=False, slot=MINE, identity=("a",))
    assert mgr.state(MINE) is None
    assert not runner.alive


def test_a_one_shot_runs_in_a_container_of_its_own_and_leaves_the_held_one():
    # A clean container either way: the one-shot inherits nothing, and takes nothing away.
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=False, slot=MINE, identity=("a",))
    (_command, _limit, once_slot), = runner.once
    assert once_slot not in (MINE, "") and not ce.is_user_slot(once_slot)
    assert mgr.state(MINE) is not None
    assert runner.alive


def test_the_same_source_reuses_the_container():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert mgr.state(MINE).reused is False
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert mgr.state(MINE).reused is True
    assert len(runner.starts) == 1


def test_fresh_replaces_a_container_the_same_source_would_have_reused():
    """The question reuse cannot answer: have the bytes behind this tag changed?

    Identity keys on the image REF, and a floating tag does not change when what it
    points at does. So a caller checking whether a republished image has landed is
    answered from the copy the held container already has -- correctly, by the rules,
    and uselessly. Creating a container is what fetches the image, so `fresh` asks for
    exactly that and nothing else.
    """
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",), fresh=True)

    assert mgr.state(MINE).reused is False, "a replaced container is not a reused one"
    assert len(runner.starts) == 2


def test_fresh_is_not_part_of_the_identity():
    """It replaces what an identity addresses; it does not address something else.

    Were it folded into the identity, the container a `fresh` call created would be
    unreachable by every ordinary call after it -- so each check would strand a
    container, and the next plain call would build a third.
    """
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",), fresh=True)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))

    assert mgr.state(MINE).reused is True, "the container a fresh call made is reusable"
    assert len(runner.starts) == 1


def test_fresh_replaces_a_query_pool_container_too():
    """The pool is where an image check actually lands, so it is the case that matters.

    A query is held for minutes precisely so repeating it is cheap; that is what makes
    it the wrong instrument for asking whether the image moved, unless it can be told
    to start over.
    """
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=False, identity=("a",), query=True)
    starts_after_first = len(runner.starts)
    mgr.run(_spec(), 300, keep_alive=False, identity=("a",), query=True)
    assert len(runner.starts) == starts_after_first, "a repeated query reuses the pool"

    mgr.run(_spec(), 300, keep_alive=False, identity=("a",), query=True, fresh=True)
    assert len(runner.starts) == starts_after_first + 1


def test_a_different_configuration_replaces_an_idle_container_and_says_so():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("b",))
    assert mgr.state(MINE).reused is False
    assert len(runner.starts) == 2


def test_a_different_configuration_is_refused_while_something_is_still_running():
    # Replacing would kill a scenario the caller deliberately started — a destructive
    # act inferred from a changed argument rather than asked for.
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    runner.busy = True
    with pytest.raises(ValueError, match="stop_container"):
        mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("b",))
    assert len(runner.starts) == 1, "the live container must not have been replaced"


# -- callers: one held container per source, out of each other's reach -------

THEIRS = ce.user_slot(("workspace", "other"))


def test_two_callers_hold_a_container_each_at_once():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))

    assert runner.live[MINE] is True and runner.live[THEIRS] is True
    assert mgr.state(MINE).reused is False and mgr.state(THEIRS).reused is False
    assert [slot for _c, _l, _d, slot in runner.execs] == [MINE, THEIRS]
    # Each keeps its own: a follow-up joins the caller's container, not the newest one.
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert mgr.state(MINE).reused is True
    assert len(runner.starts) == 2


def test_one_callers_one_shot_leaves_anothers_held_container_alone():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))
    runner.busy = True     # their scenario is running
    stops = runner.stops

    mgr.run(_spec(), 300, keep_alive=False, slot=MINE, identity=("a",))

    assert runner.live[THEIRS] is True
    assert mgr.state(THEIRS) is not None
    assert runner.stops == stops, "a one-shot stopped a held container"


def test_one_callers_stop_leaves_anothers_held_container_alone():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))

    stopped = mgr.stop(MINE)

    assert stopped.stopped is True and stopped.target == ce.container_name(MINE)
    assert MINE not in runner.live
    assert runner.live[THEIRS] is True and mgr.state(THEIRS) is not None
    assert mgr.stop(MINE).stopped is False, "nothing of theirs is reached by asking again"


def test_a_run_outside_the_query_pool_needs_a_user_slot():
    mgr = ce.ContainerExecManager(FakeRunner())
    for slot in ("", ce.query_slot(("q",))):
        with pytest.raises(ValueError, match="not a user slot"):
            mgr.run(_spec(), 300, keep_alive=True, slot=slot, identity=("a",))


def test_beyond_the_cap_a_new_container_is_refused_and_none_is_taken(monkeypatch):
    from robovast.common.errors import ExecContainersFull
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, "2")
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))

    third = ce.user_slot(("campaign", "c"))
    with pytest.raises(ExecContainersFull, match="limit") as refused:
        mgr.run(_spec(), 300, keep_alive=True, slot=third, identity=("c",))
    assert "stop_container" in refused.value.next_step
    with pytest.raises(ExecContainersFull):
        mgr.run(_spec(), 300, keep_alive=False, slot=third, identity=("c",))
    assert runner.live == {MINE: True, THEIRS: True} and not runner.once

    # A source that already holds one keeps using it, and a stop makes room.
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.stop(THEIRS)
    mgr.run(_spec(), 300, keep_alive=True, slot=third, identity=("c",))
    assert runner.live[third] is True


def test_the_cap_is_the_default_while_the_service_states_none(monkeypatch):
    monkeypatch.delenv(ce.USER_POOL_MAX_ENV, raising=False)
    assert ce.user_pool_max() == ce.USER_POOL_MAX
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, " ")
    assert ce.user_pool_max() == ce.USER_POOL_MAX
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, "12")
    assert ce.user_pool_max() == 12


@pytest.mark.parametrize("raw", ["0", "-1", "two", "1.5", "²", "١"])
def test_a_cap_that_is_not_a_positive_integer_refuses_the_manager(monkeypatch, raw):
    """Named and refused, not replaced by the default the operator did not mean."""
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, raw)
    with pytest.raises(ValueError, match=ce.USER_POOL_MAX_ENV):
        ce.ContainerExecManager(FakeRunner())


def test_two_calls_starting_one_slot_start_it_once_and_keep_the_cap(monkeypatch):
    """The second call for a slot waits for the first's container and joins it; the
    first's release must not uncount the slot while the second still starts it."""
    import threading
    from robovast.common.errors import ExecContainersFull
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, "2")
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))
    starting, release = threading.Event(), threading.Event()
    start_held = runner.start_held

    def slow_start(spec, deadline_s, slot):
        starting.set()
        assert release.wait(5)
        start_held(spec, deadline_s, slot)

    runner.start_held = slow_start
    calls = [threading.Thread(target=mgr.run, args=(_spec(), 300),
                              kwargs={"keep_alive": True, "slot": MINE, "identity": ("a",)})
             for _ in range(2)]
    for call in calls:
        call.start()
    assert starting.wait(5)
    # Full while MINE starts: a third source is refused, not started alongside it.
    with pytest.raises(ExecContainersFull):
        mgr.run(_spec(), 300, keep_alive=False, slot=ce.user_slot(("campaign", "c")),
                identity=("c",))
    release.set()
    for call in calls:
        call.join(5)
        assert not call.is_alive()
    assert [slot for _c, _d, slot in runner.starts].count(MINE) == 1
    assert mgr.state(MINE).reused is True
    assert not mgr._starting and not mgr._slot_locks


def test_a_held_slot_reaped_before_it_is_reused_is_counted_again(monkeypatch):
    from robovast.common.errors import ExecContainersFull
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, "2")
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))
    third = ce.user_slot(("campaign", "c"))
    claim = mgr._claim

    def reaped_then_claim(slot):
        # The reaper drops MINE and another source takes its place before MINE's
        # caller is counted: restarting MINE now would make three.
        if slot == MINE:
            mgr.stop(MINE)
            mgr.run(_spec(), 300, keep_alive=True, slot=third, identity=("c",))
        claim(slot)

    mgr._claim = reaped_then_claim
    with pytest.raises(ExecContainersFull):
        mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert MINE not in runner.live and len(runner.live) == 2


def test_a_running_one_shot_counts_against_the_cap(monkeypatch):
    from robovast.common.errors import ExecContainersFull
    monkeypatch.setenv(ce.USER_POOL_MAX_ENV, "1")
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    refused = []

    def run_once(spec, limit_s, slot):
        try:
            mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))
        except ExecContainersFull as e:
            refused.append(e)
        return (0, "", "", False)

    runner.run_once = run_once
    mgr.run(_spec(), 300, keep_alive=False, slot=MINE, identity=("a",))
    assert refused, "a held container started while the one-shot ran"
    # Over once it returned.
    mgr.run(_spec(), 300, keep_alive=True, slot=THEIRS, identity=("b",))


def test_a_scenario_is_detached_but_a_command_is_not():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(command=""), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert runner.execs[-1][2] is True
    mgr.run(_spec(command="ls"), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert runner.execs[-1][2] is False


def test_stopping_reports_truthfully_and_is_idempotent():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert mgr.stop(MINE).stopped is True
    # "there was nothing to stop" is an empty result, not a failure.
    assert mgr.stop(MINE).stopped is False


def test_a_stray_container_is_stopped_even_without_a_record():
    # A container can outlive the record (a service restart); reaping it by name is why
    # the name is fixed.
    runner = FakeRunner()
    runner.alive = True
    mgr = ce.ContainerExecManager(runner)
    assert mgr.stop(MINE).stopped is True


# -- a record is not a container --------------------------------------------


def test_a_slot_whose_container_died_is_not_reused():
    """A held container carries a deadline of its own and dies when it reaches it, leaving
    a record behind that still says it is held. Trusting the record sends the next command
    into a corpse, and the exec that fails there reports that nothing on this deployment
    can exec at all -- a verdict about the cluster drawn from one dead pod."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert len(runner.starts) == 1

    runner.alive = False                      # its deadline killed it; the record remains
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))

    assert len(runner.starts) == 2, "a dead container was reused instead of replaced"


def test_the_reaper_drops_a_slot_whose_container_is_gone():
    """A slot whose container died on its own is dropped by the reaper; nothing else
    notices it."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    runner.alive = False

    deadline = time.monotonic() + 5
    while mgr.state(MINE) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mgr.state(MINE) is None, "a slot whose container is gone was kept"


def test_a_probe_that_cannot_answer_replaces_rather_than_reuses():
    """The reuse decision takes the opposite default to the reaper's, because the risks are
    not symmetric: replacing a container that was in fact fine costs a restart, while
    reusing one that has died sends the next command into a corpse and reports that as the
    deployment being unable to exec."""

    class Unanswerable(FakeRunner):
        def held_container_alive(self, slot):
            raise RuntimeError("the runner could not be asked")

    runner = Unanswerable()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert len(runner.starts) == 2, "an unconfirmable container was reused"


def test_a_probe_that_cannot_answer_does_not_reap_a_live_container():
    """Unanswerable reads as alive, for the same reason an unanswerable busyness probe
    reads as busy: this decides whether to tear a container down, and a runner that cannot
    answer is not evidence that there is nothing there."""

    class Unanswerable(FakeRunner):
        def held_container_alive(self, slot):
            raise RuntimeError("the runner could not be asked")

    runner = Unanswerable()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    time.sleep(0.3)
    assert mgr.state(MINE) is not None, "a live container was reaped on a failed probe"


# -- the reaper's two clocks ------------------------------------------------


def test_an_idle_container_is_reaped(monkeypatch):
    monkeypatch.setattr(ce, "IDLE_REAP_S", 0.2)
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    deadline = time.monotonic() + 5
    while mgr.state(MINE) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mgr.state(MINE) is None
    assert not runner.alive


def test_a_running_workload_is_not_idle_reaped(monkeypatch):
    # The bug this prevents: a scenario is running while the exec surface looks idle,
    # so an idle clock that ignored live processes would kill the work it was started for.
    monkeypatch.setattr(ce, "IDLE_REAP_S", 0.2)
    runner = FakeRunner()
    runner.busy = True
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    time.sleep(0.6)
    assert mgr.state(MINE) is not None
    assert mgr.state(MINE).idle_expires_in_s is None, "no idle countdown while busy"


def test_the_hard_deadline_fires_even_with_a_running_workload():
    runner = FakeRunner()
    runner.busy = True
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    mgr._held[MINE]["deadline"] = time.monotonic() + 0.1
    deadline = time.monotonic() + 5
    while mgr.state(MINE) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mgr.state(MINE) is None


def test_an_unanswerable_probe_counts_as_busy_rather_than_reaping_a_live_run():
    class Unreachable(FakeRunner):
        def held_workload_running(self, slot):
            raise RuntimeError("docker unreachable")

    runner = Unreachable()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("a",))
    assert mgr.state(MINE).idle_expires_in_s is None


# -- staging ----------------------------------------------------------------


def _staged(config_name, command):
    return ce.stage(VAST, config_name, cluster=False, command=command)


def test_the_bare_image_case_stages_only_the_entrypoint():
    # Expanding a config tree to answer "does this import?" would put a seconds-long
    # check back on the variation-plugin path.
    spec, _data, _limit, _src = _staged("", "ls")
    try:
        assert sorted(os.listdir(spec.config_dir)) == ["entrypoint.sh"]
    finally:
        spec.close()


def test_a_staged_config_carries_the_full_config_set():
    # Omitting monitor_resources.py is not a crash but something worse:
    # start-stop-daemon --background forks fine, writes the pidfile, and the daemon dies
    # silently — a degradation the run would report as healthy.
    spec, _data, _limit, _src = _staged("minimal", "")
    try:
        staged = os.listdir(spec.config_dir)
        for required in ("entrypoint.sh", "monitor_resources.py", "collect_sysinfo.py",
                         "ros2_service.osc", "scenario.config"):
            assert required in staged, f"{required} missing from the staged /config"
    finally:
        spec.close()


def test_the_parameter_file_lands_where_the_entrypoint_already_looks():
    # A campaign stages a single config's parameters at <config>/_config/scenario.config,
    # which is the entrypoint's own default — so no SCENARIO_PARAMETER_FILE override.
    spec, _data, _limit, _src = _staged("minimal", "")
    try:
        assert os.path.isfile(os.path.join(spec.config_dir, "scenario.config"))
        assert "SCENARIO_PARAMETER_FILE" not in spec.env
    finally:
        spec.close()


def test_an_unknown_config_name_is_refused_with_the_available_names():
    from robovast.common.errors import CampaignConfigError
    with pytest.raises(CampaignConfigError, match="minimal"):
        _staged("no-such-config", "ls")


def test_the_entrypoint_is_rendered_for_where_it_will_run():
    # A cluster campaign's entrypoint carries cluster init and S3-mirroring post-run
    # logic; running that locally would be wrong. This is why a campaign's own staged
    # entrypoint is never reused, only its config.
    local, _d, _l, _s = ce.stage(VAST, "", cluster=False, command="ls")
    cluster, _d2, _l2, _s2 = ce.stage(VAST, "", cluster=True, command="ls")
    try:
        local_text = open(os.path.join(local.config_dir, "entrypoint.sh")).read()
        cluster_text = open(os.path.join(cluster.config_dir, "entrypoint.sh")).read()
        assert local_text != cluster_text
        assert "@@" not in local_text and "@@" not in cluster_text
        assert "fixuid" in local_text, "the non-cluster init block is missing"
    finally:
        local.close()
        cluster.close()


def test_a_scenario_run_reports_where_its_output_went():
    # entrypoint.sh redirects its own stdout when given no argv, so a started scenario's
    # output is a file in the container and `stdout` comes back near-empty. Returning the
    # path is what keeps that from looking like a broken tool.
    scenario, _d, _l, _s = _staged("minimal", "")
    command, _d2, _l2, _s2 = _staged("minimal", "ls")
    try:
        assert scenario.log_path.startswith(ce.OUTPUT_DIR)
        assert command.log_path == ""
    finally:
        scenario.close()
        command.close()


def test_staging_is_cleaned_up_and_survives_a_held_container():
    spec, _data, _limit, _src = _staged("minimal", "ls")
    staging = spec._staging_dir
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner)
    mgr.run(spec, 300, keep_alive=True, slot=MINE, identity=("a",))
    # Still mounted as /config while the container is held.
    assert os.path.isdir(staging)
    mgr.stop(MINE)
    assert not os.path.exists(staging), "the held container's /config leaked"


def test_a_result_names_the_image_it_ran_even_without_a_held_container():
    # The usual image check is a one-shot, and a project resolved from a stale checkout
    # produces output indistinguishable from a current one. The identity is the only thing
    # that separates them, so it cannot depend on --keep-alive.
    spec, _data, _limit, _src = _staged("minimal", "ls")
    spec.image_identity = "build:exp@abc123"
    try:
        result = ce.result_from((0, "", "", False), spec=spec, limit_s=300,
                                limit_source=ce.LIMIT_SOURCE_COMMAND, duration_s=0.1,
                                container=None)
        assert result.container.image == "build:exp@abc123"
        assert result.container.kept is False
    finally:
        spec.close()


def test_a_one_shot_cleans_up_its_own_staging():
    spec, _data, _limit, _src = _staged("minimal", "ls")
    staging = spec._staging_dir
    ce.ContainerExecManager(FakeRunner()).run(spec, 300, keep_alive=False, slot=MINE,
                                              identity=("a",))
    assert not os.path.exists(staging)


# -- the project's .vast, refusing ambiguity --------------------------------


def test_a_project_directory_with_several_vast_files_must_name_one(tmp_path):
    (tmp_path / "a.vast").write_text("version: 7\n")
    (tmp_path / "b.vast").write_text("version: 7\n")
    with pytest.raises(ValueError, match="several .vast files"):
        ce.vast_in_dir(str(tmp_path))
    assert ce.vast_in_dir(str(tmp_path), "a.vast").endswith("a.vast")


def test_a_project_directory_with_no_vast_file_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="no .vast file"):
        ce.vast_in_dir(str(tmp_path))


# -- slots: the caller's container is not collateral of a read-only query ------


def test_a_one_shot_does_not_touch_a_held_query_container():
    """A plain exec must not throw away a query container that cost 7-15 s to start."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, identity=("q",), query=True)
    slot = ce.query_slot(("q",))
    assert runner.live[slot] is True

    mgr.run(_spec(), 300, keep_alive=False, slot=MINE, identity=("user",))
    assert runner.live.get(slot) is True, "a one-shot must not reap the query pool"


def test_a_query_does_not_destroy_the_callers_held_container():
    """A read-only introspection call must leave a held container, and what was written
    in it, where it was."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("mine",))
    assert mgr.state(MINE) is not None

    mgr.run(_spec(), 300, keep_alive=True, identity=("q",), query=True)
    assert mgr.state(MINE) is not None, "the caller's container must survive a query"
    assert runner.live[MINE] is True


def test_two_images_of_one_campaign_get_two_query_containers():
    """A pool, not a second single slot.

    The introspection tools span several images *within one campaign* — the world check
    asks the simulator's, describe_scenario the scenario's. One query slot would evict on
    every alternation and leave both tools slower than they were before the pool existed.
    """
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, identity=("sim",), query=True)
    mgr.run(_spec(), 300, keep_alive=True, identity=("scen",), query=True)

    assert runner.live[ce.query_slot(("sim",))] is True
    assert runner.live[ce.query_slot(("scen",))] is True
    assert len(runner.starts) == 2

    # ...and asking the first again reuses rather than restarts it.
    mgr.run(_spec(), 300, keep_alive=True, identity=("sim",), query=True)
    assert len(runner.starts) == 2, "a repeat query must not start a container"


def test_the_query_pool_evicts_rather_than_growing():
    """Bounded: an agent walking many workspaces must not accumulate a container each."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    for i in range(ce.QUERY_POOL_MAX + 2):
        mgr.run(_spec(), 300, keep_alive=True, identity=(f"w{i}",), query=True)
    held = [s for s in runner.live if s.startswith(ce.SLOT_QUERY_PREFIX)]
    assert len(held) <= ce.QUERY_POOL_MAX
    # The oldest went, the newest stayed.
    assert ce.query_slot(("w0",)) not in runner.live
    assert runner.live[ce.query_slot((f"w{ce.QUERY_POOL_MAX + 1}",))] is True


def test_a_query_container_outlives_the_user_slots_idle_window():
    """Their lifetimes are deliberately different, and the difference is the point.

    The user slot holds state somebody created, so it is reaped quickly. A query container
    holds a warm image and nothing else, so reaping it costs only the next caller's
    latency — which is why it gets its own, far longer, window.
    """
    assert ce.QUERY_IDLE_REAP_S > ce.IDLE_REAP_S
    assert ce.QUERY_IDLE_WAIT_CAP_S > ce.IDLE_WAIT_CAP_S


def test_stop_container_leaves_the_query_pool_alone():
    """``stop_container`` means the caller's. Reaping their query containers with it would
    make the next introspection call pay a cold start they never asked for."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("mine",))
    mgr.run(_spec(), 300, keep_alive=True, identity=("q",), query=True)

    mgr.stop(MINE)
    assert MINE not in runner.live
    assert runner.live[ce.query_slot(("q",))] is True

    # Shutdown, by contrast, takes everything.
    mgr.stop_all()
    assert not runner.live


def test_every_slot_is_reported_so_the_runner_is_not_read_as_emptier_than_it_is():
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    mgr.run(_spec(), 300, keep_alive=True, slot=MINE, identity=("mine",))
    mgr.run(_spec(), 300, keep_alive=True, identity=("q",), query=True)
    states = mgr.states()
    assert set(states) == {MINE, ce.query_slot(("q",))}


def test_a_query_slot_key_is_a_usable_container_name():
    """It is hashed rather than spelled: the identity carries a workspace id and a path,
    and a container name has a length limit and a character set a path does not respect."""
    slot = ce.query_slot(("ws-1", "", "deep/nested/path.vast", "", "img:1", False))
    name = ce.container_name(slot)
    assert name.startswith(ce.CONTAINER_NAME + "-")
    assert "/" not in name and len(name) < 64
    assert ce.container_name(MINE).startswith(ce.CONTAINER_NAME + "-")


# -- holding a variation's auxiliary container -------------------------------


def _aux_spec():
    from robovast.common.variation.container_runner import ContainerSpec
    return ContainerSpec(image="ghcr.io/example/builder", command_prefix=["build"])


def _held_aux():
    """The spec a caller hands ``hold``: an image to be, and no command to run."""
    return ce.ExecSpec(image="ghcr.io/example/builder", command="", config_dir="",
                       env={}, aux_spec=_aux_spec())


def test_holding_starts_a_container_and_runs_nothing_in_it():
    """The other shape of held container: the caller wants the container, not an answer.

    A variation's commands arrive later and repeatedly, from the plugin composing against
    it, so ``hold`` must not exec anything — ``run`` always does.
    """
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    slot = mgr.hold(_held_aux(), ("aux", "preview-abc", "aux-builder"), 300)
    assert runner.live[slot] is True
    assert runner.execs == []


def test_holding_the_same_project_twice_reuses_one_container():
    """The whole point of holding: an authoring loop previews the same file repeatedly."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    identity = ("aux", "preview-abc", "aux-builder")
    first = mgr.hold(_held_aux(), identity, 300)
    mgr.release_hold(first)
    second = mgr.hold(_held_aux(), identity, 300)
    assert second == first
    assert len(runner.starts) == 1, "a second preview must not pay a cold start"


def test_releasing_a_hold_does_not_stop_the_container():
    """Two things ride on this: the next preview stays warm, and two previews running at
    once cannot destroy each other's container — which a per-call session did."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    identity = ("aux", "preview-abc", "aux-builder")
    outer = mgr.hold(_held_aux(), identity, 300)
    inner = mgr.hold(_held_aux(), identity, 300)
    mgr.release_hold(inner)
    assert runner.live[outer] is True, "the other holder is still composing against it"
    mgr.release_hold(outer)
    assert runner.live[outer] is True, "idleness reaps it, not a release"


def test_an_aux_hold_shares_the_query_pools_cap():
    """Deliberately one pool: a warm helper image and a warm query image are the same kind
    of thing competing for one runner, and one cap is what keeps the total bounded."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    for i in range(ce.QUERY_POOL_MAX + 2):
        mgr.hold(_held_aux(), ("aux", f"preview-{i}", "aux-builder"), 300)
    held = [s for s in runner.live if s != MINE]
    assert len(held) <= ce.QUERY_POOL_MAX


def test_a_held_aux_container_is_reaped_on_idleness_like_a_query_one():
    """It holds a warm image and nothing else: a runner mirrors its workspace around every
    command, so there is no state in there that reaping could lose."""
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    slot = mgr.hold(_held_aux(), ("aux", "preview-abc", "aux-builder"), 300)
    assert mgr._idle_reap_s(slot) == ce.QUERY_IDLE_REAP_S
    assert mgr._idle_cap_s(slot) == ce.QUERY_IDLE_WAIT_CAP_S


def test_a_held_container_is_not_idle_until_its_last_holder_lets_go(monkeypatch):
    """A holder's commands do not pass through the manager -- the runner execs into the
    container directly -- so between two of them nothing distinguishes it from an idle one.
    Idleness is measured from the release, however long the hold."""
    monkeypatch.setattr(ce, "QUERY_IDLE_REAP_S", 0.2)
    runner = FakeRunner()
    mgr = ce.ContainerExecManager(runner, poll_s=0.05)
    identity = ("aux", "preview-abc", "aux-builder")
    outer = mgr.hold(_held_aux(), identity, 300)
    inner = mgr.hold(_held_aux(), identity, 300)
    assert mgr.state(outer).idle_expires_in_s is None, "no idle countdown while held"
    mgr.release_hold(inner)
    time.sleep(0.6)
    assert runner.live.get(outer) is True, "one holder is still composing against it"
    mgr.release_hold(outer)
    deadline = time.monotonic() + 5
    while mgr.state(outer) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mgr.state(outer) is None, "released by every holder, it is idle and reaped"


# -- one container's /config is one configuration's -------------------------------------


def _generated_tree(tmp_path, configs, per_config_files=()):
    """A generated campaign tree with *configs*, each carrying the same staged file."""
    generated = tmp_path / "generated"
    (generated / "_config").mkdir(parents=True)
    (generated / "_config" / "scenario.osc").write_text("scenario nav:\n")
    (generated / "_transient").mkdir(parents=True)
    (generated / "_transient" / "entrypoint.sh").write_text("#!/bin/sh\n")
    for name in configs:
        for rel in per_config_files:
            path = generated / name / "_config" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"owner: {name}\n")
    return str(generated)


def test_a_staged_configurations_files_land_at_the_mount_root(tmp_path):
    """The same place a campaign run puts them, so an exec answers about the same files the
    run would open."""
    generated = _generated_tree(tmp_path, ["cfg-a"], ["files/nav2_params.yaml"])
    mount = ce._assemble_config_mount(str(tmp_path / "staging"), generated,
                                      {"configs": [{"name": "cfg-a"}]})
    staged = os.path.join(mount, "files", "nav2_params.yaml")
    assert os.path.isfile(staged)
    assert "cfg-a" in open(staged, encoding="utf-8").read()


def test_two_configurations_cannot_share_one_mount(tmp_path):
    """The selector is a glob, so it can match several -- and one `/config` cannot be two
    cells' at once. Refused rather than resolved by whichever was copied last."""
    generated = _generated_tree(tmp_path, ["cfg-a", "cfg-b"], ["files/nav2_params.yaml"])
    with pytest.raises(ValueError, match="one configuration"):
        ce._assemble_config_mount(
            str(tmp_path / "staging"), generated,
            {"configs": [{"name": "cfg-a"}, {"name": "cfg-b"}]})


def test_the_catalog_is_what_the_command_printed_not_what_it_spelled():
    """An image's entrypoint echoes the command before running it, so a JSON object written
    in a command's own text is on the stream ahead of that command's output. Reading from the
    front picks the echo, whose shape is plausible enough to flatten to nothing -- an empty
    catalog reported as a successful one."""
    from robovast.service.image_catalog import DOCS_COMMAND, catalog_json
    banner = f"[INFO] [1.0] [entrypoint]: Executing custom command: bash -c {DOCS_COMMAND}\n"
    printed = '{"items": [{"name": "interfaces", "source": "roqsim", "text": "a {brace}"}]}\n'

    assert catalog_json(banner + printed)["items"][0]["name"] == "interfaces"


def test_an_image_that_logs_after_its_catalog_is_still_read():
    """Ending the output is the strong signal, not a requirement: an image with a trailing
    line would otherwise go from answering to refusing."""
    from robovast.service.image_catalog import catalog_json
    assert catalog_json('{"items": [1]}\nbye\n') == {"items": [1]}


def test_an_archived_campaign_is_read_as_archived(tmp_path):
    """A campaign's own ``_config/`` already ran and cannot be edited, so a key the schema
    has since retired changed nothing when it ran. Reading it strictly makes a finished
    campaign unreadable -- and there is no edit its owner could make to satisfy the read."""
    from robovast.common.migrations.config import SUPPORTED_CONFIG_VERSION
    from robovast.service.container_exec import stage

    # The current version, so the strict read refuses the retired key and not the version.
    vast = tmp_path / "p.vast"
    vast.write_text(
        f"version: {SUPPORTED_CONFIG_VERSION}\n"
        "configuration:\n"
        "- name: only\n"
        "execution:\n"
        "  scenario_file: s.osc\n"
        "  runs: 1\n"
        "  containers:\n"
        "    scenario:\n"
        "      resources: {cpu: 1, memory: 1Gi}\n"
        "  local:\n"
        "    gui:\n"
        "      parameter_overrides:\n"
        "      - use_rviz: \"True\"\n",
        encoding="utf-8")

    with pytest.raises(ValueError, match="local"):
        stage(str(vast), "", cluster=True, command="echo hi")

    spec, _data, _limit, _source = stage(str(vast), "", cluster=True, command="echo hi",
                                         archived=True)
    spec.close()
