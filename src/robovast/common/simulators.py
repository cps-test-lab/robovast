# Copyright (C) 2026 Frederik Pasch
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions
# and limitations under the License.
#
# SPDX-License-Identifier: Apache-2.0

"""Simulator backends: what RoboVAST knows about a simulator, which is a *shape*.

A campaign names a backend in its ``simulation`` container and the backend fills in what
would otherwise be restated by hand in every ``.vast`` -- the image, the packages it
needs, the environment it reads, how it is started. RoboVAST never names a simulator:
backends are resolved from the ``robovast.simulators`` entry-point group, exactly as
variation types and panel types are.

**Two shapes**, and a backend declares which it serves:

``stepped``
    scenario-execution owns the loop and calls ``step()`` -- so the simulator runs
    *in the scenario's process*, and the two roles resolve to one container. Exactly
    reproducible, because time advances only when the behaviour tree ticks.

``ros``
    the simulator runs on its own, publishes ``/clock``, and the scenario observes it
    over ROS -- so it gets its own container. No ``SimulationInterface`` is involved,
    which is why a simulator that has none (Gazebo, Isaac) fits here unchanged.

**A backend must import without its simulator installed.** It is imported in the
long-lived service process, which has no reason to carry a MuJoCo or an Isaac runtime;
it declares strings and container specs, and anything needing the simulator itself runs
*in the simulator's image* (see :meth:`SimulatorBackend.input_files`).
"""

from __future__ import annotations

import re
import shlex
from typing import NamedTuple, Optional

from robovast.common.config import (ALWAYS_ON_PANELS, SCENARIO_CONTAINER, SIMULATION_CONTAINER,
                                    RecordingConfig, recording_config,
                                    SUT_CONTAINER, flatten_panel_shorthand)

#: Entry-point group backends register in.
SIMULATOR_GROUP = "robovast.simulators"

#: The simulator is stepped in-process by scenario-execution (``mode: base``).
SHAPE_STEPPED = "stepped"
#: The simulator runs on its own and publishes ``/clock`` (``mode: ros2``).
SHAPE_ROS = "ros"

#: Where RoboVAST mounts a campaign's ``run_files``, in every container of the job. Named
#: here rather than in each backend because it is RoboVAST's layout, not a simulator's --
#: and a backend that guessed it wrong would fail after the image pull and the pod
#: schedule, i.e. at the cost of a whole cell.
CONFIG_MOUNT = "/config"

#: The file :meth:`SimulatorBackend.scene_export` writes into its output directory: the scene as
#: one binary glTF file, to the contract of ``docs/simulators.rst`` ("The scene").
SCENE_FILE = "scene.glb"

#: Where RoboVAST mounts the job's resolved simulator overrides, in every container of the
#: job. A constant rather than a per-backend choice for the same reason ``/ipc`` is one: a
#: backend building a command has to name it, and the code writing the file has to agree.
SIM_OVERRIDES_MOUNT = f"{CONFIG_MOUNT}/sim.overrides.yaml"

#: Where a *query's* overrides document is mounted -- a describe question, not a run. Outside
#: ``CONFIG_MOUNT`` because the campaign tree mounts there and an input nested inside another
#: input's mount has to be copied rather than bound; ``/aux`` because on the cluster a fixed
#: mount is an emptyDir the aux Pod declares, and only ``AUX_MOUNTABLE_PATHS`` are declared. A
#: constant for the same reason :data:`SIM_OVERRIDES_MOUNT` is one: the backend names it on argv
#: and the caller mounts the file there.
SIM_QUERY_OVERRIDES_MOUNT = "/aux/sim.overrides.yaml"

#: Name of the per-configuration record of what the simulator was given, written beside
#: ``scenario.config`` in ``<campaign>/<config>/_config/``. A record, not an input: what
#: the run reads is :data:`SIM_OVERRIDES_MOUNT` plus the world on argv.
SIM_CONFIG_FILE = "sim.config"


def shape_for(mode: str) -> str:
    """Which shape a campaign's ``execution.mode`` implies.

    ``mode`` already answers "does the trial speak ROS?", and that is the same question
    as "can the simulator run in its own container?" -- so the shape is derived rather
    than being a second key an author has to keep consistent with the first.
    """
    return SHAPE_ROS if mode == "ros2" else SHAPE_STEPPED


class RunReset(NamedTuple):
    """What a run's parameter document tells the simulator at ``reset()``, in the stepped shape.

    ``arguments`` is the document's ``_reset`` mapping -- the names scenario-execution passes to
    the simulation's ``reset()`` for each one it declares; ``supersedes`` names the environment
    variables of :meth:`SimulatorBackend.env` that carry the same facts for the process as a
    whole, and which therefore no longer tell two configurations' pods apart.
    """
    arguments: dict
    supersedes: tuple


