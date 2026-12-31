"""Run one command in an experiment image — the runner-agnostic half.

This is a **diagnostic**: it answers "is this container set up correctly?" and "does
this one config run?" without producing a campaign. Nothing it does is durable, and
that is enforced structurally rather than by convention — no campaign directory is
created, ``/out`` is never mounted, and ``OUTPUT_DIR`` points inside the container so
it dies with it. A caller cannot accidentally mistake its output for a result.

What lives here: request validation, limit derivation, the staging that turns a project
into a mountable ``/config``, the environment the command runs under, and the
single-container state machine plus its reaper. What lives in a transport: actually
starting a container and exec'ing in it, via :class:`ExecRunner`.

Two invariants worth stating, because both were deliberate choices:

- **At most one exec container exists per slot**, named :func:`container_name` of it.
  A *user* slot belongs to one source (:func:`user_slot`): the workspace, the campaign or
  the image family an exec names, which is the container ``exec_in_container`` holds and
  ``stop_container`` stops for that source, and no other caller's call reaches it. Beside
  them is a bounded pool of *query* containers for read-only introspection, which no caller
  holds state in, and each one-shot gets a slot of its own for as long as it runs. Strays
  are swept by :data:`POD_LABEL`, since no slot's key survives a restart.
- **The command runs through the run's own ``entrypoint.sh``**, never a hand-rolled
  prelude. The environment a scenario sees (the ROS overlay, ``/ws/install``, the
  init block, ``execution.env``, ``PRE_COMMAND``) is defined there and will grow; a
  diagnostic that reconstructed it would drift and answer a different question than
  the run.
"""

import contextlib
import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from typing import Optional, Protocol

from robovast.common.execution import (MCAP_STORAGE_CONFIG, prepare_campaign_configs,
                                       render_entrypoint, scenario_env)
from robovast.common.errors import ExecContainersFull
from robovast.service.interface import ExecContainerState, ExecRequest, ExecResult, ExecStopResult

logger = logging.getLogger(__name__)

#: The held container's name, distinct from anything a campaign runs.
CONTAINER_NAME = "robovast-exec"
#: Cluster equivalent, for finding and reaping strays. Deliberately shared by every slot:
#: a stray sweep has to find *all* of them, including a query container whose slot key
#: nothing remembers after a restart.
POD_LABEL = "app=robovast-exec"


#: Everything the entrypoint writes goes here: inside the container, so it dies with it.
#: ``entrypoint.sh`` needs *somewhere* writable — it runs ``mkdir -p``/``tee`` under
#: ``set -e`` before anything else — and that somewhere must not be ``/out``.
OUTPUT_DIR = "/tmp/robovast-exec"

#: A command gets a fixed cap; anything needing longer wants a campaign. Defined with the
#: address space in ``service/interface.py``, because a client sizes its read timeout by
#: the same number and must not import the server to learn it.
from robovast.service.interface import COMMAND_LIMIT_S  # pylint: disable=wrong-import-position

#: Used when a scenario is asked for but the project sets no ``execution.timeout``. The
#: cluster's 1-hour campaign fallback is deliberately not inherited: an hour of life for
#: a diagnostic container is a leak, not a limit.
DEFAULT_SCENARIO_LIMIT_S = 300
#: Reaped this long after the last command — but only while nothing we started is
#: running, or a scenario would be killed while it worked.
IDLE_REAP_S = 60
#: Ceiling on idle waiting, so a held container cannot be kept alive indefinitely by a
#: caller that pokes it every 59 seconds.
IDLE_WAIT_CAP_S = 300

#: Prefix of a *user* slot's key: the container one source holds for
#: ``exec_in_container``'s follow-up calls, with whatever its caller started or wrote.
SLOT_USER_PREFIX = "u"
#: Prefix of a one-shot's slot: a container that lives for one call and is held by nobody.
SLOT_ONCE_PREFIX = "o"
#: Prefix of a *query* slot's key. Query slots hold nothing but a warm image — a
#: read-only introspection command is run in them and nothing is left behind — which is
#: why they get their own, far longer, lifetimes below: reaping one costs only latency,
#: while reaping the user's costs them their session. Keeping the two policies apart is
#: the whole reason slots are named rather than counted.
SLOT_QUERY_PREFIX = "q"

#: Query slots: long enough to cover an authoring loop (a `.vast` edited, validated,
#: edited again), because the alternative is paying a 7–15 s cold container each time.
QUERY_IDLE_REAP_S = 600
#: And a ceiling that does NOT force a cold restart mid-session. :data:`IDLE_WAIT_CAP_S`
#: exists to stop a caller keeping *their* container alive forever by poking it; a query
#: container has no such state to keep alive, so the ceiling is only a backstop.
QUERY_IDLE_WAIT_CAP_S = 3600
#: How many query containers may be held at once, LRU-evicted beyond it. A cap and not an
#: unbounded map: the introspection tools span several images *within one campaign* (the
#: simulator's, the scenario's), so one slot would thrash — but an agent iterating over
#: workspaces would otherwise accumulate a container per project, which is a leak wearing
#: a reaper.
QUERY_POOL_MAX = 3
#: How many containers callers may have at once while :data:`USER_POOL_MAX_ENV` is unset:
#: user slots held plus one-shots running. Refused beyond it rather than evicted, since
#: every one of them is somebody's work. Each is a pod on the node reserve the service keeps
#: for its own short-lived work, and a held one can carry a whole stack's memory.
USER_POOL_MAX = 6
#: Set in the service's environment to allow callers another number of containers.
USER_POOL_MAX_ENV = "ROBOVAST_EXEC_CONTAINERS_MAX"
#: Added to a workload's own limit before the hard stop, so the workload hits its
#: timeout first and reports it, rather than vanishing with the container.
DEADLINE_GRACE_S = 30