class SimulatorBackend:
    """What a simulator tells RoboVAST about itself.

    Every hook receives the validated ``simulation`` container block (``cfg``, its own
    :attr:`CONFIG_CLASS` instance) and the resolved ``execution`` mapping, so a backend
    can key on ``mode`` -- which is the only thing that differs between the two shapes
    for most simulators.

    Defaults are the "nothing to add" answers, so a backend implements only what it
    actually has to say.
    """

    #: A pydantic model for this backend's own keys. RoboVAST validates ``backend`` and
    #: hands the rest here, so adding a key to a simulator is not a RoboVAST change.
    CONFIG_CLASS = None

    #: Which of :data:`SHAPE_STEPPED` / :data:`SHAPE_ROS` this backend serves. A request
    #: for another is refused at validation time, naming what is supported -- the
    #: "capability is declared by the plugin, never listed in core" rule.
    SUPPORTED_SHAPES: tuple = (SHAPE_STEPPED, SHAPE_ROS)

    #: Which of this backend's keys a bare dotted ``sim:`` path lands under, or ``None``.
    #:
    #: A campaign varying a simulator almost always varies something *inside* the world
    #: rather than swapping the world itself, so ``sim: components.floorplan.size`` should not
    #: have to carry a fixed ``overrides.`` prefix that says nothing. A backend names the
    #: key that prefix would have been. A **bare backend key always wins** -- ``sim: config``
    #: is the world, and a world key that happens to share a backend key's name is reached
    #: by spelling the root out (``overrides.config``), so there is no ambiguity to resolve
    #: and no precedence to remember. With ``None`` there is no short form at all and every
    #: ``sim:`` value must name one of this backend's keys.
    DOTTED_ROOT: Optional[str] = None

    #: Entry-point groups whose *providers* supplied this campaign's assets, as strings.
    #:
    #: A simulator's worlds and models often come from separate distributions resolved by
    #: entry point -- some of them private. A campaign that used them is only reproducible by
    #: someone who can obtain that code, so its results have to record which distribution and
    #: at which commit; without it a published dataset silently depends on something nobody
    #: can name. RoboVAST enumerates whatever a backend lists here and reads each provider's
    #: version and (for a VCS install) its resolved commit, so **core still names no
    #: simulator and no asset repository** -- the backend names its own groups, exactly as it
    #: already declares images and environment strings. Empty means "nothing beyond this
    #: distribution itself", which is the honest answer for a simulator with no asset plugins.
    ASSET_ENTRY_POINT_GROUPS: tuple = ()

    def sim_document(self, cfg, execution: dict) -> Optional[dict]:
        """The part of *cfg* that travels as a file rather than on the command line.

        Written per job to :data:`SIM_OVERRIDES_MOUNT` and read by whatever
        :meth:`containers` puts in argv. It exists because the values a campaign varies are
        structured -- a nested override tree, not a scalar -- and serialising that onto a
        command line loses it to quoting, hides it from the results, and gives a human no
        way to replay the cell.

        ``None`` -- the default -- means this backend has no file form and everything it
        needs is already on argv; no file is written and nothing is mounted.
        """
        return None

    def run_reset(self, cfg, execution: dict) -> Optional[RunReset]:
        """What *cfg* tells the simulation per run through its document's ``_reset`` mapping.

        In the stepped shape one scenario-execution process may run the runs of several
        configurations one after another, and a configuration's world is then not the
        process's but the run's: it travels in the run's parameter document and reaches the
        simulation's ``reset()``, which rebuilds at a change. A backend that can be told its
        world that way answers with the arguments and the environment names they supersede;
        ``None`` -- the default, and the only answer in the ROS shape -- means the world is the
        process's, so a job holds one.
        """
        return None

    def containers(self, cfg, execution: dict) -> dict:
        """Container blocks this backend contributes, keyed by container name.

        Merged *underneath* what the campaign declared, so an author always wins. This
        is where a backend supplies its default image, and -- in the ``ros`` shape --
        the command that starts the simulator in its own container.
        """
        return {}

    def simulation_ref(self, cfg, execution: dict) -> Optional[str]:
        """``module:Class`` of the ``SimulationInterface``, for the stepped shape.

        ``None`` in the ``ros`` shape, and for any simulator that has no such interface
        at all -- the hook is simply not called there.
        """
        return None

    def env(self, cfg, execution: dict, recording: Optional[RecordingConfig]) -> dict:
        """Environment the simulator reads, merged into every container.

        A campaign's own ``execution.env`` wins over this: these are defaults a backend
        knows, not decisions it takes away.

        *recording* is the campaign's ``execution.recording`` block, or ``None`` when it has
        none -- which means "record everything", not "record nothing". A backend that records
        reads its own section of it here (roqsim reads ``execution.recording.roqsim``) and asks the
        simulator for exactly that, so the knobs a campaign sets reach the process that
        honours them by the same route as every other variable the backend contributes.
        """
        return {}

    def describe_query(self, cfg, execution: dict, *, entities: bool = False,
                       targets: str = "") -> Optional["ContainerQuery"]:
        """A query describing what this world *provides*, or ``None``.

        The counterpart to :meth:`input_files`, which describes what it needs. RoboVAST uses
        it to check a campaign's overrides before any compute is spent, so the reply shape is
        RoboVAST's contract::

            {"plugins": [{"address": "robot.lidar", "paths": ["components.robot.lidar.rays"]}],
             "addresses": ["robot", "robot.lidar"]}

        Only ``addresses`` is checked, and it is the set that simulator's own resolution accepts.
        A *path* a world leaves at its default is legitimately absent from ``paths``, so an
        unlisted one is unverifiable rather than wrong -- but an address matching nothing is
        refused at load time, which is the error worth catching before an image pull.

        An address is itself a path (``robot.lidar``), not a single name: a component may live
        inside another, and a sensor a model's manifest supplies -- the thing a campaign most often
        wants to sweep -- is only reachable that way.

        *entities* asks for ``{"entities": [...]}`` as well -- the names the world compiles.
        It is separate because answering it means building the model, which a caller only
        checking override targets should not pay for.

        *targets* asks the simulator to also report, for the objects whose names match that
        glob, which of its parameters a run may **override** and what they are now -- the
        question a caller *holding* an override has to answer before it can write one. Like
        *entities* it costs a model build, and like *entities* the vocabulary is the
        simulator's: RoboVAST only requires the shape ``{"overridable": {"fields": [...],
        "targets": {...}}}``, where a field row says what it does and how it can silently do
        nothing. A backend with no such notion reports nothing there.

        **Run it in the image the campaign runs**, not in a default one. Which world a ref
        resolves to is a property of what is *installed*, so an experiment shipping its own
        world package (``python_packages``) has worlds that exist in its built image and
        nowhere else -- described against a base image, that ref simply does not resolve, and
        the check silently passes for exactly the campaigns most in need of it.

        ``None`` -- the default -- means this backend cannot describe a world, and its
        campaigns are simply not pre-checked.
        """
        return None

    def input_files(self, cfg, execution: dict, vast_dir: str) -> list:
        """Files the simulator needs that the campaign owns, relative to the ``.vast``.

        *vast_dir* is the directory the ``.vast`` lives in, and it is required because the
        paths in *cfg* are relative to it and to nothing else. A backend that resolves one --
        to name a file for staging, or to spell it for the container -- must resolve it
        against this, never against the process's working directory: composition runs from
        the CLI's cwd, from a service worker, and from an isolated subprocess, and a backend
        that guessed made the same campaign answer differently in each.

        Typically a world declared as a path rather than a package ref. A packaged world
        travels inside the image and needs nothing here, which is the default.

        RoboVAST adds these to the campaign's ``run_files``, so each is mounted at
        ``/config/<path>`` where the simulator opens it, archived into
        ``<campaign>/_config/`` where the run view rebuilds geometry from it, and hashed
        into the configuration identity -- a changed world is a changed experiment.

        Declared here rather than written by the campaign because a ``.vast`` naming its
        world under ``config:`` and again under ``run_files:`` states one fact twice, and
        forgetting the second fails far from the cause: the simulator cannot open a path
        that was never mounted.

        Only the files the campaign itself owns. A world that ``extends`` another
        *campaign* file cannot be followed here -- enumerating that needs the simulator,
        which must not be imported in this process -- so a backend that can state the
        question returns a :class:`ContainerQuery` for it instead.
        """
        return []

    def records_scene_state(self, cfg, execution: dict) -> bool:
        """Whether runs record the simulator state a ``scene3d`` panel replays.

        The panel replays a run from the tables its recording decodes to (``sim_poses``,
        ``joint_states``, ``sim_recording``, ``sim_entities``), so this is a capability
        question the simulator can answer, asked of whichever simulator is actually
        configured rather than sniffed from a campaign's wheel names.
        """
        return False

    def publishes_clock(self, cfg, execution: dict) -> Optional[bool]:
        """Whether the simulator publishes ``/clock`` in the ROS shape.

        It decides the scenario's clock: ``True`` starts scenario-execution with
        ``use_sim_time``, so a scenario's durations run on the simulator's timeline rather
        than on wall time. Asked in the ROS shape only.

        ``None`` -- the default -- means the backend cannot say, and a campaign using it
        must state ``execution.use_sim_time`` itself: the wrong guess either measures a
        scenario against wall time while the simulator runs at another rate, or waits for
        a ``/clock`` that never comes.
        """
        return None

    def ground_truth(self, cfg, execution: dict) -> Optional[dict]:
        """Where a run's ``ground_truth_poses`` come from, or ``None`` for the ROS convention.

        A simulator that records its own state names the table and the selector its truth is
        read with, in the decoder's vocabulary (:func:`robovast_decode.ground_truth.source_of`)
        -- roqsim answers ``{"table": "sim_poses", "entity_kind": "robot"}``. ``None``, the
        default, is a simulator that records nothing of its own: its ground truth is the
        ``*_gt`` frame its world publishes on ``/tf``, read from ``poses``.
        """
        return None

    def on_demand_streams(self, cfg, execution: dict):
        """The ROS topics a run's bag leaves out, because the simulator gives them otherwise.

        Two kinds, each row saying which (``given_as``, :data:`GIVEN_AS`). A simulator that
        records what it published keeps those topics in its own recording, as published
        (``stored``) or drawn again from the recorded state (``rebuilt``), so the bag need not
        hold them: their tables are read from the recording, and a whole bag is written from
        it when one is asked for. And a rendered camera image, a depth image, their compressed
        forms that a simulator renders lazily spends nothing on until a subscriber appears --
        and a recorder of every topic is such a subscriber (``on_demand``). The run's ROS bag
        leaves all of them out, and a rendered one the campaign names stays in.

        ``[{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"}, ...]``,
        each topic fully qualified. Which streams those are is a property of the world and of
        this configuration's overrides, so a backend that has to load the world to know returns
        a :class:`ContainerQuery` instead: answered once per distinct ``sim`` block at
        composition, in the campaign's own image, its JSON reply read by
        :meth:`on_demand_from_reply`, and the result frozen into the configuration.

        ``None`` -- the default -- means the backend cannot say, and nothing is left out.
        """
        return None

    def on_demand_from_reply(self, cfg, execution: dict, reply: dict) -> list:
        """The list :meth:`on_demand_streams` describes, read from its query's JSON *reply*.

        The default reads RoboVAST's shape, ``{"on_demand": [...]}``; a backend whose
        simulator answers in its own vocabulary translates it here. Raise when the reply cannot
        say: a stream that cannot be named is one the run would record after all.
        """
        del cfg, execution
        rows = reply.get("on_demand") if isinstance(reply, dict) else None
        if not isinstance(rows, list):
            raise ValueError("the reply does not list the on-demand streams: expected "
                             f"{{\"on_demand\": [...]}}, got {str(reply)[:200]}")
        return rows

    def rebuild_bag(self, cfg, execution: dict, *, state: str, out: str, topics: list,
                    start: Optional[float] = None, stop: Optional[float] = None):
        """The command that writes, from a run's own recording, a ROS 2 bag of *topics*.

        A simulator that records everything it published lets a run's bag leave those topics
        out; when a whole bag is asked for, this writes them back: a rosbag2 directory at *out*
        (new), of the messages the run published on *topics* between *start* and *stop* (sim
        seconds), from the recording at *state*. Both paths are as the container sees them.

        A :class:`ContainerQuery`: the command and the image it runs in, which is the run's
        simulator image, since the recording is that simulator's. Its stdout is one line of
        JSON, the simulator's record of what it wrote; an exit status other than 0 with that
        record means some topics were refused, which the record names.

        ``None`` -- the default -- is a simulator that cannot.
        """
        del cfg, execution, state, out, topics, start, stop

    def default_panels(self, cfg, execution: dict) -> list:
        """Run-view panels this backend contributes, as ``{<type>: <props>}`` entries.

        The same reasoning as :meth:`env`: a campaign whose runs record their scene state
        always wants the panel that replays it, so there is nothing for the ``.vast`` to decide
        and nothing it should have to write. A backend that produces no such artifact returns ``[]`` --
        Gazebo has no scene-descriptor export, so it has no 3D panel to offer and must not
        claim one.

        What *every* campaign gets regardless of simulator is
        :data:`~robovast.common.config.ALWAYS_ON_PANELS`, not this: a backend contributes only
        what it alone knows.

        Contributed *defaults*: a campaign that declares the same panel type itself keeps its
        own entry, exactly as ``execution.env`` wins over :meth:`env`. A backend supplies what
        it knows, not decisions it takes away.
        """
        return []

    def scene_export(self, cfg, execution: dict, *, world: str, max_tex_dim: int,
                     overrides: dict, overrides_file: Optional[str] = None) -> Optional[str]:
        """Command that compiles *world* into the run view's scene, or ``None``.

        Returned as a **string**, run through ``shlex.split`` by the ``shell`` input
        generator, with ``{out}`` for the output directory. It runs in the campaign's own
        simulator image, so it may name that image's tools.

        Companion to :meth:`records_scene_state`: one says a run records the motion a
        ``scene3d`` panel replays, this one says the geometry it is replayed against can be
        rebuilt. ``None`` -- the default -- means this backend has no exporter, which is a
        normal answer: Gazebo has none.

        What the command writes is RoboVAST's contract: :data:`SCENE_FILE` in ``{out}``, a
        binary glTF file with the ``extras`` the scene section of ``docs/simulators.rst``
        states, and a ``.generated.json`` manifest -- so a second backend implements against
        it rather than inventing one. What belongs here is only the
        command: which tool, and how it spells its arguments -- ``overrides`` in particular,
        whose serialization is the simulator's own convention.

        ``overrides_file`` is the same mapping already written as YAML and staged where the
        command can read it, at that absolute in-container path. Prefer it: argv is the wrong
        channel for a nested tree, and flattening one loses it to quoting -- a list of
        obstacle instances reached an exporter as ``KeyError: '"pos"'``, which surfaces only
        when somebody opens the run view. ``None`` when there are no overrides.
        """
        return None

    def health_command(self, cfg, execution: dict, *, run_dir: str) -> Optional[str]:
        """Command that reports whether a **live** run is healthy, and where everything is.

        The other side of :meth:`simulation_screenshot`: that renders a moment of a *finished*
        recording, this asks a run that is still going what state it is in. Only the simulator
        can answer either, and only it knows what its own records are called -- which is why the
        command is named here rather than assembled by the service from a second copy of those
        names.

        Expected to print JSON on stdout and to be cheap enough to poll: the service runs it
        while a campaign is live, so a command that folds a whole file is the wrong shape for
        this hook.

        ``None`` -- the default -- is a normal answer, and the same kind Gazebo gives to
        :meth:`scene_export`: a simulator RoboVAST merely launches cannot be asked how it is
        doing. The caller reports that as a capability this campaign's simulator lacks, never as
        a healthy run.

        *run_dir* is where this run's records are **inside the container**
        (``/out/<config>/<run>``). Returned as a **string** run through ``shlex.split``, as
        :meth:`simulation_screenshot` is, so a backend writes the command it would type.
        """
        return None

    def tap_command(self, cfg, execution: dict, *, run_dir: str,
                    selection: list) -> Optional[list]:
        """Command whose stdout is a **live** run's present state, line by line, or ``None``.

        The tap: the service starts it in the running simulation container on demand and
        relays its stdout for a bounded time (``tap_job`` on every surface). Where
        :meth:`health_command` is a fixed read the service polls, this one *follows*, so it
        is asked only while somebody is watching and never by a poll.

        The default is the **shape's** answer, because in the ROS shape the simulator's
        container speaks ROS whatever the simulator is: *selection* names topics and the
        command is :func:`ros_tap_command` -- ``ros2 topic echo`` per topic, ``ros2 topic
        list`` for an empty selection so a caller learns what it can select. The stepped
        shape has no process to ask beside the scenario's own, so it answers ``None``. A
        backend overrides either way: to name a tool of its own, or to say ``None`` because
        its recording is already the live view, as roqsim does.

        ``None`` is a normal answer, reported by the service as "no tap for" this
        simulator, never as a tap that printed nothing.

        Returned as **argv**, never a shell string: the service runs it inside the run's own
        environment (the ROS overlay sourced), and quoting it once there is what keeps a topic
        name from being re-parsed by a shell on the way. *run_dir* is where this run's records
        are inside the container, for a backend whose tool reads them.
        """
        del cfg, run_dir
        if shape_for(execution.get("mode")) != SHAPE_ROS:
            return None
        return ros_tap_command(selection)

    def run_state_file(self, cfg, execution: dict) -> Optional[str]:
        """The run-relative recording :meth:`simulation_screenshot` renders from, or ``None``.

        A backend that sets up a recording (roqsim asks for one in :meth:`env`) is the only
        thing that knows what the file is called, so it says so here rather than the service
        keeping a second copy of that name. ``None`` -- the default -- goes with a backend that
        records nothing, which is also one that cannot re-render.
        """
        return None

    def simulation_screenshot(self, cfg, execution: dict, *, state: str,
                              at: Optional[float], view: dict, focus: list,
                              camera: Optional[str], size: str) -> Optional[str]:
        """Command that renders one frame of a recorded run, or ``None``.

        The other half of what a simulator can be asked to show. :meth:`scene_export` rebuilds
        the *geometry* once per world; this renders **one moment of one run, from a viewpoint
        the caller picks** -- which needs the simulator itself, because nothing else can put
        the world back into the state the recording captured.

        ``None``, the default, is a normal answer and the same one Gazebo gives to
        :meth:`scene_export`: a simulator RoboVAST merely launches cannot be asked to re-render
        anything. The caller reports that as a capability this campaign's simulator lacks.

        Returned as a **string** run through ``shlex.split``, with ``{out}`` for the output
        directory (write the image as ``{out}/frame.png``) and *state* already spelled as the
        generator's input placeholder -- so it can be dropped into the command verbatim.

        Args:
            state: The run's recording, as a placeholder the input generator substitutes.
            at: Simulated seconds to render, or ``None`` for the recording's last sample.
            view: Camera pose. **RoboVAST's vocabulary, not the backend's** --
                :data:`VIEW_KEYS`, already validated. Unlike :meth:`scene_export`'s
                ``overrides``, whose serialization really is the simulator's own convention, a
                viewpoint is the same idea everywhere and a caller should not have to learn one
                spelling per simulator. Map these onto whatever the tool calls them.
            focus: Entity or body names to frame on, letting the simulator choose the angle.
            camera: A camera the world itself defines. It owns its pose, so callers are
                refused if they combine it with *view*/*focus* before reaching here.
            size: ``WxH``.
        """
        return None