def user_pool_max() -> int:
    """How many containers callers may have at once, as the service's environment states it.

    Raises, naming :data:`USER_POOL_MAX_ENV`, on a value that is not a positive integer: a
    cap that silently fell back to the default would not be the one its operator meant.
    """
    raw = os.environ.get(USER_POOL_MAX_ENV, "").strip()
    if not raw:
        return USER_POOL_MAX
    if not (raw.isascii() and raw.isdecimal()) or int(raw) < 1:
        raise ValueError(f"{USER_POOL_MAX_ENV} must be a positive number of exec containers; "
                         f"it is {raw!r}")
    return int(raw)

def container_name(slot: str) -> str:
    """The container/pod name backing *slot*."""
    return f"{CONTAINER_NAME}-{slot}"


def _slot_key(prefix: str, value: tuple) -> str:
    # Hashed rather than spelled out: the value carries ids and paths, and a container name
    # has a length limit and a character set that a path does not respect.
    return prefix + hashlib.sha1(repr(value).encode("utf-8")).hexdigest()[:10]


def query_slot(identity: tuple) -> str:
    """A stable, name-safe slot key for a query container of *identity*."""
    return _slot_key(SLOT_QUERY_PREFIX, identity)


def user_slot(source: tuple) -> str:
    """The slot of the container held for *source*, a ``(kind, id)`` pair.

    The source an exec names, not the credential it came with: every caller presents the
    same shared token, and a principal's name is self-declared and may be absent, while a
    source is named on every call, stop included, and is what deciding who may reach a
    workspace or a campaign already turns on.
    """
    return _slot_key(SLOT_USER_PREFIX, source)


def is_user_slot(slot: str) -> bool:
    """Whether *slot* is a source's held container (:func:`user_slot`)."""
    return slot.startswith(SLOT_USER_PREFIX)


LIMIT_SOURCE_COMMAND = "command"
LIMIT_SOURCE_CONFIG = "execution.timeout"
LIMIT_SOURCE_DEFAULT = "default"


class ExecRunner(Protocol):
    """The runner half: a *named* held container, started and exec'd into.

    Implemented by ``KubeExecRunner`` (an aux pod).

    Every operation on a container of its own takes a *slot*, and the container it addresses
    is :func:`container_name` of it, so callers that hold different slots never reach each
    other's container.
    """

    def run_once(self, spec: "ExecSpec", limit_s: int,
                 slot: str) -> tuple[int, str, str, bool]:
        """Run the command in a throwaway container for *slot*.

        Returns exit/stdout/stderr/timed_out.
        """

    def start_held(self, spec: "ExecSpec", deadline_s: int, slot: str) -> None:
        """Start *slot*'s container, idle, so commands can be exec'd into it.

        With :attr:`ExecSpec.aux_spec` set the container is a variation's helper image:
        nothing is staged into it and it is created from the aux manifest.
        """

    def exec_in(self, target, argv: list, limit_s: int) -> tuple[int, str, str, bool]:
        """Run *argv* in an **already-running** container named by *target*.

        The runner half of every exec, with the container to enter as a parameter rather
        than a constant. *target* is opaque -- a ``(pod, container)`` pair -- so a caller
        obtains one from the runner rather than constructing it. That is what lets one
        primitive serve the held diagnostic container *and* a live job's.
        """

    def stream_in(self, target, argv: list, *, limit_s: float, on_line, should_stop,
                  env: dict | None = None) -> tuple[int | None, bool]:
        """Run *argv* in *target* and hand every line it prints to *on_line* as it appears.

        :meth:`exec_in` for a command whose output is the point *while it runs* -- a tap on a
        live run -- rather than a result read once it is over. Stdout and stderr both reach
        *on_line*, without their newline: a tap whose tool complains on stderr must show the
        complaint, or it reads as a stream that printed nothing.

        *limit_s* bounds the command; past it the runner ends the exec and reports
        ``(124, True)``, as :meth:`exec_in` does. *should_stop* is polled between reads and a
        true answer ends the exec at once with ``(None, False)``: there is no exit status to
        report for a process that was cut off rather than waited for.

        **Ending the exec does not end the process in the container**: closing a
        ``pods/exec`` stream signals nothing. A caller that needs the process gone wraps it in a bound of
        its own (``timeout``), which is what the tap does.
        """

    def exec_in_held(self, spec: "ExecSpec", limit_s: int, detach: bool,
                     slot: str) -> tuple[int, str, str, bool]:
        """Run the command inside *slot*'s container -- :meth:`exec_in` at its own target."""

    def stop_held(self, slot: str) -> bool:
        """Stop *slot*'s container. True if one was there."""

    def held_workload_running(self, slot: str) -> bool:
        """True if anything besides *slot*'s idle PID 1 is still running."""

    def held_container_alive(self, slot: str) -> bool:
        """True while *slot*'s container exists and is running.

        Distinct from :meth:`held_workload_running`, which asks whether anything is *busy*
        inside a container it already assumes is there -- and which answers "busy" when it
        cannot tell, so that an unanswerable probe never reaps a live run. That rule makes
        it useless for this question, which is the opposite one: a held container carries a
        deadline of its own and dies when it reaches it, so a record saying one is held is
        not evidence that it still is. Exec'ing into what is left fails in a way that reads
        as the deployment being unable to exec at all.
        """

    def sweep_held(self) -> list:
        """Remove **every** exec container this runner owns; return what went.

        Not ``stop_held`` per slot: after a restart the slots' keys are gone (they are
        derived from sources and identities nothing persists), so a sweep has to find containers
        by something the name or the labels carry rather than by asking the manager which
        ones it remembers. Without it a query container would outlive the service that
        made it, holding memory with nothing able to name it.
        """