#: The camera pose a screenshot may ask for, in RoboVAST's terms. Deliberately small and
#: deliberately generic: these four describe an orbit camera in any simulator, which is what
#: lets one tool description enumerate what is valid instead of sending a caller to a
#: simulator's own docs. A backend may accept more and documents that itself.
VIEW_KEYS: frozenset = frozenset({"lookat", "distance", "azimuth", "elevation"})


def parse_view(pairs) -> dict:
    """``["azimuth=90", "lookat=1,2,0"]`` -> ``{"azimuth": "90", "lookat": "1,2,0"}``.

    Rejects an unknown key by **naming the valid ones**, because the caller here is usually a
    model reading an error message, and "unknown key" without the vocabulary is a guess-again.
    Values stay strings: what a backend does with ``1,2,0`` is its own business.
    """
    out: dict = {}
    for pair in pairs or []:
        key, sep, value = str(pair).partition("=")
        key = key.strip()
        if not sep:
            raise ValueError(
                f"view entry {pair!r} is not key=value; the keys are "
                f"{', '.join(sorted(VIEW_KEYS))}")
        if key not in VIEW_KEYS:
            raise ValueError(
                f"unknown view key {key!r}; the keys are {', '.join(sorted(VIEW_KEYS))}")
        out[key] = value.strip()
    return out