class ExecSpec:
    """Everything a runner needs to run one command: image, mounts, env, argv.

    ``config_dir`` is a staging directory this object owns — the caller must
    :meth:`close` it (or use it as a context manager) so a failed exec does not leak a
    temp tree.
    """

    def __init__(self, *, image: str, command: str, config_dir: str,
                 env: dict, workspace_dir: str = "", workspace_id: str = "",
                 config_name: str = "", log_path: str = "", staging_dir: str = "",
                 image_identity: str = "", aux_spec=None):
        self.image = image
        #: The :class:`~robovast.common.variation.container_runner.ContainerSpec` this
        #: container exists to *be*, when it is a variation's helper image rather than a
        #: campaign's. Set only by :meth:`ExecManager.hold`, and what tells the runner to
        #: create the container from the aux manifest and stage nothing into it: an aux
        #: runner mirrors its own workspace around each command, so there is no ``/config``
        #: tree to put there and no command to run at creation. ``None`` is every other
        #: held container, whose contract is unchanged.
        self.aux_spec = aux_spec
        #: The registry-free name of :attr:`image`, for the caller. The concrete ref is
        #: registry-qualified and must never reach a client — but a caller still needs to
        #: know *which* image its container is, so the two travel together rather than the
        #: wrong one going out.
        self.image_identity = image_identity or image
        self.command = command
        #: Host directory mounted read-only at ``/config`` — already in final layout.
        self.config_dir = config_dir
        self.env = env
        self.workspace_dir = workspace_dir
        self.workspace_id = workspace_id
        self.config_name = config_name
        self.log_path = log_path
        #: The temp tree that owns ``config_dir``; removed by :meth:`close`.
        self._staging_dir = staging_dir or config_dir

    @property
    def runs_scenario(self) -> bool:
        """True when the entrypoint is invoked with no argv, i.e. runs the scenario."""
        return not self.command

    def entrypoint_argv(self) -> list[str]:
        """The argv handed to the container.

        ``entrypoint.sh`` with no arguments *is* "run this config as the campaign
        would"; with arguments it sets the environment up and then ``exec``s them. The
        ``bash -c`` form also matters for output capture: the entrypoint skips its
        stdout redirection precisely when the argv mentions a shell, so a command's
        output reaches the caller instead of a log file inside the container.
        """
        argv = ["/config/entrypoint.sh"]
        if self.command:
            argv += ["bash", "-c", self.command]
        return argv

    def detached_start_script(self) -> str:
        """Shell that starts this spec's scenario in the background and proves it lives.

        On the spec rather than in the runner, so the check against a silent failure — a
        scenario that died on launch while the exec reported success — has one copy.

        Three things it must do:

        - run the entrypoint via ``bash <script>``. The staged file is written 0644, so
          invoking it directly fails on the missing exec bit, and in the detached form that
          failure is invisible because the child dies after the exec already returned 0.
        - ``setsid`` it, so it leaves this exec's session and survives into the next call.
        - **verify it is still alive**, and surface the log tail when it is not. Starting is
          not the same as running, and the difference must not be silent.
        """
        import shlex
        argv = " ".join(shlex.quote(a) for a in ["/bin/bash"] + self.entrypoint_argv())
        log = self.log_path or f"{OUTPUT_DIR}/logs/system.log"
        quoted_log = shlex.quote(log)
        return (
            f"mkdir -p {shlex.quote(os.path.dirname(log))}; "
            f"setsid nohup {argv} >> {quoted_log} 2>&1 & "
            'pid=$!; sleep 1; '
            'if kill -0 "$pid" 2>/dev/null; then echo "$pid"; else '
            f"echo 'the scenario exited immediately; last lines of {log}:' >&2; "
            f"tail -20 {quoted_log} >&2; exit 1; fi")

    def foreground_argv(self) -> list:
        """Argv for a command whose output is the answer — also via ``bash <script>``."""
        return ["/bin/bash"] + self.entrypoint_argv()

    def close(self) -> None:
        """Remove the staging tree. Idempotent.

        Not a context manager on purpose: a held container keeps this mounted as
        ``/config``, so the lifetime belongs to :class:`ContainerExecManager` rather than
        to the call that built the spec — a ``with`` block here would unmount it from
        under a container that is still running.
        """
        if self._staging_dir and os.path.isdir(self._staging_dir):
            shutil.rmtree(self._staging_dir, ignore_errors=True)
        self._staging_dir = ""
        self.config_dir = ""


def validate(request: ExecRequest) -> None:
    """Reject a request that cannot be honoured, before any container starts.

    Every rule here refuses rather than guesses. Resolving an omitted source from the
    held container was specifically avoided: the same fallback elsewhere in this service
    once ran a different ``.vast`` than the caller named.
    """
    # pylint: disable=too-many-branches
    has_workspace = bool(request.workspace_id)
    has_campaign = bool(request.campaign_id)
    has_family = bool(getattr(request, "image_family", ""))
    named = [name for name, given in (("workspace_id", has_workspace),
                                      ("campaign_id", has_campaign),
                                      ("image_family", has_family)) if given]
    if len(named) > 1:
        raise ValueError(f"name one source, not {len(named)}: {', '.join(named)}")
    if not named:
        raise ValueError(
            "no source named: pass workspace_id (+config_path) for a workspace project, "
            "campaign_id to use an existing campaign's _config/ as the project, or "
            "image_family for a question about the image itself. "
            "A source is required on every call, including follow-ups against a held "
            "container")
    if request.config_path and not has_workspace:
        raise ValueError("config_path names a .vast inside a workspace; it needs workspace_id")
    if has_family and request.config_name:
        raise ValueError(
            "image_family names an image, not a project: there is no configuration to stage, "
            "so config_name has nothing to select")
    if has_family and not request.command.strip():
        raise ValueError("image_family runs a command; there is no staged scenario to run instead")
    if not request.command.strip() and not request.config_name:
        raise ValueError(
            "nothing to run: an empty command means 'run the staged config's scenario' "
            "and needs config_name; otherwise pass a command")


def derive_limit(campaign_data: Optional[dict], command: str) -> tuple[int, str]:
    """How long this may run, and which rule decided.

    Reporting the source is what makes a truncation self-explaining: hitting 300 s
    because commands get 300 s and hitting it because the project set no
    ``execution.timeout`` call for different reactions from the caller.
    """
    if command.strip():
        return COMMAND_LIMIT_S, LIMIT_SOURCE_COMMAND
    timeout = ((campaign_data or {}).get("execution") or {}).get("timeout")
    if timeout:
        return int(timeout), LIMIT_SOURCE_CONFIG
    return DEFAULT_SCENARIO_LIMIT_S, LIMIT_SOURCE_DEFAULT


def deadline_for(limit_s: int) -> int:
    """Hard stop for a held container running a workload with *limit_s*.

    Clamping this to a flat 300 s would silently truncate a project that set
    ``timeout: 900`` — ignoring a value the caller did supply.
    """
    return max(IDLE_WAIT_CAP_S, limit_s + DEADLINE_GRACE_S)


def build_env(scenario_vars: dict, execution: dict, *, staged_config: bool) -> dict:
    """The environment the command runs under.

    Reuses the run's own derivation (:func:`~robovast.common.scenario_env`) so the
    diagnostic sees what the scenario sees, and overrides only what must differ for a
    container that produces nothing durable.
    """
    env = dict(scenario_vars)
    env["OUTPUT_DIR"] = OUTPUT_DIR
    env["SCENARIO_OUTPUT_DIR"] = OUTPUT_DIR
    # SCENARIO_PARAMETER_FILE is deliberately left alone: a campaign stages the single
    # config's parameters at ``<config>/_config/scenario.config``, and the assembled
    # mount puts them at ``/config/scenario.config`` — already the entrypoint's default.
    # No *virtual* framebuffer: Xvfb costs seconds we exist to save, and a command that
    # needs one belongs in a campaign.
    env["ENABLE_X11"] = "false"
    if not staged_config:
        # Nothing is staged in the bare-image case, so /config/collect_sysinfo.py does
        # not exist — and under `set -e` the entrypoint would abort on it before ever
        # running the requested command.
        env["COLLECT_SYSINFO"] = "false"
    extra = execution.get("env")
    if isinstance(extra, list):
        for item in extra:
            if isinstance(item, dict):
                env.update({str(k): str(v) for k, v in item.items()})
    pre_command = execution.get("pre_command")
    if pre_command:
        env["PRE_COMMAND"] = str(pre_command)
    params = execution.get("scenario_execution_parameters")
    if params:
        env["SCENARIO_EXECUTION_PARAMETERS"] = str(params)
    return env