def run_state_filename(execution: dict, base_dir: str = "") -> Optional[str]:
    """The configured backend's :meth:`SimulatorBackend.run_state_file`, or ``None``."""
    if not (name := backend_name(execution or {})):
        return None
    backend = resolve_backend(name, base_dir)
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    return backend.run_state_file(_validated_cfg(backend, block, name), execution)


def health_command(execution: dict, *, run_dir: str, base_dir: str = "") -> Optional[str]:
    """The configured backend's :meth:`SimulatorBackend.health_command`, or ``None``.

    Same seam as :func:`simulation_screenshot_command`, and ``None`` means the same kind of
    thing: this campaign's simulator does not report its own health, rather than the run being
    fine. **Core names no simulator here** -- the backend names its own command, exactly as it
    already names its images and its recording.
    """
    if not (name := backend_name(execution or {})):
        return None
    backend = resolve_backend(name, base_dir)
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    cfg = _validated_cfg(backend, block, name)
    return backend.health_command(cfg, execution, run_dir=run_dir)


#: The word in a tap selection that asks for ``ros2 topic echo --csv``: one value per line
#: rather than a YAML document per message, which is what a reader plotting a stream wants.
TAP_CSV = "csv"


def ros_tap_command(selection: list) -> list:
    """``ros2 topic echo`` for every topic in *selection*, as argv; the topic list for none.

    One command whatever the selection, so the exec starts exactly one process and stops
    exactly one: a single topic is echoed directly, several are echoed side by side under one
    shell with each line prefixed by its topic, since a stream of two interleaved YAML
    documents cannot be read otherwise. :data:`TAP_CSV` in the selection is a flag, not a
    topic. Empty is ``ros2 topic list`` once, which ends on its own.

    ``PYTHONUNBUFFERED`` because ``ros2`` is Python and its stdout is a pipe here, not a
    terminal: block-buffered, a tap of a slow topic would show nothing for its whole bounded
    life and then everything as it was killed.
    """
    names = [str(name) for name in selection or [] if str(name) != TAP_CSV]
    for name in names:
        if not name.strip() or any(ch.isspace() for ch in name):
            raise ValueError(f"a topic name has no whitespace: {name!r}")
    if not names:
        return ["ros2", "topic", "list"]
    echo = ["ros2", "topic", "echo"] + (["--csv"] if TAP_CSV in (selection or []) else [])
    if len(names) == 1:
        return ["env", "PYTHONUNBUFFERED=1", *echo, names[0]]
    tagged = [f"{shlex.join(echo + [name])} | while IFS= read -r line; do "
              f"printf '%s %s\\n' {shlex.quote(name)} \"$line\"; done"
              for name in names]
    return ["env", "PYTHONUNBUFFERED=1", "/bin/bash", "-c", " & ".join(tagged) + " & wait"]


def tap_command(execution: dict, *, run_dir: str, selection: list,
                base_dir: str = "") -> Optional[list]:
    """The configured backend's :meth:`SimulatorBackend.tap_command`, or ``None``.

    Same seam as :func:`health_command`. A campaign with no backend at all gets the base
    class's answer -- the shape's -- because the ROS shape's tap is a property of the shape
    and a simulator RoboVAST merely launches still publishes topics.
    """
    name = backend_name(execution or {})
    backend = resolve_backend(name, base_dir) if name else SimulatorBackend()
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    cfg = _validated_cfg(backend, block, name) if name else None
    return backend.tap_command(cfg, execution, run_dir=run_dir, selection=list(selection or []))


def simulation_screenshot_command(execution: dict, *, state: str, at: Optional[float],
                                  view: dict, focus: list, camera: Optional[str],
                                  size: str, base_dir: str = "") -> Optional[str]:
    """The configured backend's :meth:`SimulatorBackend.simulation_screenshot`, or ``None``.

    Same seam as :func:`scene_export_command`, and ``None`` means the same kind of thing:
    this campaign's simulator does not render views, rather than a tool being missing.
    """
    if not (name := backend_name(execution or {})):
        return None
    backend = resolve_backend(name, base_dir)
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    cfg = _validated_cfg(backend, block, name)
    return backend.simulation_screenshot(cfg, execution, state=state, at=at, view=view,
                                         focus=focus, camera=camera, size=size)


def scene_export_command(execution: dict, *, world: str, max_tex_dim: int,
                         overrides: dict, base_dir: str = "",
                         overrides_file: Optional[str] = None) -> Optional[str]:
    """The configured backend's :meth:`SimulatorBackend.scene_export`, or ``None``.

    The seam that keeps one simulator's exporter out of the service: what a campaign's
    geometry is built with is the backend's answer, and the backend is one the campaign
    already names. Unresolvable or silent backend -> ``None``, which the caller reports as
    "this campaign's simulator builds no geometry" rather than as a missing tool.

    The frozen config is validated like any other -- a campaign whose ``.vast`` names a key
    the backend has since retired does not render, and says which key. Geometry is rebuilt
    with today's code, so a config today's code cannot read is not one to guess at.
    """
    if not (name := backend_name(execution or {})):
        return None
    backend = resolve_backend(name, base_dir)
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    cfg = _validated_cfg(backend, block, name)
    return backend.scene_export(cfg, execution, world=world, max_tex_dim=max_tex_dim,
                                overrides=overrides, overrides_file=overrides_file)


def ground_truth_source(execution: dict, base_dir: str = "") -> Optional[dict]:
    """The configured backend's :meth:`SimulatorBackend.ground_truth`, or ``None``.

    A campaign with no backend -- a simulator its scenario launches itself -- has the base
    class's answer: the ROS convention.
    """
    if not (name := backend_name(execution or {})):
        return None
    backend = resolve_backend(name, base_dir)
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    return backend.ground_truth(_validated_cfg(backend, block, name), execution)