def stage(vast_file: str, config_name: str, *,
          cluster: bool, command: str,
          archived: bool = False) -> tuple[ExecSpec, dict, int, str]:
    """Turn a resolved ``.vast`` into a runnable :class:`ExecSpec`.

    A campaign's ``_config/`` is itself a project, so both sources reach this with just
    a path and take one code path from here. Returns the spec, the campaign data (for
    the caller's image resolution), and the derived limit.

    An empty *vast_file* is the image-family source: no project exists, so only the
    entrypoint is staged. It implies an empty *config_name*, which is the same branch a
    bare-image exec of a project already takes.

    The entrypoint is always rendered **for this exec** — never copied from a campaign,
    whose entrypoint carries cluster init and the done-marker hand-off to the pod's
    uploader.
    """
    from robovast.common import load_config
    from robovast.execution.controller import build_campaign_data, filter_configs_by_name

    staging = tempfile.mkdtemp(prefix="robovast_exec_")
    try:
        generated = os.path.join(staging, "generated")
        if not config_name:
            # Bare image: only the entrypoint is needed, so no config tree is expanded.
            # That keeps a "does this import?" check off the variation-plugin path, and
            # avoids failing input checks (a missing .osc) that the question does not
            # depend on.
            # An image-family exec has no project, so there is nothing to read a
            # timeout or an env override out of -- the bare image and its command.
            # *archived* reads a campaign's own ``_config/``, which already ran and cannot
            # be edited. A key the schema no longer declares changed nothing when it ran, so
            # refusing it now makes a finished campaign unreadable rather than catching
            # anything -- the split :func:`validate_config` documents.
            execution = ((load_config(vast_file, upgrade=archived) or {}).get("execution")
                         or {} if vast_file else {})
            campaign_data = {"configs": [], "execution": execution}
            os.makedirs(os.path.join(generated, "_transient"), exist_ok=True)
            with open(os.path.join(generated, "_transient", "entrypoint.sh"),
                      "w", encoding="utf-8") as f:
                f.write(render_entrypoint(cluster=cluster))
            scenario_vars = {}
        else:
            campaign_data = build_campaign_data(vast_file, generated)
            campaign_data["configs"] = filter_configs_by_name(
                campaign_data["configs"], config_name)
            prepare_campaign_configs(generated, campaign_data, cluster=cluster)
            scenario_vars = scenario_env(campaign_data)
        execution = campaign_data.get("execution") or {}
        config_mount = _assemble_config_mount(staging, generated, campaign_data)
        limit_s, limit_source = derive_limit(campaign_data, command)
        env = build_env(scenario_vars, execution, staged_config=bool(config_name))
        spec = ExecSpec(
            image="", command=command, config_dir=config_mount, env=env,
            staging_dir=staging, config_name=config_name,
            log_path=f"{OUTPUT_DIR}/logs/system.log" if not command.strip() else "")
        return spec, campaign_data, limit_s, limit_source
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _assemble_config_mount(staging: str, generated: str, campaign_data: dict) -> str:
    """Lay out one directory that *is* the container's ``/config``.

    A campaign reaches the same state through a dozen individual bind mounts
    (``_transient/entrypoint.sh``, the ``.osc``, each run file, the per-config
    parameter file). Assembling the tree once and mounting it once is the same
    result with one thing to verify instead of twelve, and it keeps the layout in a
    place a test can read.

    The one subtlety is the parameter file: a campaign stages it per config at
    ``<config>/_config/scenario.config``, which is exactly where ``entrypoint.sh``
    looks by default — so a single staged config needs no ``SCENARIO_PARAMETER_FILE``
    override at all.

    **One configuration, or none.** A configuration's own files land at the paths the
    campaign's copies would have occupied, so a second configuration's copies would land on
    the first's and the exec would answer for a cell nobody asked about. The selector is a
    glob and can match several, so this is refused rather than resolved by copy order.

    Raises:
        ValueError: When more than one configuration was selected.
    """
    mount = os.path.join(staging, "config")
    os.makedirs(mount, exist_ok=True)
    transient = os.path.join(generated, "_transient")
    for name in ("entrypoint.sh", "collect_sysinfo.py", "monitor_resources.py",
                 MCAP_STORAGE_CONFIG):
        src = os.path.join(transient, name)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(mount, name))
    shared = os.path.join(generated, "_config")
    if os.path.isdir(shared):
        # The scenario, plus run_files (``files/*.py`` and friends) at the same relative
        # paths the .osc refers to them by. The project's own .vast is copied along with
        # them, harmlessly — a campaign mounts it too.
        for entry in os.listdir(shared):
            src = os.path.join(shared, entry)
            dst = os.path.join(mount, entry)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
    configs = campaign_data.get("configs") or []
    if len(configs) > 1:
        raise ValueError(
            "one container's /config is one configuration's: "
            f"{len(configs)} were selected ({', '.join(c.get('name', '') for c in configs)}). "
            "Name a single configuration.")
    for config in configs:
        per_config = os.path.join(generated, config.get("name", ""), "_config")
        if os.path.isdir(per_config):
            shutil.copytree(per_config, mount, dirs_exist_ok=True)
    return mount


def vast_in_dir(project_dir: str, config_path: str = "") -> str:
    """The ``.vast`` inside *project_dir*, refusing ambiguity rather than picking one.

    For the campaign source, whose project dir is a campaign's ``_config/``. The
    workspace source does not come through here — the transport's own workspace
    resolution already answers this, and duplicating it would be a second place for the
    multi-``.vast`` rule to drift.
    """
    if not os.path.isdir(project_dir):
        raise ValueError(f"no project directory at {project_dir}")
    if config_path:
        candidate = os.path.join(project_dir, config_path)
        if not os.path.isfile(candidate):
            raise ValueError(f"no such .vast in the project: {config_path}")
        return candidate
    found = sorted(f for f in os.listdir(project_dir) if f.endswith(".vast"))
    if not found:
        raise ValueError(f"no .vast file in {project_dir}")
    if len(found) > 1:
        raise ValueError(
            "the project holds several .vast files, so config_path must name one: "
            + ", ".join(found))
    return os.path.join(project_dir, found[0])