def merge_default_panels(raw_panels: list, execution: dict, base_dir: str = "") -> list:
    """*raw_panels* with the contributed panels prepended: the always-on set plus the
    configured backend's own.

    Two sources, one rule. :data:`~robovast.common.config.ALWAYS_ON_PANELS` is what no campaign
    can do without (the ``playback`` transport); a backend adds what it alone knows it always
    records (roqsim's ``scene3d``). Merged here, where the service reads the list, rather than in
    the web UI -- doing it there would mean the run view showing a panel the served list does not
    contain.

    Precedence follows ``execution.env``'s documented rule: a campaign that declares the type
    itself keeps its own entry, at its own position and with its own props. Contributed panels go
    *first* because ``playback`` docks flush against the bottom edge (the first ``bottom`` bar in
    the list takes the edge) and ``scene3d`` is the full-bleed base layer the others float over --
    which is also the order a ``.vast`` wrote them in by hand.

    A backend that cannot be resolved contributes nothing rather than failing: the panel list is
    read to *show* a campaign, including one whose backend package is not installed here. The
    always-on set stands either way -- an unresolvable backend must not take the transport bar
    with it.
    """
    contributed = list(ALWAYS_ON_PANELS)
    if name := backend_name(execution or {}):
        try:
            backend = resolve_backend(name, base_dir)
            cfg = ((execution.get("containers") or {}).get("simulation") or {})
            contributed += backend.default_panels(cfg, execution) or []
        except Exception:  # pylint: disable=broad-except
            pass

    # Through `flatten_panel_shorthand` rather than a walk of its own, so "which type is this
    # entry" cannot come to mean one thing here and another where the list is validated or served.
    declared = {flatten_panel_shorthand(entry).get("type") for entry in raw_panels
                if isinstance(entry, (str, dict))}
    extra = [p for p in contributed
             if flatten_panel_shorthand(p).get("type") not in declared]
    return extra + list(raw_panels)


def resolve_backend(name: str, base_dir: str = "") -> SimulatorBackend:
    """Load a backend by entry-point name, or by ``.vast``-relative ``<file>.py:<Class>``.

    The file form is the escape hatch for a campaign whose service environment does not
    have the backend installed: a descriptor next to the ``.vast`` works without any
    deployment step. Same resolution as variation plugins (``plugin_ref.load_ref``), so
    there is one spelling to learn.
    """
    from robovast.common.plugin_ref import load_ref
    loaded = load_ref(name, SIMULATOR_GROUP, base_dir)
    backend = loaded() if isinstance(loaded, type) else loaded
    if not isinstance(backend, SimulatorBackend):
        raise ValueError(
            f"simulator backend '{name}' is a {type(backend).__name__}, not a "
            "SimulatorBackend; it must subclass "
            "robovast.common.simulators.SimulatorBackend")
    return backend


def backend_name(execution: dict) -> Optional[str]:
    """The backend a campaign's ``execution`` names, if any."""
    containers = execution.get("containers") or {}
    block = containers.get(SIMULATION_CONTAINER)
    return (block or {}).get("backend") if isinstance(block, dict) else None


def fold_stepped_simulation(execution: dict) -> dict:
    """*execution* with a stepped simulator's container-level keys moved onto ``scenario``.

    A stepped simulator IS the scenario container, so its two blocks collapse into one: the
    keys of :data:`_CONTAINER_KEYS` (``image``, ``resources``, ...) move from ``simulation`` to
    ``scenario`` wherever ``scenario`` does not set them itself, and ``simulation`` keeps only
    ``backend`` and the backend's own keys, which is what marks it as folded. Anything else --
    the ROS shape, or no backend named -- comes back with its blocks as they are.

    :func:`apply_backend` folds through this before any backend default lands. It needs no
    backend resolved, so a reader of a finished campaign's config (the sizing advice) learns
    from it which reservation the single container ran with.
    """
    containers = {name_: dict(block or {})
                  for name_, block in (execution.get("containers") or {}).items()}
    if (backend_name(execution)
            and shape_for(execution.get("mode", "auto")) == SHAPE_STEPPED):
        sim_block = containers.get(SIMULATION_CONTAINER) or {}
        scenario_block = containers.setdefault(SCENARIO_CONTAINER, {})
        for key in _CONTAINER_KEYS:
            if sim_block.get(key) is not None:
                _set_if_unset(scenario_block, key, sim_block.pop(key))
    return {**execution, "containers": containers}


def apply_backend(execution: dict, base_dir: str = "") -> dict:
    """Return *execution* with its backend's contributions merged in.

    Called once, where the raw ``execution`` mapping is turned into what the execution
    backend reads, so every consumer downstream -- the container plan, the image builds, the env --
    sees one already-complete picture rather than each re-asking the backend.

    The campaign always wins: a backend supplies defaults for keys the author left out,
    and never overrides one they set.

    *execution*'s ``recording`` block is handed to :meth:`SimulatorBackend.env` as its model,
    so the environment stored here already carries what the simulator is asked to record; an
    absent block means the simulator records everything.
    """
    name = backend_name(execution)
    if not name:
        return execution
    backend = resolve_backend(name, base_dir)
    shape = shape_for(execution.get("mode", "auto"))
    if shape not in backend.SUPPORTED_SHAPES:
        raise ValueError(
            f"simulator backend '{name}' does not support the "
            f"{'ROS' if shape == SHAPE_ROS else 'stepped'} shape that execution.mode "
            f"'{execution.get('mode')}' implies; it supports: "
            + ", ".join(sorted(backend.SUPPORTED_SHAPES)))

    # The author's keys move *first*, so a backend default cannot outrank an image set on the
    # ``simulation`` block -- the block they would naturally reach for, since that is where
    # they named the backend in the first place.
    containers = fold_stepped_simulation(execution)["containers"]
    cfg = _validated_cfg(backend, containers.get(SIMULATION_CONTAINER) or {}, name)

    for target, defaults in backend.containers(cfg, execution).items():
        block = containers.setdefault(target, {})
        for key, value in (defaults or {}).items():
            _set_if_unset(block, key, value)

    result = dict(execution)
    result["containers"] = containers
    if shape == SHAPE_STEPPED and not result.get("simulation"):
        ref = backend.simulation_ref(cfg, execution)
        if ref:
            result["simulation"] = ref
    contributed = backend.env(cfg, execution, recording_config(execution.get("recording")))
    if contributed:
        result["_backend_env"] = contributed
    if shape == SHAPE_ROS:
        result["_publishes_clock"] = backend.publishes_clock(cfg, execution)
    return result


def scenario_use_sim_time(execution: dict) -> bool:
    """Whether scenario-execution runs with ``use_sim_time``, for an applied *execution*.

    Only the ROS shape has a choice. There the campaign's ``execution.use_sim_time`` wins,
    then the backend's :meth:`SimulatorBackend.publishes_clock`; where neither answers, this
    refuses rather than guessing. Outside it a ``use_sim_time`` would be ignored -- the stepped
    shape's scenario clock is the simulation's step count -- so it is refused instead.
    """
    authored = execution.get("use_sim_time")
    if shape_for(execution.get("mode", "auto")) != SHAPE_ROS:
        if authored is not None:
            raise ValueError(
                "execution.use_sim_time applies to the ROS shape (mode: ros2) only, not to "
                f"mode '{execution.get('mode', 'auto')}'. Remove it, or set mode: ros2.")
        return False
    if authored is not None:
        return bool(authored)
    answer = execution.get("_publishes_clock")
    if answer is not None:
        return bool(answer)
    name = backend_name(execution)
    who = (f"simulator backend '{name}' does not say" if name
           else "no simulator backend is declared to say")
    raise ValueError(
        f"execution.use_sim_time is required: {who} whether the simulator publishes /clock. "
        "Set true to run the scenario's durations on the simulator's clock, or false to run "
        "them on wall time (for instance when the scenario starts the simulator itself).")