class ContainerExecManager:
    """Owns each slot's container lifetime; delegates container work to an :class:`ExecRunner`.

    Three kinds of slot, with deliberately different lifetimes:

    * user slots — one per source (:func:`user_slot`), holding whatever its caller started
      or wrote. Short windows (:data:`IDLE_REAP_S`, :data:`IDLE_WAIT_CAP_S`), because
      holding somebody's state for a long time is a liability.
    * one-shot slots — a fresh one per one-shot call, gone when the call returns, so a
      one-shot never stops a container somebody holds. User and one-shot slots together are
      bounded by :func:`user_pool_max`, and a call beyond it is refused.
    * query slots — a bounded pool (:data:`QUERY_POOL_MAX`), keyed by the identity tuple a
      user slot compares, for the read-only introspection commands. They hold nothing but a
      warm image, so reaping one costs only latency, the pool is LRU-evicted and the windows
      are far longer (:data:`QUERY_IDLE_REAP_S`, :data:`QUERY_IDLE_WAIT_CAP_S`).

    Threading: one lock guards the whole slot map. The reaper runs on its own thread and
    takes the same lock, so a reap cannot race a call that is about to reuse a container.
    A user slot also has a lock of its own, held while a call claims and starts its
    container, so two calls for one slot neither start it twice nor count it wrongly.
    """

    def __init__(self, runner: ExecRunner, *, poll_s: float = 5.0):
        self._runner = runner
        self._poll_s = poll_s
        self._lock = threading.RLock()
        #: slot -> record. Insertion order is the LRU order for query eviction, kept by
        #: re-inserting a record on every touch.
        self._held: dict[str, dict] = {}
        #: The cap on user and one-shot slots together, read once so a bad value fails the
        #: first exec rather than a later one.
        self._user_pool_max = user_pool_max()
        #: User and one-shot slots counted against :attr:`_user_pool_max` before their
        #: container is recorded in :attr:`_held`: a one-shot's for as long as it runs, a
        #: user slot's while its container starts.
        self._starting: set[str] = set()
        #: slot -> [lock, number of calls holding or waiting on it], for user slots while
        #: a call claims and starts their container (:meth:`_slot_guard`).
        self._slot_locks: dict[str, list] = {}
        self._reaper: Optional[threading.Thread] = None
        self._stop_reaper = threading.Event()

    # -- state reported to callers ---------------------------------------

    def state(self, slot: str) -> Optional[ExecContainerState]:
        """*slot*'s container as a caller sees it, or ``None`` when nothing is held."""
        with self._lock:
            held = self._held.get(slot)
            if not held:
                return None
            running = self._workload_running_locked(slot)
            idle_in = None
            if not running and not held["holders"]:
                idle_in = max(0, int(held["idle_deadline"] - time.monotonic()))
            return ExecContainerState(
                kept=True, reused=held["reused"], image=held["image"],
                config=held["config"], idle_expires_in_s=idle_in,
                deadline_in_s=max(0, int(held["deadline"] - time.monotonic())))

    def states(self) -> dict:
        """Every held container, by slot — what the service's exec occupancy actually is.

        ``get_resource_usage`` reports this so a caller that finds the cluster full can
        attribute the shortfall.
        """
        with self._lock:
            slots = list(self._held)
        found = {}
        for slot in slots:
            state = self.state(slot)
            if state is not None:
                found[slot] = state
        return found

    # -- the two operations ----------------------------------------------

    def run(self, spec: ExecSpec, limit_s: int, *, keep_alive: bool,
            identity: tuple, slot: str = "", query: bool = False,
            fresh: bool = False) -> tuple[int, str, str, bool]:
        """Run *spec*, holding the container afterwards in *slot* when asked.

        Takes ownership of *spec*'s staging directory: a held container bind-mounts it
        as ``/config``, so it must outlive the call that created it and be removed when
        the container is — not when the call returns.

        *slot* is the caller's user slot (:func:`user_slot`), required unless *query*.
        Without *keep_alive* the command runs in a container of its own and *slot* is not
        touched: a one-shot is a clean container whatever is held.

        *query* routes the call to the query pool instead: the command is a read-only
        introspection of the image, it is always held (a one-shot would throw away the
        only thing worth keeping), and it never touches a user slot.

        *fresh* stops this call joining a container that is already held, so one is
        created and the image is fetched under the cluster's pull policy. It is deliberately
        not part of *identity*: the caller is replacing what that identity addresses, not
        addressing something else, so the next ordinary call reuses what this one made.

        Raises:
            ExecContainersFull: When the call would start a container beyond
                :func:`user_pool_max`.
        """
        if query:
            if slot:
                raise ValueError("a query runs in the query pool, not in a user slot")
            slot = query_slot(identity)
            if fresh:
                self.stop(slot)
            self._evict_query_over_cap(keep=slot)
            reused = self._ensure_held(spec, limit_s, identity, slot)
            with self._lock:
                if slot in self._held:
                    self._held[slot]["reused"] = reused
            result = self._runner.exec_in_held(spec, limit_s, detach=False, slot=slot)
            self._touch(slot)
            return result

        if not is_user_slot(slot):
            raise ValueError(f"not a user slot: {slot!r}")

        if not keep_alive:
            once = _slot_key(SLOT_ONCE_PREFIX, (uuid.uuid4().hex,))
            try:
                self._claim(once)
                try:
                    return self._runner.run_once(spec, limit_s, once)
                finally:
                    with self._lock:
                        self._starting.discard(once)
            finally:
                spec.close()

        # Claim, start and release under the slot's own lock: a second call for the slot
        # waits for the first's container and joins it, rather than starting it again or
        # releasing the first's claim while it still starts. The claim is taken whether or
        # not the slot is held, since the reaper may drop it before it is reused.
        with self._slot_guard(slot):
            if fresh:
                self.stop(slot)
            try:
                self._claim(slot)
            except BaseException:
                spec.close()
                raise
            try:
                reused = self._ensure_held(spec, limit_s, identity, slot)
            finally:
                with self._lock:
                    self._starting.discard(slot)
            with self._lock:
                if slot in self._held:
                    self._held[slot]["reused"] = reused
        # A scenario is detached so this call can return and the next one inspect it;
        # a command runs in the foreground and its output is the answer.
        result = self._runner.exec_in_held(spec, limit_s, detach=spec.runs_scenario,
                                         slot=slot)
        self._touch(slot)
        return result

    @contextlib.contextmanager
    def _slot_guard(self, slot: str):
        """Hold *slot*'s own lock; the lock is dropped once no call waits on it."""
        with self._lock:
            entry = self._slot_locks.setdefault(slot, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._lock:
                entry[1] -= 1
                if not entry[1]:
                    del self._slot_locks[slot]

    def _claim(self, slot: str) -> None:
        """Count *slot* against the cap on callers' containers, or refuse it."""
        with self._lock:
            taken = {s for s in self._held if is_user_slot(s)} | self._starting
            taken.discard(slot)
            if len(taken) >= self._user_pool_max:
                raise ExecContainersFull(
                    f"the service already runs {len(taken)} exec containers for its callers, "
                    f"its limit; a held one is reaped once it has been idle for "
                    f"{IDLE_REAP_S} s",
                    next_step="stop a container you hold with stop_container, or retry "
                              "once one has been reaped")
            self._starting.add(slot)

    def hold(self, spec: ExecSpec, identity: tuple, limit_s: int) -> str:
        """Hold a container for *identity* and return its slot, running nothing in it.

        :meth:`run` always execs a command; a variation's auxiliary container is the other
        shape — the caller wants the *container*, and the commands arrive later and
        repeatedly, from the plugin composing against it. So this starts or reuses the slot
        and stops there.

        Deliberately a **query** slot, not a family of its own: the query policy is already
        this one written down — "they hold nothing but a warm image, so reaping one costs
        only latency and the windows are far longer" — because an aux runner mirrors its
        workspace around each command and leaves nothing in the container between them. It
        shares :data:`QUERY_POOL_MAX` with the introspection containers for the same
        reason: they are the same kind of thing competing for one cluster.
        """
        slot = query_slot(identity)
        self._evict_query_over_cap(keep=slot)
        reused = self._ensure_held(spec, limit_s, identity, slot)
        with self._lock:
            if slot in self._held:
                self._held[slot]["reused"] = reused
                self._held[slot]["holders"] += 1
        self._touch(slot)
        return slot

    def release_hold(self, slot: str) -> None:
        """Done using *slot* — start its idle window. It is **not** stopped.

        The whole point of holding it: the next caller with the same identity reuses a warm
        container, and the reaper owns its death. Stopping here would also make two
        concurrent holders of one slot destroy each other's container, which is exactly the
        failure a per-call session had.

        The idle window starts here: a held container is in use for as long as anything
        holds it, whether or not a command is running in it at the moment the reaper looks.
        Its commands do not pass through this manager -- the runner execs into the container
        directly -- so between two of them nothing here can tell it from an idle one. The hard
        deadline still bounds a holder that never lets go.
        """
        with self._lock:
            held = self._held.get(slot)
            if held is not None:
                held["holders"] = max(0, held["holders"] - 1)
        self._touch(slot)

    def stop(self, slot: str) -> ExecStopResult:
        """Stop *slot*'s container. Nothing held is an empty result, not a failure.

        The runner's answer counts even when this manager has no record: a container can
        outlive the record (a service restart), and reaping that stray is the point of
        giving it a fixed name.
        """
        with self._lock:
            had_record = slot in self._held
        # Container first, then its /config: unmounting by removing the host directory
        # under a live container would be the wrong order.
        stopped = bool(self._runner.stop_held(slot)) or had_record
        self._release_held_spec(slot)
        with self._lock:
            self._held.pop(slot, None)
            if not self._held:
                self._stop_reaper.set()
        return ExecStopResult(stopped=stopped,
                              target=container_name(slot) if stopped else None)

    def stop_all(self) -> ExecStopResult:
        """Stop every slot — service shutdown, and the stray sweep at startup.

        Separate from :meth:`stop` because ``stop_container`` means *the caller's*
        container: reaping other callers' and the query pool alongside it would take
        what nobody asked to have taken.
        """
        with self._lock:
            slots = list(self._held)
        stopped = False
        for slot in slots:
            stopped = bool(self.stop(slot).stopped) or stopped
        return ExecStopResult(stopped=stopped,
                              target=CONTAINER_NAME if stopped else None)

    def _release_held_spec(self, slot: str) -> None:
        """Drop the staging tree *slot*'s container had mounted."""
        with self._lock:
            spec = (self._held.get(slot) or {}).get("spec")
        if spec is not None:
            spec.close()

    def _evict_query_over_cap(self, *, keep: str) -> None:
        """Make room for one more query container, LRU first.

        Bounded because the introspection tools span several images inside one campaign
        and an agent may walk several workspaces: without a cap this map grows a container
        per project and the reaper only ever trails it.
        """
        while True:
            with self._lock:
                queries = [s for s in self._held
                           if s.startswith(SLOT_QUERY_PREFIX) and s != keep]
                if len(queries) + (0 if keep in self._held else 1) <= QUERY_POOL_MAX:
                    return
                victim = queries[0]  # insertion order == least recently touched
            logger.info("evicting query container %s (pool cap %d)",
                        container_name(victim), QUERY_POOL_MAX)
            self.stop(victim)

    # -- internals -------------------------------------------------------

    def _ensure_held(self, spec: ExecSpec, limit_s: int, identity: tuple,
                     slot: str) -> bool:
        """Start, reuse, or replace *slot*'s container. True if reused."""
        with self._lock:
            held = self._held.get(slot)
            matches = bool(held and held["identity"] == identity)
        # Probed outside the lock, and probed at all because the record is not the
        # container: a held one reaches its own deadline and dies, leaving a record that
        # still says it is there. Reusing that sends the next command into a corpse, which
        # fails as though nothing on this deployment could exec.
        if matches and self._still_up(slot):
            # The live container already has the right /config mounted; this call's
            # freshly staged copy is redundant.
            spec.close()
            return True
        with self._lock:
            held = self._held.get(slot)
            if held and not matches:
                # Replacing would silently kill whatever is running in there — a
                # destructive act inferred from a changed argument rather than asked
                # for. Refuse and name the way through. Unreachable for a query slot,
                # whose key IS the identity, and deliberately kept for a user's.
                if self._workload_running_locked(slot):
                    raise ValueError(
                        "the container held for this source runs a different "
                        "configuration or image and something is still running in it; "
                        "call stop_container first if you mean to discard it")
        # Replace an idle container: nothing to lose.
        self._release_held_spec(slot)
        self._runner.stop_held(slot)
        deadline = deadline_for(limit_s)
        self._runner.start_held(spec, deadline, slot)
        with self._lock:
            now = time.monotonic()
            self._held.pop(slot, None)      # re-insert, so order stays LRU
            self._held[slot] = {
                "identity": identity, "image": spec.image_identity,
                "config": spec.config_name, "slot": slot,
                "reused": False, "started": now, "holders": 0,
                "idle_deadline": now + self._idle_reap_s(slot),
                "deadline": now + deadline,
                # Kept so the mounted /config outlives this call and is removed with
                # the container.
                "spec": spec,
            }
        self._start_reaper()
        return False

    @staticmethod
    def _idle_reap_s(slot: str) -> int:
        return IDLE_REAP_S if is_user_slot(slot) else QUERY_IDLE_REAP_S

    @staticmethod
    def _idle_cap_s(slot: str) -> int:
        return IDLE_WAIT_CAP_S if is_user_slot(slot) else QUERY_IDLE_WAIT_CAP_S

    def _touch(self, slot: str) -> None:
        with self._lock:
            held = self._held.pop(slot, None)
            if held is None:
                return
            held["idle_deadline"] = min(
                time.monotonic() + self._idle_reap_s(slot),
                held["started"] + self._idle_cap_s(slot))
            self._held[slot] = held     # back to the most-recently-used end

    def _workload_running_locked(self, slot: str) -> bool:
        try:
            return self._runner.held_workload_running(slot)
        except Exception as exc:            # a probe failure must not reap a live run
            logger.debug("could not probe %s workload: %s", container_name(slot), exc)
            return True

    def _still_up(self, slot: str) -> bool:
        """Whether *slot*'s container can be reused; ``False`` when the probe cannot say.

        The opposite default to :meth:`_container_alive_locked`, for the opposite decision.
        Replacing a container is safe -- ``start_held`` stops whatever is there and creates
        it again -- while reusing one that has died sends the next command into a corpse.
        So ignorance replaces here and spares there, and neither case propagates a probe
        failure to a caller who asked only for a container to run in.
        """
        try:
            return self._runner.held_container_alive(slot)
        except Exception as exc:  # noqa: BLE001 - unanswerable means replace, never reuse
            logger.debug("could not confirm %s is still up; replacing it: %s",
                         container_name(slot), exc)
            return False

    def _container_alive_locked(self, slot: str) -> bool:
        """Whether *slot*'s container is still up; ``True`` when the probe cannot say.

        Unanswerable reads as alive for the same reason an unanswerable busyness probe
        reads as busy: this decides whether to tear a container down, and a runner that
        cannot answer is not evidence that there is nothing there.
        """
        try:
            return self._runner.held_container_alive(slot)
        except Exception as exc:  # noqa: BLE001 - a probe failure must not reap a live one
            logger.debug("could not probe whether %s is still up: %s",
                         container_name(slot), exc)
            return True

    def _start_reaper(self) -> None:
        if self._reaper and self._reaper.is_alive():
            return
        self._stop_reaper.clear()
        self._reaper = threading.Thread(target=self._reap_loop, name="exec-reaper",
                                        daemon=True)
        self._reaper.start()

    def _reap_loop(self) -> None:
        while not self._stop_reaper.wait(self._poll_s):
            with self._lock:
                if not self._held:
                    return
                now = time.monotonic()
                due = []
                for slot, held in self._held.items():
                    if not self._container_alive_locked(slot):
                        # Its own deadline killed it, or something else did. The record and
                        # the stopped container both outlive it until someone says so.
                        due.append((slot, "its container is gone"))
                    elif now >= held["deadline"]:
                        due.append((slot, "hard deadline reached"))
                    elif (not held["holders"]
                            and not self._workload_running_locked(slot)
                            and now >= held["idle_deadline"]):
                        due.append((slot, "idle"))
            # Outside the lock: stop() takes it, and a pod teardown is slow enough that
            # holding it across one would stall every call for the duration.
            for slot, reason in due:
                logger.info("reaping exec container %s (%s)",
                            container_name(slot), reason)
                self.stop(slot)
            with self._lock:
                if not self._held:
                    return


def result_from(exec_out: tuple[int, str, str, bool], *, spec: ExecSpec,
                limit_s: int, limit_source: str, duration_s: float,
                container: Optional[ExecContainerState]) -> ExecResult:
    """Assemble the response, including where a scenario's output actually went."""
    exit_code, stdout, stderr, timed_out = exec_out
    return ExecResult(
        exit_code=exit_code, stdout=stdout, stderr=stderr, timed_out=timed_out,
        duration_s=round(duration_s, 3), limit_s=limit_s, limit_source=limit_source,
        log_path=spec.log_path,
        # A one-shot holds nothing, but it still ran an image, and "which one?" is the
        # question a check of the image is asking. Reporting it only for a held container
        # would answer it in the one case the caller did not need it.
        container=container or ExecContainerState(image=spec.image_identity))


__all__ = [
    "CONTAINER_NAME", "POD_LABEL", "OUTPUT_DIR", "COMMAND_LIMIT_S",
    "DEFAULT_SCENARIO_LIMIT_S", "IDLE_REAP_S", "IDLE_WAIT_CAP_S",
    "SLOT_USER_PREFIX", "SLOT_ONCE_PREFIX", "SLOT_QUERY_PREFIX", "QUERY_IDLE_REAP_S",
    "QUERY_IDLE_WAIT_CAP_S", "QUERY_POOL_MAX", "USER_POOL_MAX", "USER_POOL_MAX_ENV",
    "user_pool_max", "container_name", "query_slot", "user_slot", "is_user_slot",
    "LIMIT_SOURCE_COMMAND", "LIMIT_SOURCE_CONFIG", "LIMIT_SOURCE_DEFAULT",
    "ExecRunner", "ExecSpec", "ContainerExecManager",
    "validate", "derive_limit", "deadline_for", "build_env", "stage", "result_from",
    "vast_in_dir",
]