class ContainerQuery:
    """A question only the simulator can answer, and where to run it.

    :meth:`SimulatorBackend.input_files` may return one of these instead of a list. RoboVAST
    runs *command* in *spec*'s image, reads **one line of JSON** from its stdout, and uses the
    answer -- so the backend states the question without importing the simulator, and the
    answer comes from the very image that will run the campaign.

    The reply shape is RoboVAST's contract rather than any simulator's, so a second backend
    satisfies it without anyone editing this file::

        {"packaged": false, "inputs": ["/abs/path/one", "/abs/path/two"]}

    ``packaged: true`` means the files arrive with something already installed in the image
    and nothing has to travel. ``inputs`` are absolute paths **as the container sees them**;
    the runner mounts the campaign's directory at its own path, so anything under it is a file
    the campaign owns and everything else came with the image.

    The command runs in the environment a run's own processes have (the ROS overlay a run's
    entrypoint sources), whichever runner starts it. A command that exits non-zero may still
    print a JSON report; its ``problems`` (``[{"stage": ..., "message": ...}]``) are what the
    refusal quotes.

    *documents* is ``{container path: mapping}`` the query needs mounted as YAML -- an override
    tree, which argv cannot carry. It travels on the query rather than being re-derived by the
    caller, because the path the command names and the path the file is mounted at have to be the
    same string, and two places deciding it separately is a mismatch nothing detects until the
    simulator reports a file it cannot find.
    """

    __slots__ = ("spec", "command", "documents")

    def __init__(self, spec, command, documents=None):
        self.spec = spec
        self.command = list(command)
        self.documents = dict(documents or {})


#: Sentinel kept out of the public surface; see ``sim_override_paths``.
DOTTED_ROOT_UNSET = object()


#: The keys a simulator's override document holds its component list under. ``plugins`` is roqsim's
#: former spelling of ``components``, still accepted there and so still possible here.
_COMPONENT_ROOTS = ("components", "plugins")


def sim_override_paths(backend: SimulatorBackend, block: dict) -> set:
    """The component paths a resolved ``sim`` block's overrides address, as segment tuples.

    ``overrides.components.robot.lidar.rays`` -> ``("robot", "lidar", "rays")``. The whole path,
    because a component's ADDRESS is a path too (``robot.lidar``) and is not a fixed number of
    segments -- the first one alone told you nothing once a sensor could live inside a robot.
    A caller pairs these with the addresses a simulator publishes; see :func:`unknown_override_paths`.

    Dotted keys are split, because an override document may spell one address either way and both
    mean the same assignment where it is applied.
    """
    root = getattr(backend, "DOTTED_ROOT", None)
    if not root:
        return set()
    tree = (block or {}).get(root) or {}
    for key in _COMPONENT_ROOTS:
        node = tree.get(key)
        if isinstance(node, dict):
            return {tuple(p) for p in _leaf_paths(node)}
    return set()


def _leaf_paths(node, prefix=()):
    """Every root-to-leaf path through *node*, with dotted keys split into segments."""
    if isinstance(node, dict) and node:
        for key, value in node.items():
            yield from _leaf_paths(value, prefix + tuple(str(key).split(".")))
        return
    yield prefix


def unknown_override_paths(paths: set, addresses) -> list:
    """Which of *paths* no published address accounts for.

    An address accounts for a path when its segments are a PREFIX of it: everything after the
    address is a path into that component's config, and a key absent from the world may still be
    valid (a plugin accepts keys its world leaves at the default). So the check is on the half a
    simulator refuses outright -- the address -- and nothing more.

    That deliberately mirrors the acceptance set of the simulator's own resolution rather than being
    stricter than it. A path under a real address is accepted here even if the next segment names no
    component, because the simulator will accept it too: it is then a config key, and the two are not
    distinguishable from either side. Being stricter would turn a working campaign into a refused
    one, which is worse than the mistake it would catch.
    """
    known = [tuple(a.split(".")) for a in addresses]
    return sorted(
        ".".join(p) for p in paths if not any(p[: len(a)] == a for a in known if a)
    )

def simulator_image(execution: dict, declared: Optional[dict] = None) -> str:
    """The image this execution's simulator runs in: the one it builds, the campaign's, else the
    backend's own.

    A simulator whose container adds packages (``python_packages``, ``system_packages``,
    ``ros_packages``) runs the image the campaign builds, so the answer is the symbolic
    ``build:<container>`` ref, which composition resolves to that image
    (``config_generation.set_built_images``). It outranks an authored ``image:``, which is then
    only the base the build starts from -- except in a replay of a campaign whose source asked
    its simulator in that base image, which asks it there again
    (``config_generation.replays_base_image``).

    One place, and it has to be, because :func:`apply_backend` applies the same precedence to the
    *run* -- the author's ``image:`` on the block outranks a backend default -- and a second copy
    would be free to disagree with it. A backend asking the simulator a question
    (:meth:`SimulatorBackend.describe_query`, :meth:`~SimulatorBackend.input_files`) passes its own
    ``containers()`` as *declared* and gets the answer for free, rather than re-deriving which
    container the simulator runs in for this shape.

    Getting it wrong is the silent kind of wrong: a world ref that resolves only in the campaign's
    built image does not resolve in a default one, so the simulator answers nothing and whatever
    the answer was for quietly does not happen.

    The shape decides which container is the simulator's, and only that container is read. An
    image on any OTHER container is a different program's -- in the ROS shape a campaign names
    one for ``scenario`` because that is where scenario-execution runs, and answering with it
    sends the simulator's own question into an image that has no simulator in it.
    """
    containers = (execution or {}).get("containers") or {}
    stepped = shape_for((execution or {}).get("mode", "auto")) == SHAPE_STEPPED
    target = SCENARIO_CONTAINER if stepped else SIMULATION_CONTAINER
    # In the stepped shape ``apply_backend`` moves the author's container-level keys off the
    # ``simulation`` block onto ``scenario`` before any default lands, so an image written on
    # either block is the one the simulator runs in -- and the move decides which wins.
    authored = [target, SIMULATION_CONTAINER] if stepped else [target]
    # Merged from every block that describes the container, as ``plan_containers`` merges
    # them, so packages written on ``simulation`` build the scenario container when stepped.
    if any(((containers.get(name) or {}).get(key))
           for name in authored
           for key in ("python_packages", "system_packages", "ros_packages")):
        from robovast.common.config_generation import \
            replays_base_image  # pylint: disable=import-outside-toplevel
        from robovast.common.execution import \
            BUILD_IMAGE_PREFIX  # pylint: disable=import-outside-toplevel
        if not replays_base_image(target):
            return f"{BUILD_IMAGE_PREFIX}{target}"
    for name in authored:
        image = ((containers.get(name) or {}).get("image") or "").strip()
        if image:
            return image
    return ((declared or {}).get(target) or {}).get("image", "").strip()


def campaign_sim_block(execution: dict) -> dict:
    """The backend's own keys as the ``.vast`` declared them -- the campaign default.

    Container-level keys (``image``, ``resources``, ...) are RoboVAST's and stay
    campaign-level; what is left describes the simulator and is what a configuration may
    overlay.
    """
    block = ((execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {})
    if not isinstance(block, dict):
        return {}
    return {k: v for k, v in block.items()
            if k not in _ROBOVAST_KEYS and v is not None}


def flatten_sim_block(block, prefix: str = "") -> dict:
    """Nested ``sim:`` mapping -> ``{dotted path: leaf}``.

    A configuration entry carries exactly one shape for this channel -- a flat mapping of
    destination to value -- whether the value was authored as a nested ``sim:`` block or
    written by a variation as a dotted path. Two shapes on one key is how a reader ends up
    guessing which one they are looking at.
    """
    out = {}
    for key, value in (block or {}).items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            out.update(flatten_sim_block(value, f"{path}."))
        else:
            out[path] = value
    return out


def unflatten_sim_block(flat: dict) -> dict:
    """``{dotted path: leaf}`` -> nested ``sim:`` mapping. Inverse of :func:`flatten_sim_block`.

    Composition works on the flat form, because that is the only shape in which two writes to
    one destination are the same key. What a configuration *carries* is the nested form, so
    anything that composes a block has to put it back -- a channel whose shape depended on
    whether presets were involved would be the "two shapes on one key" that
    :func:`flatten_sim_block` exists to prevent.
    """
    out: dict = {}
    for path, value in (flat or {}).items():
        parts = str(path).split(".")
        node = out
        for part in parts[:-1]:
            existing = node.get(part)
            if existing is not None and not isinstance(existing, dict):
                raise ValueError(
                    f"sim: destination {path!r} is under {part!r}, which is already set to a "
                    f"value ({existing!r}). One of them has to go: a destination cannot be both "
                    "a leaf and a branch.")
            node = node.setdefault(part, {})
        last = parts[-1]
        if isinstance(node.get(last), dict) and node[last]:
            raise ValueError(
                f"sim: destination {path!r} is set to a value, but destinations under it are "
                "set too. One of them has to go.")
        node[last] = value
    return out


def backend_own_keys(backend: SimulatorBackend) -> Optional[set]:
    """The key names a backend's ``CONFIG_CLASS`` declares, or ``None`` if it has none."""
    model = getattr(backend, "CONFIG_CLASS", None)
    fields = getattr(model, "model_fields", None) if model is not None else None
    return set(fields) if fields else None


def resolve_sim_path(backend: SimulatorBackend, path: str, name: str = "") -> tuple:
    """A ``sim:`` destination -> the key path it addresses in the backend's block.

    A bare backend key is that key; anything else lands under the backend's
    :attr:`~SimulatorBackend.DOTTED_ROOT`. A backend that declares no root has no short
    form, so an unrecognized first segment is refused naming the keys that exist -- the
    alternative being a campaign that composes cleanly and fails after the image pull.
    """
    parts = tuple(p for p in str(path).split(".") if p)
    if not parts:
        raise ValueError(
            f"simulator backend '{name}': a sim: destination cannot be empty")
    own = backend_own_keys(backend)
    if own is None or parts[0] in own:
        return parts
    root = getattr(backend, "DOTTED_ROOT", None)
    if root is None:
        raise ValueError(
            f"'{path}' is not a key of simulator backend '{name}'; its keys are: "
            + ", ".join(sorted(own)))
    if root not in own:
        raise ValueError(
            f"simulator backend '{name}' declares DOTTED_ROOT '{root}', which is not one "
            "of its own keys: " + ", ".join(sorted(own)))
    return (root,) + parts


def _deep_set(target: dict, path: tuple, value) -> None:
    """Set *value* at *path*, creating the intermediate mappings it names."""
    node = target
    for key in path[:-1]:
        nxt = node.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            node[key] = nxt
        node = nxt
    node[path[-1]] = value


def _absolute_staged_path(value, deploy_paths: set, prefix: str):
    """Rewrite a value naming a staged config file to its absolute path in the container.

    A value is a file *because it equals a staged deploy path*, not because anyone declared
    the key file-valued -- so no backend has to say which of its keys hold paths.

    **Absolute**, unlike the scenario channel, which needs no rewrite at all: a scenario
    resolves a file parameter against its own directory, which is the config mount itself,
    while a simulator is a separate process with an unrelated working directory. Only the
    world reaches the simulator through a backend's own path handling; the override tree
    travels verbatim into a document the simulator reads, so a relative value in it would
    be resolved against wherever that process happens to run.
    """
    if isinstance(value, dict):
        return {k: _absolute_staged_path(v, deploy_paths, prefix)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_absolute_staged_path(v, deploy_paths, prefix) for v in value]
    if isinstance(value, str) and value in deploy_paths:
        return f"{prefix}/{value}"
    return value


def merge_sim_block(execution: dict, sim_values=None, base_dir: str = "", *,
                    deploy_paths=None) -> dict:
    """Campaign default + one configuration's ``sim`` values -> one validated block.

    *sim_values* is the flat ``{dotted destination: value}`` a configuration carries. The
    campaign's own ``simulation`` block is flattened the same way, so the two merge as one
    kind of thing and a per-config value simply wins.

    Returns a plain mapping -- the resolved block, recorded on the configuration and later
    written to ``sim.config``. Raises naming the backend if the result is not valid for it.
    """
    name = backend_name(execution or {})
    if not name:
        return {}
    backend = resolve_backend(name, base_dir)

    merged: dict = {}
    for path, value in flatten_sim_block(campaign_sim_block(execution)).items():
        _deep_set(merged, resolve_sim_path(backend, path, name), value)
    for path, value in (sim_values or {}).items():
        _deep_set(merged, resolve_sim_path(backend, path, name), value)

    if deploy_paths:
        # The config mount itself: a configuration's own copy of a file is staged where the
        # campaign's copy would have been, so the deploy path IS the path in the container.
        merged = _absolute_staged_path(merged, set(deploy_paths), CONFIG_MOUNT)

    cfg = _validated_cfg(backend, merged, name)
    dump = getattr(cfg, "model_dump", None)
    return dump(exclude_none=True) if dump else dict(cfg)


def sim_input_files(execution: dict, block: dict, base_dir: str = "",
                    run_query=None) -> list:
    """:meth:`SimulatorBackend.input_files` for one resolved ``sim`` block.

    Asked once per **distinct** block rather than once per campaign, because a campaign
    that varies its world has several and every one has to travel: a world that is not
    staged is a run that cannot start, discovered after the image pull.
    """
    name = backend_name(execution or {})
    if not name:
        return []
    backend = resolve_backend(name, base_dir)
    cfg = _validated_cfg(backend, dict(block or {}), name)
    declared = backend.input_files(cfg, execution, base_dir)
    if isinstance(declared, ContainerQuery):
        # Answering needs the simulator's image. Composition passes *run_query* because it
        # owns the runner factory; validation and previews do not, and start no containers --
        # they report nothing rather than a partial list, since a partial list of what must
        # travel reads as a complete one.
        return list(run_query(declared) or []) if run_query else []
    return [str(p) for p in (declared or [])]


#: A fully qualified ROS 2 topic name: what an on-demand stream is matched on, exactly. Anything
#: else -- a relative name, a substitution, whitespace -- would not match the topic the recorder
#: sees, so the stream would be recorded while the record says it was left out.
_ROS_TOPIC = re.compile(r"^(/[A-Za-z_][A-Za-z0-9_]*)+$")


#: How a simulator gives a stream the run's bag leaves out (``given_as``): ``stored`` and
#: ``rebuilt`` are in its own recording, kept as published or drawn again from the recorded
#: state; ``on_demand`` is computed only while subscribed, which a recording of every topic
#: would make it compute every frame.
GIVEN_AS = ("stored", "rebuilt", "on_demand")


def checked_streams(rows, who: str) -> list:
    """*rows* -- ``[{"topic", "type", "given_as"}, ...]`` -- checked, deduplicated and sorted
    by topic; a row without ``given_as`` is ``on_demand``.

    Refused rather than repaired when a row names no fully qualified topic, or says it is
    given some other way: a stream this cannot name is one the run would record while its
    record says it was left out.
    """
    if not isinstance(rows, list):
        raise ValueError(f"{who} did not list its on-demand streams; got {str(rows)[:200]}")
    streams = {}
    for row in rows:
        topic = row.get("topic") if isinstance(row, dict) else None
        if not isinstance(topic, str) or not _ROS_TOPIC.match(topic):
            raise ValueError(f"{who} named an on-demand stream that is not a fully qualified "
                             f"ROS 2 topic: {row!r}")
        given_as = row.get("given_as") or "on_demand"
        if given_as not in GIVEN_AS:
            raise ValueError(f"{who} says {topic} is given as {given_as!r}; one of "
                             f"{', '.join(GIVEN_AS)} is what a run's record can say")
        streams[topic] = {"topic": topic, "type": str(row.get("type") or ""),
                          "given_as": given_as}
    return [streams[topic] for topic in sorted(streams)]


def sim_on_demand_streams(execution: dict, block: dict, base_dir: str = "", run_query=None):
    """:meth:`SimulatorBackend.on_demand_streams` for one resolved ``sim`` block.

    ``None`` when the backend cannot say. A query is answered by *run_query* (the reply's
    JSON) and read by :meth:`SimulatorBackend.on_demand_from_reply`; without *run_query* this
    raises, since leaving the question unasked would record every stream it exists to leave
    out.
    """
    name = backend_name(execution or {})
    if not name:
        return None
    backend = resolve_backend(name, base_dir)
    cfg = _validated_cfg(backend, dict(block or {}), name)
    declared = backend.on_demand_streams(cfg, execution)
    if declared is None:
        return None
    who = f"simulator backend '{name}'"
    if isinstance(declared, ContainerQuery):
        if run_query is None:
            raise RuntimeError(f"{who} answers which streams it computes on demand with a "
                               "query in its image, and nothing here can run one")
        try:
            declared = backend.on_demand_from_reply(cfg, execution, run_query(declared))
        except ValueError as exc:
            raise ValueError(f"{who} could not say which streams it computes on demand: "
                             f"{exc}") from exc
    return checked_streams(declared, who)


def sim_rebuild_bag(execution: dict, block: dict, base_dir: str = "", **kwargs):
    """:meth:`SimulatorBackend.rebuild_bag` for one resolved ``sim`` block; ``None`` when the
    campaign has no simulator backend or its backend cannot."""
    name = backend_name(execution or {})
    if not name:
        return None
    backend = resolve_backend(name, base_dir)
    cfg = _validated_cfg(backend, dict(block or {}), name)
    return backend.rebuild_bag(cfg, execution, **kwargs)


def declares_on_demand_streams(execution: dict, block: dict, base_dir: str = "") -> bool:
    """Whether the configured backend can say which of its streams are on demand, for *block*."""
    name = backend_name(execution or {})
    if not name:
        return False
    backend = resolve_backend(name, base_dir)
    cfg = _validated_cfg(backend, dict(block or {}), name)
    return backend.on_demand_streams(cfg, execution) is not None


def sim_job_overlay(execution: dict, block: dict, base_dir: str = "") -> dict:
    """What one job's resolved ``sim`` block contributes: ``{command, env, document, reset}``.

    :func:`apply_backend`'s per-job twin, and deliberately the *same* hooks: the command and
    the environment come from :meth:`~SimulatorBackend.containers` and
    :meth:`~SimulatorBackend.env` invoked with this job's block, so a backend cannot answer
    one thing at composition and another at dispatch.

    ``document`` is what the execution backend writes to :data:`SIM_OVERRIDES_MOUNT`, or ``None``.
    ``reset`` is the backend's :meth:`~SimulatorBackend.run_reset` answer, or ``None``.

    The recording block is read from *execution*, the one :func:`apply_backend` read: the
    overlay's ``env`` is merged over the campaign-level contribution, so a job asked with a
    different block would silently rewrite what the run records.
    """
    empty = {"command": None, "env": {}, "document": None, "reset": None}
    name = backend_name(execution or {})
    if not name:
        return empty
    backend = resolve_backend(name, base_dir)
    cfg = _validated_cfg(backend, dict(block or {}), name)
    contributed = backend.containers(cfg, execution) or {}
    sim_container = contributed.get(SIMULATION_CONTAINER) or {}
    return {
        "command": sim_container.get("command"),
        "env": backend.env(cfg, execution, recording_config(execution.get("recording"))) or {},
        "document": backend.sim_document(cfg, execution),
        "reset": backend.run_reset(cfg, execution),
    }


def _set_if_unset(block: dict, key: str, value) -> None:
    """Fill ``key`` when the block does not really carry a value for it.

    Not ``setdefault``: an unset optional field survives ``model_dump()`` as an explicit
    ``None``, so the key is *present* and ``setdefault`` declines -- and every backend
    default is silently dropped. Only callers holding a validated config hit that (the
    run path passes the raw YAML, where an unset key is simply absent), which is how a
    build could be planned against ``image: None`` while the run used the backend's
    image. Treating ``None`` as "unset" makes both callers agree.
    """
    if block.get(key) is None:
        block[key] = value


def _validated_cfg(backend: SimulatorBackend, block: dict, name: str):
    """Validate the backend's own keys against its ``CONFIG_CLASS``.

    Without one the block is handed over as-is: a backend with no keys of its own should
    not have to declare an empty model to say so.

    ``None`` values are dropped, matching :func:`sim_overlay_keys`. A container model field
    the author left unset arrives here as an explicit ``None``, and a CONFIG_CLASS forbidding
    extras cannot tell that from a key someone typed -- so a field added to the container
    model would break every campaign of every backend until its name reached
    :data:`_ROBOVAST_KEYS`. Dropping unset values makes that a naming slip rather than an
    outage.
    """
    own = {k: v for k, v in block.items() if k not in _ROBOVAST_KEYS and v is not None}
    if backend.CONFIG_CLASS is None:
        return own
    try:
        return backend.CONFIG_CLASS(**own)
    except Exception as err:  # noqa: BLE001 - re-raised naming the backend
        raise ValueError(
            f"execution.containers.{SIMULATION_CONTAINER} is not valid for simulator "
            f"backend '{name}': {err}") from None


#: Keys that describe the *container* rather than the simulator -- what moves to the
#: scenario block when a stepped simulator folds into it.
#:
#: ``provenance`` belongs here because it describes the ``image``: in the stepped shape the
#: image moves to the scenario block, and a statement of where that image came from that
#: stayed behind would describe a container that no longer names one. Leaving it out also
#: made it a *simulator* key, which is worse than untidy -- a backend CONFIG_CLASS forbids
#: extras, so every roqsim campaign was rejected the moment the field existed.
#:
#: ``calibration`` belongs here for the same reason as the ``resources`` it shapes: it says
#: how a measurement becomes that container's allocation, so it has to travel with the block
#: carrying the allocation, and a folded container would otherwise keep a ceiling whose
#: sizing rule was left behind.
_CONTAINER_KEYS = ("image", "command", "resources", "calibration", "system_packages",
                   "python_packages", "ros_packages", "provenance")

#: Keys of the ``simulation`` block that belong to RoboVAST, not to the backend. A
#: backend's CONFIG_CLASS forbids extras, so offering it these would reject every
#: campaign that set one.
_ROBOVAST_KEYS = frozenset({"backend", *_CONTAINER_KEYS})

__all__ = [
    "CONFIG_MOUNT",
    "SHAPE_ROS",
    "SHAPE_STEPPED",
    "SIMULATOR_GROUP",
    "SIM_CONFIG_FILE",
    "SIM_OVERRIDES_MOUNT",
    "SCENARIO_CONTAINER",
    "SIMULATION_CONTAINER",
    "SUT_CONTAINER",
    "SimulatorBackend",
    "TAP_CSV",
    "apply_backend",
    "backend_name",
    "backend_own_keys",
    "campaign_sim_block",
    "checked_streams",
    "declares_on_demand_streams",
    "flatten_sim_block",
    "fold_stepped_simulation",
    "ground_truth_source",
    "merge_sim_block",
    "resolve_backend",
    "resolve_sim_path",
    "ros_tap_command",
    "shape_for",
    "sim_job_overlay",
    "sim_on_demand_streams",
    "sim_rebuild_bag",
    "tap_command",
]
