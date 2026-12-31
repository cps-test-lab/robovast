#!/usr/bin/env python3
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

"""Collect-all validation for ``.vast`` project files.

The normal load/generate path is fail-fast — it raises on the first problem, and a
YAML error can take the process with it. That is hostile to a program (e.g. the MCP
server) that validates configs an LLM produced: the LLM sees one error at a time, or
the server dies.

``validate_project_file`` runs the same pipeline as a *linter*: it accumulates
**every** problem it can find in one pass, each tagged with a stage, the config
block it belongs to, and the offending field — so a caller gets the full list at
once and can fix a ``.vast`` in far fewer iterations. It reuses the existing
validation helpers rather than duplicating their logic.

It also resolves and interface-checks the ``.vast``'s plugin references — the
variation types, the ``results_processing``/``search`` postprocessing commands,
and the search ``strategy`` and ``extract.plugin`` — whether they are installed
entry-point names or local ``./path.py:Class`` file refs. Those non-variation
plugins are otherwise only resolved when a campaign runs, so a broken local
plugin would surface as a cryptic error in the campaign log; here it is caught up front.
This function is the shared core behind both the ``validate_config`` MCP tool
and the ``vast configuration validate`` CLI command.
"""

import functools
import inspect
import logging
import os
import re
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

import yaml
from pydantic import ValidationError

from robovast.common import yaml_strict
from robovast.common.config_extends import resolve_extends
from robovast.common.config_presets import expand_configuration_presets
from robovast.common.config import PINNED_REF
from robovast.common.config_channels import SCENARIO, channel
from robovast.common.containers import ros_repo_name
from robovast.common.execution import planned_job_count, planned_pod_statements

logger = logging.getLogger(__name__)

#: Logger whose WARNING records are surfaced in the validation result. Config
#: generation emits non-fatal advisories here (e.g. an ``execution.run_files``
#: pattern that matched nothing) that a caller such as the MCP server would
#: otherwise never see.
_GENERATION_LOGGER = "robovast.common.config_generation"


class _WarningCollector(logging.Handler):
    """Log handler that records the formatted message of every WARNING+ record."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        if record.levelno >= logging.WARNING:
            self.messages.append(record.getMessage())


@contextmanager
def _collect_warnings(logger_name):
    """Yield a list that collects WARNING+ messages logged under ``logger_name``.

    A handler is attached for the duration so the warnings are captured even
    though the underlying logger's own handlers/level are left untouched (they
    still emit to the console as before).
    """
    target = logging.getLogger(logger_name)
    handler = _WarningCollector()
    target.addHandler(handler)
    try:
        yield handler.messages
    finally:
        target.removeHandler(handler)


def _build_context_advisories(config_path):
    """Advise when the build context this project would stage is unexpectedly large.

    An **advisory**, never an error: a project may legitimately be large, and this cannot
    tell the difference. But the context is copied, uploaded and mirrored back down once
    per built container on *every* build, and nothing in BuildKit's output names it — so a
    project that grew one by accident just gets slow builds with no reason given. Reported
    here because a pre-flight check is the one place the cost is still avoidable: after
    this, the next thing that happens is the compute.

    Cheap by construction -- ``stat`` only, and the ignored names (and campaign outputs,
    which are the usual cause) are skipped before anything is measured.
    """
    from robovast.common.build_context import BUILD_CONTEXT_IGNORE, campaign_outputs_in

    # Same threshold the staging path warns at, imported lazily so core does not depend
    # on the cluster package.
    warn_bytes = 50 * 1024 * 1024
    root = Path(config_path).parent
    try:
        campaigns = set(campaign_outputs_in(root))
    except OSError:
        return []
    sizes = {}
    total = 0
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in BUILD_CONTEXT_IGNORE for part in rel.parts):
            continue
        if any(parent in campaigns for parent in (rel, *rel.parents)):
            continue
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError:
            continue
        total += size
        sizes[rel.parts[0]] = sizes.get(rel.parts[0], 0) + size
    if total < warn_bytes:
        return []
    biggest = ", ".join(
        f"{name} ({size / 1e6:.0f} MB)"
        for size, name in sorted(((v, k) for k, v in sizes.items()), reverse=True)[:3])
    return [_problem(
        "build-context",
        f"This project would stage a {total / 1e6:.0f} MB build context, copied and "
        f"transferred once per built container on every build. The largest entries are: "
        f"{biggest}. Campaign outputs and the standard ignored names are already "
        f"excluded, so anything left is going into the image build on purpose or by "
        f"accident -- if by accident, move it out of the project directory.",
        severity="advice")]


def _resource_advisories(config_path):
    """Advise when a container declares ``resources.cpu`` and no ``resources.memory``.

    An **advisory**, never an error: a campaign may legitimately leave memory
    unconstrained, and this cannot tell an intentional choice from an oversight. What it
    can see is the *asymmetry* -- a file that sized the CPU and not the memory reads as one
    where the sizing was done, and it is the half that is missing which bites.

    Two concrete consequences, and neither announces itself. ``AVAILABLE_MEM`` comes from
    the downward API's ``limits.memory``, so with no limit the run is told it has the whole
    node's memory as its budget. And the pod's ``/dev/shm`` is a memory-backed ``emptyDir``
    shared by every container of the run; with no limits to size it from, it too is sized
    from the node. A container that overruns shared memory dies of SIGBUS -- ``exit 135``,
    not ``OOMKilled`` -- so the death arrives with no reason attached to it at all.

    Deliberately NOT triggered when neither is declared: that is the unconstrained default
    a quick local run legitimately uses, and warning about it would be noise on every
    example in the repository.
    """
    raw, problem = _safe_load(config_path)
    if problem or not isinstance(raw, dict):
        return []
    containers = ((raw.get("execution") or {}).get("containers") or {})
    if not isinstance(containers, dict):
        return []
    bare = []
    for name, block in containers.items():
        if not isinstance(block, dict):
            continue
        resources = block.get("resources")
        if not isinstance(resources, dict):
            continue
        if resources.get("cpu") is not None and resources.get("memory") is None:
            bare.append(name)
    if not bare:
        return []
    named = ", ".join(f"execution.containers.{n}" for n in sorted(bare))
    return [_problem(
        "resources",
        f"{named} declare resources.cpu but no resources.memory. Without a memory limit "
        "the run's AVAILABLE_MEM (downward API limits.memory) reports the NODE's memory "
        "as its budget, so a process sizing itself from it will size itself to the node. "
        "Declare resources.memory for every container that declares resources.cpu. "
        "get_campaign_summary on a comparable finished campaign reports what it used.",
        severity="advice")]


def _calibration_role_advisories(config_path):
    """Advise when a calibrated campaign has containers not named after a role.

    A role comes from the container's NAME -- ``scenario``, ``simulation``, ``sut`` -- and
    cannot be declared. Under ``execution.sizing: calibrated`` a container named anything
    else takes the ad-hoc bootstrap rather than its role's, and is sized on its SUSTAINED
    use rather than its peak once measured.

    An **advisory**, not an error: an ad-hoc container is a legitimate thing to have, and
    for one that is genuinely auxiliary both defaults are right. It matters when the
    container is the system under test under another name, because the peak rule exists so
    the thing under test never throttles mid-plan -- and that failure is quiet, looking like
    the stack rather than the allocation.

    Only reported for a campaign that would be calibrated. With a declared figure the name
    decides nothing, which is why this is silent for every ``.vast`` written so far.
    """
    raw, problem = _safe_load(config_path)
    if problem or not isinstance(raw, dict):
        return []
    execution = raw.get("execution") or {}
    containers = execution.get("containers") or {}
    if not isinstance(containers, dict) or not containers:
        return []
    declares = any(
        isinstance(b, dict) and isinstance(b.get("resources"), dict)
        and any(b["resources"].get(k) is not None
                for k in ("cpu", "cpu_limit", "memory", "memory_limit"))
        for b in containers.values())
    sizing = execution.get("sizing") or ("fixed" if declares else "calibrated")
    if sizing != "calibrated":
        return []
    roles = ("scenario", "simulation", "sut")
    adhoc = sorted(n for n in containers if n not in roles)
    if not adhoc:
        return []
    named = ", ".join(f"execution.containers.{n}" for n in adhoc)
    return [_problem(
        "resources",
        f"{named} {'is' if len(adhoc) == 1 else 'are'} not named after a role "
        f"({'/'.join(roles)}), and execution.sizing is calibrated -- so each takes the "
        "ad-hoc bootstrap and is sized on its sustained use rather than its peak. If one of "
        "them is the system under test, rename it to 'sut': the peak rule exists so the "
        "thing under test never throttles mid-plan, and it keys on the name. The name is "
        "also what a scenario's remote(\"ipc:///ipc/<name>\") and exec_in_container use, so "
        "rename those with it.",
        field="execution.containers", severity="advice")]


def _liveness_advisories(config_path):
    """Advise when the project declares no ``execution.timeout``.

    An **advisory**, never an error: a campaign runs perfectly well without one. What it
    cannot do is be *judged*. ``stalled`` is asserted only against a declared per-run
    budget (see :func:`~robovast.common.config.declared_job_seconds`), so with none
    the verdict is ``null`` forever -- a wedged run and a slow one stay the same picture,
    and ``vast campaign wait`` never ends as ``STALLED``.

    Said here rather than shown in a reader, because a reader can only repeat it on every
    poll for the life of the campaign, and by then the fix costs a re-run. Here it costs a
    line in the file, before any compute.
    """
    raw, problem = _safe_load(config_path)
    if problem or not isinstance(raw, dict):
        return []
    if (raw.get("execution") or {}).get("timeout"):
        return []
    return [_problem(
        "liveness",
        "execution.timeout is not declared, so a wedged run is never reported: stalled "
        "stays null and `vast campaign wait` cannot end on it. The enforcement backstop is "
        "deliberately not used to judge -- it would call a dead run healthy for an hour. "
        "Set execution.timeout to the longest a single run should legitimately take; "
        "get_campaign_summary on a comparable finished campaign reports what its runs "
        "took.",
        field="execution.timeout", severity="advice")]


def _problem(stage, message, config=None, field=None, severity="error"):
    """Build one structured problem entry.

    ``severity`` defaults to ``error`` because that is what a check reports when it
    reports anything; an advisory has to say so (``advice``), and so does a check that
    could not run (``unchecked``). See ``ValidationProblem``: the three are acted on
    differently, and only ``advice`` leaves ``valid`` true.
    """
    return {"stage": stage, "config": config, "field": field, "message": message,
            "severity": severity}


def _safe_load(config_path):
    """Parse the first YAML document of a ``.vast`` file. Returns ``(raw, problem)``.

    Never raises for content problems — a parse/read error is returned as a
    structured problem so the caller can report it instead of crashing.
    """
    if not config_path or not os.path.exists(config_path):
        return None, _problem("file", f"Config file not found: {config_path}")
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            documents = yaml_strict.load_all(f, path=config_path)
    except yaml_strict.DuplicateKeyError as e:
        return None, _problem("parse", str(e))
    except yaml.YAMLError as e:
        return None, _problem("parse", f"YAML parse error: {e}")
    except OSError as e:
        return None, _problem("file", f"Could not read {config_path}: {e}")
    if not documents or documents[0] is None:
        return None, _problem("parse", "No documents found in the .vast file.")
    if not isinstance(documents[0], dict):
        return None, _problem("parse", "Top-level .vast content is not a mapping.")
    # Validation reports on the campaign that would run, which is the composed one. Reporting
    # on the unresolved file would clear a campaign whose base contradicts it, and flag one
    # whose base supplies what looks missing here.
    try:
        raw = resolve_extends(documents[0], config_path)
    except ValueError as e:
        return None, _problem("extends", str(e))
    try:
        return expand_configuration_presets(raw), None
    except ValueError as e:
        return None, _problem("presets", str(e))


def _config_name_from_loc(raw, loc):
    """Best-effort: map a pydantic error location to a configuration block name."""
    if len(loc) >= 2 and loc[0] == "configuration" and isinstance(loc[1], int):
        blocks = raw.get("configuration") or []
        if isinstance(blocks, list) and 0 <= loc[1] < len(blocks):
            block = blocks[loc[1]]
            if isinstance(block, dict):
                return block.get("name", f"configuration[{loc[1]}]")
        return f"configuration[{loc[1]}]"
    return None


def _scenario_clock_problems(raw, vast_dir):
    """Which clock the scenario runs on must be decidable before any compute is spent.

    The same rule the run applies (:func:`~robovast.common.simulators.scenario_use_sim_time`),
    asked here so a ROS campaign whose simulator cannot say whether it publishes ``/clock``
    is refused at validation rather than at its first job.
    """
    from robovast.common.simulators import (  # pylint: disable=import-outside-toplevel
        apply_backend, scenario_use_sim_time)
    execution = raw.get("execution") or {}
    if not isinstance(execution, dict):
        return []
    try:
        applied = apply_backend(dict(execution), vast_dir)
    except Exception:  # noqa: BLE001 - an unresolvable backend is reported by the schema
        return []
    try:
        scenario_use_sim_time(applied)
    except ValueError as exc:
        return [_problem("execution", str(exc), field="execution.use_sim_time")]
    return []


def _schema_problems(raw):
    """Run the pydantic schema and return structured field problems (collect-all)."""
    from robovast.common.config import ConfigV1  # pylint: disable=import-outside-toplevel

    from robovast.common.migrations import (  # pylint: disable=import-outside-toplevel
        BASELINE_CONFIG_VERSION, SUPPORTED_CONFIG_VERSION)

    problems = []
    version = raw.get("version")
    if isinstance(version, int) and BASELINE_CONFIG_VERSION <= version < SUPPORTED_CONFIG_VERSION:
        # Name the one-command fix, then explain the restructuring. This is the collect-all
        # validator -- the surface an agent or the web editor hits first -- so the actionable
        # line has to come before the wall of detail.
        from robovast.common.config import _V1_MIGRATION  # pylint: disable=import-outside-toplevel
        problems.append(_problem(
            "version",
            f"config version {version} is not the current version "
            f"({SUPPORTED_CONFIG_VERSION}). Upgrade it with 'vast configuration upgrade'. "
            f"An archived campaign is migrated automatically when read, so this applies "
            f"only to a file being authored.\n\n" + _V1_MIGRATION,
            field="version"))
    elif version != SUPPORTED_CONFIG_VERSION:
        problems.append(_problem(
            "version",
            f"Unsupported config version: {version!r} (expected {SUPPORTED_CONFIG_VERSION}).",
            field="version"))
    try:
        ConfigV1(**raw)
    except ValidationError as e:
        # Pydantic collects field errors AND @model_validator errors in one pass.
        for err in e.errors():
            loc = err.get("loc", ())
            problems.append(_problem(
                "schema",
                err.get("msg", "invalid value"),
                config=_config_name_from_loc(raw, loc),
                field=".".join(str(part) for part in loc) or None))
    except Exception as e:  # noqa: BLE001 - non-pydantic construction error
        problems.append(_problem("schema", str(e)))
    return problems


def _migration_marker_problems(raw):
    """One problem per unresolved migration marker.

    Reported individually rather than as a single "this file is a work order", because each marker
    is a separate decision somebody has to make and they are usually in different places. A count
    would make them go looking.
    """
    from robovast.common.migrations import \
        find_migration_markers  # pylint: disable=import-outside-toplevel

    return [_problem("migration", f"unresolved migration marker: {reason}", field=where)
            for where, reason in find_migration_markers(raw)]


def _unresolvable_image_problems(raw):
    """Refuse a container a launch could not find an image for.

    The schema deliberately lets a known role omit ``image``, which is right for ``scenario`` and
    for ``simulation`` behind a backend -- but a launch resolves the framework fallback for the
    *main* container only, so ``sut`` without one validated and then failed at launch. Sharing the
    launch's own rule is what stops the two disagreeing; the alternative, a fallback for every
    role, would run something nobody named as the system under test.
    """
    from robovast.common.containers import \
        containers_without_a_resolvable_image  # pylint: disable=import-outside-toplevel

    try:
        unresolvable = containers_without_a_resolvable_image(raw.get("execution") or {})
    except Exception:  # noqa: BLE001 - a malformed execution block is another check's problem
        return []
    return [_problem("image", why, config=name, field=f"execution.containers.{name}.image")
            for name, why in unresolvable]


def _image_provenance_problems(raw):
    """Refuse a container whose image nobody could later identify.

    Reported here, in the collect-all validator, so an author learns it beside every other problem
    and before any compute is spent -- rather than at launch, or worse, a year later when someone
    tries to re-run the campaign and the image is a name with no meaning.

    Deliberately *not* a pydantic validator on the model: that would run on every load, including
    reading an ARCHIVED campaign, and would make exactly the historic campaigns this must keep
    readable unreadable instead. The rule is a property of **authoring**, so it lives on the
    authoring path.
    """
    from robovast.common.execution import \
        opaque_image_containers  # pylint: disable=import-outside-toplevel

    return [_problem("image-provenance", why, config=name,
                     field=f"execution.containers.{name}.provenance")
            for name, why in opaque_image_containers(raw.get("execution") or {})]


def _scenario_file_problems(raw, vast_dir):
    """Validate ``execution.scenario_file``. Returns ``(problems, abs_scenario_file)``."""
    from robovast.common.config_generation import \
        _validate_relative_path  # pylint: disable=import-outside-toplevel

    problems = []
    execution = raw.get("execution") or {}
    name = execution.get("scenario_file") if isinstance(execution, dict) else None
    if not name:
        problems.append(_problem(
            "scenario_file",
            "No scenario_file specified. Add 'scenario_file' to the execution section.",
            field="execution.scenario_file"))
        return problems, None
    try:
        _validate_relative_path(name, "execution.scenario_file")
    except ValueError as e:
        problems.append(_problem("scenario_file", str(e), field="execution.scenario_file"))
        return problems, None
    scenario_file = os.path.join(vast_dir, name)
    if not os.path.exists(scenario_file):
        problems.append(_problem(
            "scenario_file", f"Scenario file does not exist: {scenario_file}",
            field="execution.scenario_file"))
        return problems, None
    return problems, scenario_file


#: Where a run-view panel lives in the config, as the reader sees it. Used to build the
#: ``field`` of every panel problem, so a report points at the key the author actually wrote.
RUN_VIEW_PANELS = "visualization.results.run_view.panels"

#: ...and where an Explorer notebook lives, for the same reason.
EXPLORER_NOTEBOOKS = "visualization.results.explorer.notebooks"


def _run_view_panels(raw):
    """The raw ``visualization.results.run_view.panels`` list, or ``[]``.

    Every panel check walks the same path, and inlining it in each is one copy per check of
    a key that can be renamed.
    """
    from robovast.common.config import \
        visualization_block  # pylint: disable=import-outside-toplevel
    panels = visualization_block(raw, "results", "run_view", "panels")
    return panels if isinstance(panels, list) else []


def _panel_entry(entry):
    """Extract ``(type, fields)`` from a raw run-view panels entry, accepting the
    key-as-type shorthand (``- costmap: {...}`` / bare ``- playback``) as well as the
    flattened ``{type, ...}`` form. Returns ``(None, {})`` for an unrecognized shape."""
    if isinstance(entry, str):
        return entry, {}
    if isinstance(entry, dict):
        if "type" in entry:
            return entry.get("type"), entry
        if len(entry) == 1:
            (ptype, props), = entry.items()
            return ptype, (props or {})
    return None, {}


def _generator_problems(raw, vast_dir):
    """Validate ``execution.generate``: entry shape, ``out``, and generator resolution.

    Resolution is checked here rather than left to composition because the failure it
    catches — a generator that is not installed *in the process that composes* — is
    otherwise discovered after the user has already committed to a run. A name a declared
    ``plugins:`` spec may provide is reported as :func:`_resolution_problems` says.
    """
    from robovast.common.input_generation import (  # pylint: disable=import-outside-toplevel
        INPUT_GENERATORS_GROUP, load_input_generators, parse_generate_entry,
        resolve_input_generator, resolve_out_dir)

    problems = []
    entries = ((raw.get("execution") or {}).get("generate")) or []
    if not isinstance(entries, list):
        return [_problem("generate", "execution.generate must be a list of generator "
                                     "entries", field="execution.generate")]
    plugins = load_input_generators()
    claimed = {}
    for i, entry in enumerate(entries):
        field = f"execution.generate[{i}]"
        try:
            name, params = parse_generate_entry(entry, i)
        except Exception as e:  # noqa: BLE001 - reported as a validation problem
            problems.append(_problem("generate", str(e), field=field))
            continue
        try:
            resolve_out_dir(params.get("out"), vast_dir, f"{field}.{name}")
        except Exception as e:  # noqa: BLE001
            problems.append(_problem("generate", str(e), field=f"{field}.out"))
            continue
        out = params.get("out")
        if out in claimed:
            problems.append(_problem(
                "generate",
                f"out {out!r} is already written by execution.generate[{claimed[out]}]; "
                f"two generators cannot share an output directory.",
                field=f"{field}.out"))
            continue
        claimed[out] = i
        try:
            resolve_input_generator(name, vast_dir, plugins)
        except Exception as e:  # noqa: BLE001
            problems.extend(_resolution_problems(
                "generate", "Input generator", name, INPUT_GENERATORS_GROUP, e, vast_dir,
                raw.get("plugins") or (), field=f"{field}.{name}"))
        _warn_escaping_inputs(params.get("inputs"), vast_dir, f"{field}.{name}")
    return problems


def _warn_escaping_inputs(inputs, vast_dir, field):
    """Advise when a declared input lives outside the project directory.

    An advisory, not a problem: composing from the project tree in place, such a path
    resolves fine, and a campaign deliberately reading a sibling checkout is a legitimate
    arrangement. But only the project directory is copied into a service workspace, so the
    same ``.vast`` started from a workspace (as the service does) composes against a
    path that is not there — a difference invisible until then, and one that then reads
    as a service fault rather than a config one.
    """
    vast_dir = os.path.abspath(vast_dir)
    for path in inputs or []:
        if not isinstance(path, str):
            continue
        resolved = os.path.abspath(os.path.join(vast_dir, path))
        if os.path.commonpath([resolved, vast_dir]) == vast_dir:
            continue
        logger.warning(
            "%s: input %r resolves outside the project directory (%s). It composes from "
            "this tree in place, but only the project directory is copied into a service "
            "workspace, so started from one (as the service does) this generator "
            "would not find it.", field, path, resolved)


def _generated_out_dirs(raw):
    """The ``out`` directories ``execution.generate`` declares (normalised, no slash)."""
    outs = []
    for entry in ((raw.get("execution") or {}).get("generate")) or []:
        params = entry.get(next(iter(entry))) if isinstance(entry, dict) and len(entry) == 1 else None
        out = (params or {}).get("out") if isinstance(params, dict) else None
        if isinstance(out, str) and out:
            outs.append(out.strip("/"))
    return outs


def _scene_descriptor_problems(raw, vast_dir):
    """A campaign-scope ``scene3d`` descriptor must be produced by *something*.

    This is the check whose absence was the original bug: the descriptor was built by a
    side script and delivered through a ``run_files`` glob, so forgetting the script left
    a campaign that ran, passed, and only 404'd in the browser afterwards. Nothing in the
    campaign declared the dependency, so nothing could complain.

    Only campaign-scope paths under ``_config/`` are checkable here — a ``scope: run``
    descriptor is written by the simulation at run time and cannot exist yet.
    """
    from robovast.common.config_generation import \
        matches_patterns  # pylint: disable=import-outside-toplevel

    problems = []
    patterns = ((raw.get("execution") or {}).get("run_files")) or []
    generated = _generated_out_dirs(raw)
    for i, entry in enumerate(_run_view_panels(raw)):
        ptype, props = _panel_entry(entry)
        if ptype != "scene3d" or not isinstance(props, dict):
            continue
        scene = props.get("scene")
        if not isinstance(scene, dict):
            continue
        path = scene.get("path")
        if not isinstance(path, str) or str(scene.get("scope", "run")) != "campaign":
            continue
        if not path.startswith("_config/"):
            continue
        # Campaign-relative '_config/<rel>' addresses the same '<rel>' that run_files
        # and generators write, relative to the .vast.
        rel = path[len("_config/"):]
        field = f"{RUN_VIEW_PANELS}[{i}].scene.path"
        if any(rel == out or rel.startswith(out + "/") for out in generated):
            continue
        abs_path = os.path.join(vast_dir, rel)
        if os.path.isfile(abs_path) and matches_patterns(abs_path, patterns, vast_dir):
            continue
        problems.append(_problem(
            "panel",
            f"{path!r} is not produced by anything in this campaign — no "
            f"execution.run_files pattern matches it and no execution.generate entry "
            f"writes it. The panel would 404 at view time. Add a generator that builds "
            f"the descriptor, or a run_files pattern covering an existing one.",
            field=field))
    return problems


def _scene_replay(raw):
    """``(backend name, capabilities)`` of the configured simulator for a 3D replay.

    ``capabilities`` is ``{"records": <records_scene_state>, "exports": <has a scene_export>}``,
    or ``None`` when there is no backend or it does not resolve -- a campaign with no backend is
    not second-guessed, and an unresolvable one is reported by the schema.
    """
    from robovast.common.simulators import backend_name  # pylint: disable=import-outside-toplevel
    from robovast.common.simulators import resolve_backend
    execution = raw.get("execution") or {}
    name = backend_name(execution)
    if not name:
        return name, None
    try:
        backend = resolve_backend(name)
        cfg = (execution.get("containers") or {}).get("simulation") or {}
        return name, {
            "records": bool(backend.records_scene_state(cfg, execution)),
            "exports": backend.scene_export(cfg, execution, world="", max_tex_dim=0,
                                            overrides={}) is not None,
        }
    except Exception:  # noqa: BLE001 - an unresolvable backend is reported by the schema
        return name, None


def _scene3d_problems(raw):
    """A ``scene3d`` panel replays the simulator's **recorded state**, so the runs have to record it.

    Nothing else in the campaign declares that dependency, so without this check a campaign
    runs, passes, and shows a motionless world whenever someone finally opens it. The
    recording is written per run at simulation time, so unlike a campaign-scope descriptor it
    cannot be looked for on disk -- what *can* be established is whether the configured
    simulator records one at all, which is the mistake actually made.

    Asked of the **backend**, not inferred from the campaign's wheel names. Pattern-matching
    ``roqsim`` in the simulation ref and the installed packages finds nothing at all in the
    shape where the simulator runs from its own image and the campaign installs no simulator
    packages whatsoever.

    A campaign with no backend is not second-guessed: nothing here could tell where its
    recording would come from.
    """
    panels = [(i, entry) for i, entry in enumerate(_run_view_panels(raw))
              if _panel_entry(entry)[0] == "scene3d"]
    if not panels:
        return []
    name, replay = _scene_replay(raw)
    if replay is None or replay["records"]:
        return []

    return [_problem(
        "panel",
        f"the scene3d panel replays the simulator's recorded state, and the '{name}' "
        f"simulator records none. The campaign would run and pass, and the 3D view would show "
        f"a world that never moves.",
        field=f"{RUN_VIEW_PANELS}[{i}]") for i, _entry in panels]


def _camera_panel_problems(raw):
    """A ``camera`` panel plays a video some step has to *produce*.

    Same failure mode as the ``scene3d`` check above, one layer down: nothing else in the
    campaign says the panel needs a video, so without this the campaign runs, passes, and
    shows "this run registered no video" to whoever finally opens it — after the compute is
    spent.

    Only the ``recorded`` kind (the default) plays such a video; the other kinds read frames,
    renders or the scene, and :func:`_scene_camera_panel_problems` checks the scene kind.

    Only the ``videos``-table path is checked. A panel naming ``source.path`` points at a
    file it takes responsibility for (the escape hatch for a video no producer registered),
    and second-guessing that would reject the one case the hatch exists for.

    Deliberately shallow: this asks whether *a* video producer is declared, not whether it
    names the right topic. Which topics a scenario records is in the ``.osc``, which is not
    parsed here — and a wrong topic fails the ``videos`` table when it is built, naming the
    topic that gave no frame.
    """
    from robovast.results_processing.campaign_tables import \
        VIDEO_PRODUCER_COMMANDS  # pylint: disable=import-outside-toplevel

    problems = []
    panels = [(i, props) for i, entry in enumerate(_run_view_panels(raw))
              for ptype, props in [_panel_entry(entry)]
              if ptype == "camera" and _camera_kind(props) == "recorded"]
    if not panels:
        return problems

    entries = ((raw.get("results_processing") or {}).get("postprocessing") or [])
    declared = {c if isinstance(c, str) else next(iter(c), None)
                for c in entries if isinstance(c, (str, dict))}
    if VIDEO_PRODUCER_COMMANDS & declared:
        return problems

    return [_problem(
        "panel",
        "a camera panel plays a video listed in the `videos` table, but this campaign "
        "declares no step that produces one. Add `rosbags_to_webm` (naming the image topic "
        "the scenario records) to results_processing.postprocessing, or point the panel at a "
        "file directly with `source: {path: ..., t0: ...}`.",
        field=f"{RUN_VIEW_PANELS}[{i}]")
        for i, props in panels if not ((props or {}).get("source") or {}).get("path")]


def _camera_kind(props):
    """A camera panel's ``kind`` as the panel resolves it: its ``kind``; else ``scene`` when it
    names a ``camera`` or a ``view``, and ``recorded`` otherwise. ``render`` is never inferred."""
    if not isinstance(props, dict):
        return "recorded"
    if props.get("kind"):
        return str(props["kind"])
    return "scene" if "camera" in props or "view" in props else "recorded"


#: The keys a ``scene`` camera panel's free ``view`` takes (the panel's ``parseFreeView``).
FREE_VIEW_KEYS = ("position", "look_at", "fov", "attach", "up", "near", "far", "width",
                  "height", "aspect")


def _is_vec3(value):
    return (isinstance(value, list) and len(value) == 3
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value))


def _scene_look_problems(props):
    """What is wrong with a ``scene`` panel's ``camera``/``view``, as ``(field, message)``."""
    if "camera" in props and "view" in props:
        return [("", "give `camera` (a camera the scene places) or `view`, not both")]
    if "view" not in props:
        camera = props.get("camera")
        if isinstance(camera, str) and camera:
            return []
        return [("camera", "a camera panel with kind: scene needs a `camera` (the name of a "
                           "camera the scene places) or a `view` (position and look_at)")]
    view = props["view"]
    if not isinstance(view, dict):
        return [("view", "a free view is a mapping with position and look_at")]
    found = []
    unknown = sorted(set(view) - set(FREE_VIEW_KEYS))
    if unknown:
        found.append(("view", f"unknown {', '.join(unknown)}; a free view takes "
                              f"{', '.join(FREE_VIEW_KEYS)} (azimuth/elevation/distance/lookat "
                              f"are the server render's view, which needs kind: render)"))
    for key in ("position", "look_at"):
        if not _is_vec3(view.get(key)):
            found.append((f"view.{key}", f"{key} must be [x, y, z] in metres"))
    if "up" in view and not _is_vec3(view["up"]):
        found.append(("view.up", "up must be [x, y, z]"))
    fov = view.get("fov", 60)
    if not (isinstance(fov, (int, float)) and 0 < fov < 180):
        found.append(("view.fov", "fov is a vertical field of view in degrees, in (0, 180)"))
    if "attach" in view and not (isinstance(view["attach"], str) and view["attach"]):
        found.append(("view.attach", "attach names a body of the scene"))
    return found


def _scene_camera_panel_problems(raw):
    """A ``scene`` camera panel renders the 3D scene through a camera the scene places or a
    free view the panel places.

    It needs what a ``scene3d`` panel needs -- runs that record the simulator state, and a
    simulator whose scene export the geometry comes from -- plus a well-formed ``camera`` or
    ``view``. Which cameras and bodies a world has is only known once its scene is exported,
    on first view, so a name the scene lacks is reported by the panel, with the names it has.
    """
    panels = [(i, props) for i, entry in enumerate(_run_view_panels(raw))
              for ptype, props in [_panel_entry(entry)]
              if ptype == "camera" and _camera_kind(props) == "scene"]
    if not panels:
        return []
    problems = [_problem("panel", message,
                         field=f"{RUN_VIEW_PANELS}[{i}]" + (f".{where}" if where else ""))
                for i, props in panels
                for where, message in _scene_look_problems(props if isinstance(props, dict)
                                                            else {})]
    name, replay = _scene_replay(raw)
    if replay is None:
        return problems
    missing = [what for what, ok in (
        ("records no scene state to move the camera with", replay["records"]),
        ("exports no scene for it to render", replay["exports"])) if not ok]
    if missing:
        problems.extend(_problem(
            "panel",
            f"a camera panel with kind: scene renders the run's 3D scene in the browser, "
            f"and the '{name}' simulator {' and '.join(missing)}. Use kind: recorded or "
            f"kind: topic for a camera this simulator records.",
            field=f"{RUN_VIEW_PANELS}[{i}]") for i, _props in panels)
    return problems


#: What a scenario writes when it starts a bag recorder of its own. Matched on the text of
#: the ``.osc`` rather than its parse tree: the action is reached through its name, and a
#: name with a call paren is what appears at a use site and nowhere else.
_SCENARIO_RECORDER_CALL = "bag_record("


def named_recorded_topics(raw):
    """Every topic the campaign's results side expects the run's bag to hold, with where.

    The decoder entries name theirs under ``topic`` / ``topics``; a camera panel names the
    one it plays under ``topic``. Both are read shallowly and only as written: an entry that
    names no topic (``rosbags_tf_to_csv``) relies on the recording's own defaults, which
    this cannot check and does not pretend to.
    """
    named = []
    entries = ((raw.get("results_processing") or {}).get("postprocessing") or [])
    for i, entry in enumerate(entries if isinstance(entries, list) else []):
        if not (isinstance(entry, dict) and len(entry) == 1):
            continue
        name, props = next(iter(entry.items()))
        if not (str(name).startswith("rosbags_") and isinstance(props, dict)):
            continue
        field = f"results_processing.postprocessing[{i}]"
        if isinstance(props.get("topic"), str):
            named.append((props["topic"], f"{field}.topic"))
        if isinstance(props.get("topics"), list):
            named.extend((t, f"{field}.topics") for t in props["topics"] if isinstance(t, str))
    for i, entry in enumerate(_run_view_panels(raw)):
        ptype, props = _panel_entry(entry)
        if ptype == "camera" and isinstance(props, dict) and isinstance(props.get("topic"), str):
            named.append((props["topic"], f"{RUN_VIEW_PANELS}[{i}].topic"))
    return named


def topic_is_recorded(topic, topics, exclude):
    """Whether ``ros2 bag record`` with these arguments captures *topic*.

    A ``topics`` entry starting with ``^`` is a regex passed to ``-e``, which rosbag2 matches
    by search; any other entry is a name passed to ``--topics``. An exclude wins, as it does
    in rosbag2. A regex that does not compile is treated as matching nothing rather than
    raised here: the schema check has already reported the block, and this check reports
    the topic.
    """
    def _search(pattern):
        try:
            return re.search(pattern, topic) is not None
        except re.error:
            return False
    if any(_search(p) for p in exclude):
        return False
    if topics == "all":
        return True
    return any(_search(t) if t.startswith("^") else t == topic for t in topics)


def _recording_problems(raw, scenario_file):
    """The ``execution.recording`` block against the rest of the campaign.

    Each of these is a campaign that runs and passes, and then has not recorded what its
    results side reads -- found after the compute is spent, in a table that is empty or a
    panel with nothing to play. So each is refused here, before any of that:

    * ``execution.recording.roqsim`` on a campaign whose simulator is not roqsim: the knobs
      would be set for a process that never reads them;
    * a topic a decoder entry or a camera panel names that ``execution.recording.ros2.topics``
      does not capture, by name, by regex, or because an exclude removes it;
    * a scenario that starts a bag recorder of its own: RoboVAST records the run's bag at
      ``<run>/rosbag2``, and a second recorder would write the same directory.

    The world's entity roster is deliberately not checked against
    ``execution.recording.roqsim.tracks``:
    only the simulator knows it, and roqsim refuses a pattern naming nothing at run start.
    """
    problems = []
    execution = raw.get("execution") if isinstance(raw.get("execution"), dict) else {}
    recording = execution.get("recording")
    if isinstance(recording, dict):
        if recording.get("roqsim") is not None:
            from robovast.common.simulators import \
                backend_name  # pylint: disable=import-outside-toplevel
            backend = backend_name(execution)
            if backend != "roqsim":
                have = f"'{backend}'" if backend else "no simulator backend"
                problems.append(_problem(
                    "recording",
                    f"execution.recording.roqsim configures the roqsim simulator's recording, but this "
                    f"campaign declares {have} (execution.containers.simulation.backend). "
                    "Remove the block, or declare backend: roqsim.",
                    field="execution.recording.roqsim"))
        ros2 = recording.get("ros2") if isinstance(recording.get("ros2"), dict) else {}
        topics = ros2.get("topics", "all")
        exclude = [e for e in (ros2.get("exclude") or []) if isinstance(e, str)]
        if topics == "all" or (isinstance(topics, list)
                               and all(isinstance(t, str) for t in topics)):
            for topic, field in named_recorded_topics(raw):
                if not topic_is_recorded(topic, topics, exclude):
                    problems.append(_problem(
                        "recording",
                        f"{field} names topic '{topic}', which execution.recording.ros2 "
                        "does not record: it is neither listed in topics, matched by a regex there, "
                        "nor spared by exclude. The table or video built from it would be "
                        "empty. Add the topic to execution.recording.ros2.topics, or drop the entry.",
                        field=field))

    if scenario_file:
        try:
            with open(scenario_file, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            text = ""
        if _SCENARIO_RECORDER_CALL in text:
            problems.append(_problem(
                "recording",
                f"{os.path.basename(scenario_file)} calls bag_record(...), but RoboVAST "
                "records the run's bag itself at <run>/rosbag2, from before the scenario "
                "starts until it ends. Both would write the same directory. Remove the "
                "action; what the bag holds is the .vast's execution.recording block to say "
                "(use_sim_time included).",
                field="execution.scenario_file"))
    return problems


def _vega_panel_problems(i, props):
    """The ``vega`` panel's bindings, as a collect-all check.

    Mirrors ``RunViewPanelConfig._vega_needs_bindings``; the duplication is the point — the schema
    raises on the first bad panel, this reports every one of them in a single report."""
    from robovast.common.config import \
        panel_source_problems  # pylint: disable=import-outside-toplevel

    problems = []
    prefix = f"{RUN_VIEW_PANELS}[{i}]"
    spec = props.get("vega_lite")
    if not isinstance(spec, dict) or not spec:
        problems.append(_problem(
            "panel",
            "a 'vega' panel must set 'vega_lite' to a non-empty Vega-Lite spec (mark/encoding, "
            "or layer/vconcat); the panel binds the rows as its data, so the spec declares no "
            "'data' block",
            field=f"{prefix}.vega_lite"))
    source = props.get("source")
    if not isinstance(source, dict) or not source.get("table"):
        problems.append(_problem(
            "panel",
            "a 'vega' panel must set 'source' to a results table, e.g. "
            "source: {table: poses, filter: {frame: base_link}}",
            field=f"{prefix}.source"))
    for field, message in panel_source_problems(props):
        problems.append(_problem("panel", message, field=f"{prefix}.{field}"))
    return problems


def _panel_problems(raw, vast_dir):
    """Validate the run-view panels beyond the schema: a ``custom`` panel's built
    bundle must exist next to the ``.vast``, and a ``vega`` panel carries the bindings it
    needs. Package panels (entry-point types) are only name-checked by the schema — their
    built assets ship with the plugin and may be absent in a source checkout, so they are
    not required here."""
    from robovast.common.config import (  # pylint: disable=import-outside-toplevel
        CUSTOM_PANEL_TYPE, VEGA_PANEL_TYPE)
    from robovast.common.config_generation import \
        _validate_relative_path  # pylint: disable=import-outside-toplevel

    problems = []
    for i, entry in enumerate(_run_view_panels(raw)):
        ptype, props = _panel_entry(entry)
        if ptype == VEGA_PANEL_TYPE:
            problems.extend(_vega_panel_problems(i, props if isinstance(props, dict) else {}))
            continue
        if ptype != CUSTOM_PANEL_TYPE:
            continue
        remote = props.get("remote") if isinstance(props, dict) else None
        if not remote:
            continue  # schema already flags a custom panel missing 'remote'
        field = f"{RUN_VIEW_PANELS}[{i}].remote"
        try:
            _validate_relative_path(remote, field)
        except ValueError as e:
            problems.append(_problem("panel", str(e), field=field))
            continue
        path = os.path.join(vast_dir, remote)
        entry_js = path if path.endswith(".js") else os.path.join(path, "remoteEntry.js")
        if not os.path.exists(entry_js):
            problems.append(_problem(
                "panel",
                f"custom panel bundle not found: {entry_js} (build the panel and place its "
                f"remoteEntry.js under {remote!r} relative to the .vast)",
                field=field))
    return problems


def _explorer_notebook_problems(raw, vast_dir):
    """Every notebook the Explorer declares must exist next to the ``.vast``.

    A declared notebook that is not in the project is skipped at staging with a warning in
    the controller log, and the campaign then runs to completion with an Explorer tab that
    cannot render -- the failure arrives when someone opens the results, days later, and the
    only record of the cause is a log line nobody is reading by then. It is also the exact
    shape of a project pushed without its ``analysis/`` directory, which is easy to do and
    which nothing else reports.
    """
    from robovast.common.config import \
        visualization_block  # pylint: disable=import-outside-toplevel
    from robovast.common.config_generation import \
        _validate_relative_path  # pylint: disable=import-outside-toplevel

    views = visualization_block(raw, "results", "explorer", "notebooks")
    if not isinstance(views, list):
        return []

    problems = []
    for i, view in enumerate(views):
        if not isinstance(view, dict):
            continue
        for workload, scopes in view.items():
            if not isinstance(scopes, dict):
                continue
            for scope, rel in scopes.items():
                if not isinstance(rel, str) or not rel:
                    continue
                field = f"{EXPLORER_NOTEBOOKS}[{i}].{workload}.{scope}"
                try:
                    _validate_relative_path(rel, field)
                except ValueError as e:
                    problems.append(_problem("notebook", str(e), field=field))
                    continue
                if not os.path.isfile(os.path.join(vast_dir, rel)):
                    problems.append(_problem(
                        "notebook",
                        f"analysis notebook not found: {rel} (declared for the {scope!r} "
                        f"scope of workload {workload!r}; the path is relative to the "
                        f".vast, and the file must be in the project that is pushed)",
                        field=field))
    return problems


def _scenario_parameter_names(scenario_file):
    """Return the parameter names declared by the scenario, or None if unreadable."""
    from robovast.common.common import \
        get_scenario_parameters  # pylint: disable=import-outside-toplevel

    try:
        param_dict = get_scenario_parameters(scenario_file)
    except Exception as e:  # noqa: BLE001 - scenario parse failures are surfaced by caller
        logger.debug("Could not read scenario parameters from %s: %s", scenario_file, e)
        return None
    declared = next(iter(param_dict.values())) if param_dict else []
    return [p.get("name") for p in declared
            if isinstance(p, dict) and "name" in p]


def _unresolved_plugin_problem(stage, what, name, group, message, vast_dir, declared_plugins,
                               *, config=None, field=None):
    """Turn a plugin name that did not resolve into the *true* statement about it, or ``None``.

    *what* names the kind of plugin (``"Variation class"``), *group* the entry-point group a
    package registers it in, *message* the resolver's own refusal. Three different situations
    reach here, and reporting them identically makes a correct ``.vast`` look broken:

    * **A staged plugin registers the name.** The project's ``.robovast_plugins/`` already
      holds the package (``vast workspace update``, or any earlier composition), so the name
      is real and composition will resolve it. This is not a problem with the file, so none
      is reported. It is deliberately not *confirmed* either: knowing the class behind the
      name is valid needs the import, and validation must not import plugin code into this
      long-lived process (see :mod:`robovast.common.config_plugins`).
    * **``plugins:`` declares specs that are not staged yet.** The name cannot be resolved
      *here* -- and the generic message's advice, "declare that package in ``plugins:``", is
      advice the author has already taken, so it reads as a wrong declaration or a missing
      credential. Say what is actually true instead, and name what settles it: composing,
      which installs the specs. So it is ``unchecked``, not an error, and does not stop the
      preview that composes (:func:`check_before_composing`).
    * **Nothing declares it, or a staged project does not provide it.** The resolver's
      message is right -- and for the second case it is better than the one above, since a
      staged project has already composed and the name really is unknown. It also lists what
      does exist, which is what a typo needs. Pass it through.
    """
    from robovast.common.config_plugins import (  # pylint: disable=import-outside-toplevel
        stages_plugins, staged_entry_point_names)

    if name and name in staged_entry_point_names(vast_dir, group):
        return None
    # Only while nothing is staged, in any group. A project that *has* a plugin dir has
    # already composed, so "this resolves once you compose" would be false there.
    if declared_plugins and not stages_plugins(vast_dir):
        return _problem(
            stage,
            f"{what} '{name}' did not resolve here. The .vast declares "
            "'plugins:', and declared specs are installed during config *generation*, not by "
            "this check -- so this is expected until the project has composed once, and is "
            "not evidence that the declaration is wrong. What settles it: "
            "preview_configurations(limit=1) composes, installing the specs into "
            ".robovast_plugins/ first; validating again after that resolves the name or "
            "reports it unknown. Seconds, and no compute.",
            config=config, field=field, severity="unchecked")
    return _problem(stage, message, config=config, field=field)


def _resolution_problems(stage, what, ref, group, exc, vast_dir, declared_plugins, *, field):
    """The problems -- none or one -- for a plugin *ref* a resolver refused with *exc*.

    An entry-point name is reported as :func:`_unresolved_plugin_problem` says, since a
    declared ``plugins:`` spec may provide it; a ``./path.py:Class`` file ref names no
    package, and its refusal is the problem as it stands.
    """
    from robovast.common.plugin_ref import is_file_ref  # pylint: disable=import-outside-toplevel
    if is_file_ref(ref):
        return [_problem(stage, str(exc), field=field)]
    problem = _unresolved_plugin_problem(stage, what, ref, group, str(exc), vast_dir,
                                         declared_plugins, field=field)
    return [] if problem is None else [problem]


def _config_block_problems(config, vast_dir, valid_param_names, declared_plugins=()):
    """Accumulate problems for a single configuration block.

    *declared_plugins* is the ``.vast``'s top-level ``plugins:`` list, needed only to say
    something true about an unresolved variation name -- see the handler below.
    """
    from robovast.common.config import \
        get_validated_config  # pylint: disable=import-outside-toplevel
    from robovast.common.config_generation import (  # pylint: disable=import-outside-toplevel
        UnknownVariationClass, _get_variation_classes)

    problems = []
    name = config.get("name", "<unnamed>") if isinstance(config, dict) else "<unnamed>"

    # Variation-type resolution (unknown type / invalid local plugin).
    variation_classes = []
    try:
        variation_classes = _get_variation_classes(config, vast_dir)
    except UnknownVariationClass as e:
        problem = _unresolved_plugin_problem(
            "variation", "Variation class", e.class_name, "robovast.variation_types", str(e),
            vast_dir, declared_plugins, config=name, field="variations")
        if problem is not None:
            problems.append(problem)
    except ValueError as e:
        problems.append(_problem("variation", str(e), config=name, field="variations"))

    # Per-variation parameter schema (each plugin's optional CONFIG_CLASS).
    for variation_class, variation_params, _ref in variation_classes:
        config_class = getattr(variation_class, "CONFIG_CLASS", None)
        if config_class is not None and isinstance(variation_params, dict):
            try:
                get_validated_config(variation_params, config_class)
            except ValueError as e:
                problems.append(_problem(
                    "variation-params", str(e), config=name,
                    field=f"variations.{variation_class.__name__}"))

    # Scenario-parameter references (only checkable if the scenario was readable).
    if valid_param_names is not None:
        unknown = [p for p in channel(config, SCENARIO) if p not in valid_param_names]
        if unknown:
            problems.append(_problem(
                "parameters",
                f"Unknown scenario parameter(s): {', '.join(unknown)}. "
                f"Declared by the scenario: {', '.join(valid_param_names) or '(none)'}.",
                config=name, field="parameters.scenario"))
    return problems


def _postprocessing_problems(entries, vast_dir, field_prefix, declared_plugins=(),
                             rows_only=False, handed=None):
    """Resolve every postprocessing command (entry-point name or local file ref).

    Uses the same resolver the runtime uses (``resolve_postprocessing_plugin``),
    so a broken local ``./path.py:Class`` — unknown name, import error, missing
    class, not a ``BasePostprocessingPlugin`` — is caught here instead of in the
    campaign log after launch. Collect-all: never raises.

    The decoder entries (``rosbags_*``, ``rosbags_process``) configure how the campaign's
    tables are built rather than naming a plugin, so they are checked as that configuration:
    a handler type the decoder does not know is reported here, before launch.

    An entry-point name a declared ``plugins:`` spec may provide is reported as
    :func:`_unresolved_plugin_problem` says. *rows_only* refuses a step that does not hand
    its rows over, which a search's postprocessing keeps as its trace. *handed*, a list, is
    given each step's tables, ``None`` for a step that is not known here (one a staged plugin
    registers, say).
    """
    from robovast.results_processing.campaign_tables import (  # pylint: disable=import-outside-toplevel
        decoder_groups, is_decoder_command)
    from robovast.results_processing.postprocessing import (  # pylint: disable=import-outside-toplevel
        POSTPROCESSING_GROUP, resolve_postprocessing_plugin)
    from robovast.results_processing.postprocessing_plugins import (  # pylint: disable=import-outside-toplevel
        hands_rows_over, output_name_problem)
    from robovast_decode.registry import plan_for  # pylint: disable=import-outside-toplevel

    problems = []
    producers = {}
    for i, command in enumerate(entries or []):
        if isinstance(command, str):
            name = command
        elif isinstance(command, dict) and len(command) == 1:
            name = next(iter(command))
        else:
            problems.append(_problem(
                "postprocessing",
                f"Invalid postprocessing entry (expected a name or single-key "
                f"mapping): {command!r}",
                field=f"{field_prefix}[{i}]"))
            continue
        if is_decoder_command(command):
            try:
                for group in decoder_groups([command]):
                    plan_for(group["bag_dir"], {}, group["plugins"])
            except (ValueError, KeyError, TypeError) as e:
                problems.append(_problem("postprocessing", f"{name}: {e}",
                                         field=f"{field_prefix}[{i}]"))
            continue
        try:
            plugin = resolve_postprocessing_plugin(name, vast_dir)
        except Exception as e:  # noqa: BLE001 - surface any resolution error
            if handed is not None:
                handed.append(None)
            problems.extend(_resolution_problems(
                "postprocessing", "Postprocessing command", name, POSTPROCESSING_GROUP, e,
                vast_dir, declared_plugins, field=f"{field_prefix}[{i}]"))
            continue
        handing = _step_form_problem(plugin, name)
        if handing:
            problems.append(_problem("postprocessing", handing, field=f"{field_prefix}[{i}]"))
            continue
        if rows_only and not hands_rows_over(plugin):
            problems.append(_problem(
                "postprocessing",
                f"{name} does not hand its rows over: a search's postprocessing keeps what "
                f"each batch derived as its trace, so its steps name the tables they produce "
                f"(outputs) and return their rows from derive().",
                field=f"{field_prefix}[{i}]"))
        elif hands_rows_over(plugin):
            params = (command[name] or {}) if isinstance(command, dict) else {}
            problems.extend(_problem(
                "postprocessing",
                f"{name} needs the parameter {param!r}, which the entry does not give.",
                field=f"{field_prefix}[{i}]")
                for param in _missing_params(plugin.derive, params))
            problems.extend(_problem(
                "postprocessing",
                f"{name} takes no parameter {param!r}: its derive() does not, so the entry "
                f"states something nothing reads. Remove it.",
                field=f"{field_prefix}[{i}].{param}")
                for param in _unread_params(plugin.derive, params))
        if hands_rows_over(plugin):
            for table in plugin.outputs:
                problem = output_name_problem(table)
                if problem:
                    problems.append(_problem("postprocessing", f"{name}: {problem}.",
                                             field=f"{field_prefix}[{i}]"))
                elif table in producers:
                    problems.append(_problem(
                        "postprocessing",
                        f"{producers[table]} and {name} both produce {table}: a table is one "
                        f"step's. Rename one step's output.", field=f"{field_prefix}[{i}]"))
                else:
                    producers[table] = name
    if handed is not None:
        handed.append(set(producers))
    return problems


def _step_form_problem(plugin, name: str) -> str:
    """What keeps a step that names ``outputs`` from handing their rows over, or ``""``."""
    from robovast.results_processing.postprocessing_plugins import (  # pylint: disable=import-outside-toplevel
        BasePostprocessingPlugin)
    outputs = getattr(plugin, "outputs", ())
    if not outputs:
        return ""
    if isinstance(outputs, str):
        return (f"{name} names its outputs as a single string ({outputs!r}), which iterates as "
                f"its characters. Use a tuple: ({outputs!r},).")
    if not isinstance(outputs, Iterable):
        return (f"{name} names its outputs as {type(outputs).__name__}. It is a tuple of table "
                f"names.")
    if getattr(type(plugin), "derive", None) is BasePostprocessingPlugin.derive:
        return f"{name} names the tables it produces (outputs) and has no derive()."
    if callable(getattr(plugin, "derive", None)):
        try:
            signature = inspect.signature(plugin.derive)
        except (TypeError, ValueError):
            return ""
        try:
            signature.bind_partial(None, None, None)
        except TypeError:
            return (f"{name}'s derive{signature} cannot be called: a step is given the tables, "
                    f"the runs and the config directory, derive(self, data, runs, config_dir).")
    return ""


def _missing_params(func, params: dict) -> list:
    """The parameters without a default a step's ``derive`` has and *params* does not give."""
    try:
        named = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return []
    return [n for n, p in list(named.items())[3:]
            if p.default is inspect.Parameter.empty and n not in params
            and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)]


def _unread_params(func, params: dict) -> list:
    """The keys of *params* a step's ``derive(data, runs, config_dir, **params)`` cannot
    take, in order; none when it takes ``**kwargs``."""
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return []
    named = signature.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in named.values()):
        return []
    taken = {n for n, p in named.items()
             if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                           inspect.Parameter.KEYWORD_ONLY)} - {"data", "runs", "config_dir"}
    return [key for key in params if key not in taken]


def _search_problems(search, vast_dir, declared_plugins=(), produced=None):
    """Resolve and interface-check the search strategy and extractor plugins.

    Both are referenced like every other plugin (entry-point name or local
    ``./path.py:Class`` file ref) and are otherwise only resolved when a search
    actually runs; one that does not resolve is reported as :func:`_resolution_problems`
    says. Collect-all: never raises.
    """
    from robovast.search.extractor import Extractor  # pylint: disable=import-outside-toplevel
    from robovast.search.plugins import EXTRACTOR_GROUP  # pylint: disable=import-outside-toplevel
    from robovast.search.plugins import load_ref  # pylint: disable=import-outside-toplevel

    problems = []

    # Both refs below may be local `./file.py:Class` modules whose third-party imports the
    # `.vast` declares in `plugins:`. Lead sys.path with them first, or validation reports a
    # ModuleNotFoundError as a config problem for a file that is in fact correctly declared --
    # which is what it did, refusing campaigns the launcher then accepted and ran.
    if vast_dir:
        from robovast.common.config_plugins import \
            ensure_plugins_importable  # pylint: disable=import-outside-toplevel
        ensure_plugins_importable(vast_dir)

    # -- strategy (+ its optional PARAMS_MODEL), the search's or each stage's ----
    space = search.get("search_space") if isinstance(search.get("search_space"), dict) else {}
    stages = search.get("stages")
    if isinstance(stages, list):
        for i, stage in enumerate(stages):
            if not isinstance(stage, dict):
                continue
            over = [d for d in (stage.get("over") or []) if d in space]
            problems.extend(_strategy_problems(
                stage.get("strategy"), stage.get("strategy_parameters"),
                {d: space[d] for d in over}, stage.get("budget"), stage.get("stopping"),
                vast_dir, declared_plugins, field=f"search.stages[{i}]",
                label=f"stage {stage.get('name')!r}: "))
    else:
        problems.extend(_strategy_problems(
            search.get("strategy"), search.get("strategy_parameters"), space,
            search.get("budget"), search.get("stopping"), vast_dir, declared_plugins,
            field="search", label=""))

    # -- extractor ----------------------------------------------------------
    extract = search.get("extract")
    if isinstance(extract, dict):
        plugin = extract.get("plugin")
        if isinstance(plugin, str) and plugin:
            try:
                extractor_cls = load_ref(plugin, EXTRACTOR_GROUP, vast_dir)
            except Exception as e:  # noqa: BLE001 - surface any resolution error
                problems.extend(_resolution_problems(
                    "search-extractor", "Extractor", plugin, EXTRACTOR_GROUP, e, vast_dir,
                    declared_plugins, field="search.extract.plugin"))
            else:
                if not (inspect.isclass(extractor_cls)
                        and issubclass(extractor_cls, Extractor)):
                    problems.append(_problem(
                        "search-extractor",
                        f"'{plugin}' is not a subclass of Extractor.",
                        field="search.extract.plugin"))
                elif getattr(extractor_cls, "extract", None) is Extractor.extract:
                    problems.append(_problem(
                        "search-extractor",
                        f"'{plugin}' does not override the 'extract' method.",
                        field="search.extract.plugin"))
                else:
                    problems.extend(_extract_signature_problems(extractor_cls, plugin))
                    problems.extend(
                        _requires_tables_problems(extractor_cls, plugin, produced))

    return problems


def _strategy_problems(strategy, params, space, budget, stopping, vast_dir, declared_plugins,
                       *, field, label):
    """Resolve one strategy and check it against what it is asked to search and how it ends.

    *field* is where the strategy is written (``search``, or ``search.stages[i]`` for a
    stage), *label* the prefix that names the stage in each sentence. Collect-all.
    """
    from robovast.common.config import \
        get_validated_config  # pylint: disable=import-outside-toplevel
    from robovast.search.plugins import (  # pylint: disable=import-outside-toplevel
        STRATEGY_GROUP, load_ref)
    from robovast.search.strategy import (  # pylint: disable=import-outside-toplevel
        SearchStrategy, dimension_type_problems, needs_an_end)

    if not (isinstance(strategy, str) and strategy):
        return []
    try:
        strategy_cls = load_ref(strategy, STRATEGY_GROUP, vast_dir)
    except Exception as e:  # noqa: BLE001 - surface any resolution error
        return _resolution_problems(
            "search-strategy", "Search strategy", strategy, STRATEGY_GROUP, e, vast_dir,
            declared_plugins, field=f"{field}.strategy")
    if not (inspect.isclass(strategy_cls) and issubclass(strategy_cls, SearchStrategy)):
        return [_problem("search-strategy",
                         f"{label}'{strategy}' is not a subclass of SearchStrategy.",
                         field=f"{field}.strategy")]
    problems = [_problem("search-strategy", label + sentence,
                         field=f"{field}.over" if label else "search.search_space")
                for sentence in dimension_type_problems(strategy_cls, strategy, space)]
    endless = needs_an_end(strategy_cls, budget, stopping)
    if endless:
        problems.append(_problem("search-strategy", label + endless, field=f"{field}.budget"))
    params_model = getattr(strategy_cls, "PARAMS_MODEL", None)
    params = params or {}
    if params_model is not None and isinstance(params, dict):
        try:
            get_validated_config(params, params_model)
        except ValueError as e:
            problems.append(_problem("search-strategy-params", label + str(e),
                                     field=f"{field}.strategy_parameters"))
    return problems


def _extract_signature_problems(extractor_cls, plugin):
    """Refuse an extractor of the earlier form by name: one declaring the per-run files it
    reads (``requires_run_files``), or whose ``extract`` cannot take the rows it is handed."""
    field = "search.extract.plugin"
    problems = []
    if hasattr(extractor_cls, "requires_run_files"):
        problems.append(_problem(
            "search-extractor",
            f"'{plugin}' declares requires_run_files: an extractor reads the rows the batch's "
            f"steps hand over, not the runs' files. Name the tables it needs in "
            f"requires_tables.", field=field))
    try:
        named = inspect.signature(extractor_cls.extract).parameters.values()
    except (TypeError, ValueError):
        return problems
    positional = [p for p in named if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                                 inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if (not any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in named)
            and len(positional) < 3):
        problems.append(_problem(
            "search-extractor",
            f"'{plugin}' extract() takes no rows: it is called as extract(config_dir, rows), "
            f"with the rows the batch's steps handed over for the configuration's runs.",
            field=field))
    return problems


def _requires_tables_problems(extractor_cls, plugin, produced=None):
    """Refuse a malformed ``requires_tables`` rather than checking nothing at runtime.

    The declaration is what turns a table the batch's steps did not hand over into a
    ``NoSampleError`` instead of whatever the extractor's own code does with an empty table,
    so a typo in it is checked here, where a wrong declaration is still cheap. A bare string
    is refused: iterating one yields its characters. So is a table no step of the search hands
    over (*produced*, where every step of it could be resolved): no cell would be scored.
    """
    declared = getattr(extractor_cls, "requires_tables", ())
    if isinstance(declared, (property, functools.cached_property)):
        return []       # known of the extractor once it is made, with its params
    field = "search.extract.plugin"
    if isinstance(declared, str):
        return [_problem(
            "search-extractor",
            f"'{plugin}' declares requires_tables as a single string ({declared!r}), which "
            f"iterates as its characters -- so it would ask for a table named "
            f"{declared[:1]!r}. Use a tuple: ({declared!r},).", field=field)]
    try:
        names = list(declared)
    except TypeError:
        return [_problem(
            "search-extractor",
            f"'{plugin}' declares requires_tables as {type(declared).__name__}, which "
            f"cannot be iterated. It is a tuple of table names.", field=field)]
    malformed = [n for n in names if not isinstance(n, str) or not n or "/" in n]
    return [_problem("search-extractor",
                     f"'{plugin}' declares a requires_tables entry that is not a table name: "
                     f"{name!r}.", field=field) for name in malformed] + [
        _problem("search-extractor",
                 f"'{plugin}' reads the table {name!r}, which no step of search.postprocessing "
                 f"hands over{': they hand over ' + ', '.join(sorted(produced)) if produced else ''}"
                 f".", field=field)
        for name in names if produced is not None and name not in malformed
        and name not in produced]


def _plugin_ref_problems(raw, vast_dir):
    """Resolve & interface-check every non-variation plugin ref in the ``.vast``.

    Variation plugins are already checked per config block; this covers the other
    plugin-carrying sections — ``results_processing.postprocessing``,
    ``search.postprocessing``, ``search.strategy`` and ``search.extract.plugin``
    — reusing the runtime resolvers so validation matches execution. Collect-all:
    never raises.
    """
    problems = []
    declared = raw.get("plugins") or ()

    results = raw.get("results_processing")
    if isinstance(results, dict):
        problems.extend(_postprocessing_problems(
            results.get("postprocessing"), vast_dir,
            "results_processing.postprocessing", declared))

    search = raw.get("search")
    if isinstance(search, dict):
        handed = []
        steps = _postprocessing_problems(
            search.get("postprocessing"), vast_dir, "search.postprocessing", declared,
            rows_only=True, handed=handed)
        problems.extend(steps)
        problems.extend(_search_problems(search, vast_dir, declared,
                                         None if steps or None in handed
                                         else set().union(*handed)))

    return problems


def _python_packages_problems(raw, vast_dir):
    """Every container's workspace-path ``python_packages`` entry must exist in the project.

    A path entry (a source dir or a ``.whl``) is copied into the image build context, so one
    that is not there fails the image build after submission. Index pins and git URLs are
    pip specs and are not checked (not resolvable offline). Entries may be grouped (a list
    of specs installed in one pip pass), so this walks one level in.
    """
    problems = []
    containers = (raw.get("execution") or {}).get("containers")
    if not isinstance(containers, dict):
        return problems
    for name, block in containers.items():
        authored = (block or {}).get("python_packages") if isinstance(block, dict) else None
        if not isinstance(authored, list):
            continue
        field = f"execution.containers.{name}.python_packages"
        for entry in (spec for e in authored for spec in (e if isinstance(e, list) else [e])):
            if _missing_workspace_path(entry, vast_dir):
                problems.append(_problem(
                    "build",
                    f"'{entry}' looks like a workspace path but no such directory/wheel "
                    "exists in the project",
                    config=name, field=field))
    return problems


def ros_packages_problems(entries, where: str) -> list:
    """What can be said about a container's ``ros_packages`` **without the network**.

    Every check here is a statement about the declaration, never about the repository: nothing
    is fetched or resolved, for the same reason a pip spec is not (see
    :func:`_missing_workspace_path`) -- a check that needs the network fails a campaign because
    of where it was validated from, and validation runs on machines a private clone URL is not
    reachable from.

    *where* is the field path the problems are reported under, so the same rules serve the
    config-file pass and the service-side pre-build check with one message each.

    Deliberately absent: any check that an entry is a *ROS* package. A repo is cloned into the
    workspace and colcon decides what it contains -- a plain CMake project with a ``colcon.pkg``
    and no ``package.xml`` is as buildable there as an ament package -- so a rosdistro or
    ``package.xml`` rule would refuse builds that work.
    """
    problems = []
    seen = {}
    for i, entry in enumerate(entries or []):
        if hasattr(entry, "model_dump"):
            entry = entry.model_dump()
        if not isinstance(entry, dict):
            problems.append(f"{where}[{i}]: expected a mapping with 'git' and 'ref'")
            continue
        url = str(entry.get("git") or "").strip()
        ref = str(entry.get("ref") or "").strip()
        if not url:
            problems.append(f"{where}[{i}]: no 'git'; every entry names the repository to clone")
        if not ref:
            problems.append(
                f"{where}[{i}]: no 'ref'. It is required and must pin -- a layer's cache key is "
                f"its command text, so a branch would be read once and served forever")
        elif not PINNED_REF.match(ref):
            problems.append(
                f"{where}[{i}]: ref '{ref}' looks like a branch, not a pin; give a commit sha "
                f"or a release tag")
        packages = entry.get("packages")
        if packages is not None:
            if not isinstance(packages, list) or not packages:
                problems.append(
                    f"{where}[{i}]: 'packages' must be a non-empty list of package names; omit "
                    f"it to build every package the repository contains")
            else:
                for name in packages:
                    if not isinstance(name, str) or not name.strip():
                        problems.append(
                            f"{where}[{i}]: a 'packages' entry is blank; expected a package name")
        if url:
            # Two repos with the same basename would be cloned into one `src/` directory: the
            # second clone fails on a non-empty path, deep in a build log, saying nothing about
            # the two lines of YAML that caused it.
            name = ros_repo_name(url)
            if name in seen and seen[name] != url:
                problems.append(
                    f"{where}[{i}]: '{url}' and '{seen[name]}' both clone into src/{name}; "
                    f"they cannot share one workspace directory")
            elif name in seen:
                problems.append(f"{where}[{i}]: '{url}' is declared twice")
            seen[name] = url
    return problems


def _ros_packages_problems(raw):
    """``ros_packages`` on every container of ``execution.containers``."""
    problems = []
    execution = raw.get("execution")
    if not isinstance(execution, dict):
        return problems
    containers = execution.get("containers")
    if not isinstance(containers, dict):
        return problems
    for name, block in containers.items():
        if not isinstance(block, dict) or not block.get("ros_packages"):
            continue
        field = f"execution.containers.{name}.ros_packages"
        for message in ros_packages_problems(block.get("ros_packages"), field):
            problems.append(_problem("build", message, field=field))
    return problems


def _missing_workspace_path(entry: str, vast_dir: str) -> bool:
    """Whether *entry* reads as a workspace path that is not in the project.

    Shared by a container's ``python_packages`` and the top-level ``plugins:`` list: both are pip
    requirement specs where a *path* form is resolved against the project, so one rule and
    one message for both. Index pins and git URLs are not checked --- they are not
    resolvable offline, and guessing would fail a spec that is simply remote.
    """
    if not isinstance(entry, str) or not entry.strip():
        return False
    entry = entry.strip()
    p = os.path.abspath(os.path.join(vast_dir, entry))
    if os.path.isdir(p) or (entry.endswith(".whl") and os.path.isfile(p)):
        return False
    is_pip_url = ("git+" in entry or "://" in entry or " @ " in entry)
    return (entry.startswith((".", "/")) or entry.endswith(".whl")
            or ("/" in entry and not is_pip_url))


def _plugins_problems(raw, vast_dir):
    """Checks on the top-level ``plugins:`` list that cost nothing to run.

    Declared specs are installed during config *generation*, not by validation, so a spec
    is deliberately never resolved or fetched here. Two things can still be said without
    the network:

    * a **workspace path** entry that is not in the project --- the same check
      a container's ``python_packages`` gets, so a wheel named with a typo is reported
      before a campaign tries to install it;
    * a plugin **already installed** in this workspace whose metadata declares a
      dependency on robovast itself. Harmless while the install resolves against the host,
      but it is what would otherwise put a second robovast in the workspace, and only the
      plugin's author can remove it.
    """
    problems = []
    specs = raw.get("plugins")
    if not isinstance(specs, list):
        return problems
    for entry in specs:
        if _missing_workspace_path(entry, vast_dir):
            problems.append(_problem(
                "plugins",
                f"'{entry}' looks like a workspace path but no such directory/wheel "
                "exists in the project",
                field="plugins"))
    try:
        from robovast.common.config_plugins import (  # pylint: disable=import-outside-toplevel
            host_dependent_plugins)
        for name, req in host_dependent_plugins(vast_dir).items():
            problems.append(_problem(
                "plugins",
                f"installed plugin '{name}' declares '{req}'. A plugin is loaded into "
                "robovast's process, not installed beside it, so the host always provides "
                "it; drop the dependency from the plugin's metadata",
                field="plugins"))
    except Exception:  # noqa: BLE001 - a metadata read must never fail validation
        logger.debug("could not check plugin host dependencies in %s", vast_dir)
    return problems


def validate_project_file(config_path, *, before_composing=None):
    """Validate a ``.vast`` project file, collecting *all* problems at once.

    Args:
        config_path: Path to the ``.vast`` file.
        before_composing: Called once the checks that need no container pass, before the
            file is composed -- where a service starts the build of the image composition asks
            the simulator in, so a file with a problem of its own starts none.

    Returns:
        ``{valid, problems, configs, runs_per_config, total_trials}`` where
        ``problems`` is a list of ``{stage, config, field, message}``. When
        ``valid`` is True the counts mirror ``vast config info``.
    """
    raw, problems = _problems_before_composing(config_path)
    if problems:
        return {"valid": False, "problems": problems,
                "configs": 0, "runs_per_config": 0, "total_trials": 0, "jobs": 0}

    # No problems — compute the same counts as ``vast config info``.
    if before_composing is not None:
        before_composing()
    if raw.get("search"):
        return _search_composition_report(config_path)
    return _batch_composition_report(config_path)


def check_before_composing(config_path):
    """Raise :class:`~robovast.common.errors.ProjectFileInvalid` with the errors the checks
    that need no container find in a ``.vast`` file; return when there are none.

    These are what :func:`validate_project_file` reports before it composes, and why it
    composes nothing: a caller about to start or wait on an image build to compose asks this
    first, so a file with a problem of its own is told at once rather than after the build.
    An ``unchecked`` problem is no error in the file but a check composing settles -- a
    ``plugins:`` spec not installed yet, which composing installs -- so it does not stop one.
    """
    from robovast.common.errors import ProjectFileInvalid  # pylint: disable=import-outside-toplevel
    problems = [p for p in _problems_before_composing(config_path)[1]
                if p.get("severity", "error") == "error"]
    if problems:
        raise ProjectFileInvalid("\n".join(problem_line(p) for p in problems), problems)


def problem_line(problem):
    """One problem as one line: ``[stage] config=… field=…: message``."""
    location = " ".join(filter(None, [
        f"[{problem['stage']}]" if problem.get("stage") else None,
        f"config={problem['config']}" if problem.get("config") else None,
        f"field={problem['field']}" if problem.get("field") else None,
    ]))
    message = problem.get("message", "")
    return f"{location}: {message}" if location else message


def _problems_before_composing(config_path):
    """``(raw, problems)``: the parsed file -- ``None`` when it does not parse -- and what the
    checks that need no container find in it."""
    raw, parse_problem = _safe_load(config_path)
    if parse_problem is not None:
        return None, [parse_problem]

    problems = _schema_problems(raw)

    vast_dir = os.path.abspath(os.path.dirname(config_path))
    scenario_problems, scenario_file = _scenario_file_problems(raw, vast_dir)
    problems.extend(scenario_problems)

    valid_param_names = _scenario_parameter_names(scenario_file) if scenario_file else None

    for config in raw.get("configuration", []) or []:
        problems.extend(_config_block_problems(
            config, vast_dir, valid_param_names, raw.get("plugins") or ()))

    # Top-level plugin refs (postprocessing / search strategy / extractor).
    problems.extend(_plugin_ref_problems(raw, vast_dir))

    # Derived campaign inputs: the generator must resolve *in this process*, and its
    # 'out' must be a sane project-relative directory — both before compute is spent.
    problems.extend(_generator_problems(raw, vast_dir))

    # Custom run-view panel bundles must exist next to the .vast.
    problems.extend(_panel_problems(raw, vast_dir))

    # ...and so must every notebook the Explorer declares, or its tab cannot render.
    problems.extend(_explorer_notebook_problems(raw, vast_dir))

    # A campaign-scope 3D scene descriptor must be produced by a generator or matched by
    # a run_files pattern — otherwise the panel 404s only once someone opens the run.
    problems.extend(_scene_descriptor_problems(raw, vast_dir))
    problems.extend(_scene3d_problems(raw))
    problems.extend(_scenario_clock_problems(raw, vast_dir))
    problems.extend(_image_provenance_problems(raw))
    problems.extend(_unresolvable_image_problems(raw))
    problems.extend(_migration_marker_problems(raw))
    # ...and a camera panel needs a step that produces the video it plays, or, looking
    # through a sensor of the scene, a simulator that replays one.
    problems.extend(_camera_panel_problems(raw))
    problems.extend(_scene_camera_panel_problems(raw))
    # ...and the run's bag has to hold what the tables and panels read from it.
    problems.extend(_recording_problems(raw, scenario_file))

    # A container's workspace-path python_packages must exist (fail-fast at submit,
    # before any image build runs).
    problems.extend(_python_packages_problems(raw, vast_dir))
    # ...and a container's source-built ROS packages must be declared in a form a build could
    # act on: a repository, a ref that pins, and no two repos landing in one src/ directory.
    problems.extend(_ros_packages_problems(raw))
    problems.extend(_plugins_problems(raw, vast_dir))
    return raw, problems


def _message_with_next_step(exc):
    """The exception's message, with an :class:`ActionableError`'s next step kept.

    A problem is a flat ``{stage, config, field, message}``, so an exception folded into one
    with ``str(exc)`` loses any ``next_step`` riding on it -- and the refusals worth carrying
    one (a variation needing an auxiliary container no runner can provide) are exactly the
    ones where the message alone leaves the reader stuck. Appending keeps the reply shape
    unchanged, which is why it is done here rather than by widening the problem dict.
    """
    message = str(exc)
    step = getattr(exc, "next_step", "")
    return f"{message} Next: {step}" if step else message


def _image_not_built_report(exc, *, jobs=False):
    """The report for a composition whose simulator is asked in an image not available here.

    The simulator runs in the image the campaign builds (``config_generation.
    _resolve_built_spec``), and it is not available here: a validation through a service has
    started its build and not waited for it, or could not start it, or no service arranged the
    composition at all.
    The message says which, and what to do. The file is not composed without the
    simulator's answers, since which streams a world renders only on demand and which files it
    is made of are part of what the configurations are; it is reported unchecked, naming where
    the check runs.
    """
    report = {"valid": False,
              "problems": [_problem("generation", _message_with_next_step(exc),
                                    severity="unchecked")],
              "configs": 0, "runs_per_config": 0, "total_trials": 0}
    if jobs:
        report["jobs"] = 0
    return report


def _skipped_generator_problems(records):
    """One ``unchecked`` problem per ``execution.generate`` entry that did not run.

    A generator declaring a container cannot run where nothing can provide one, and the
    count this report exists to give does not depend on what it would have written. Saying
    so is what keeps the reply from reading as a campaign whose inputs are all present.
    """
    problems = []
    for index, record in enumerate(records or []):
        if not record.get("skipped"):
            continue
        name = record.get("name", "?")
        problems.append(_problem(
            "generate",
            f"input generator {name!r} did NOT run: nothing here can provide the container "
            f"it declares, so {record.get('out')!r} was not produced. Next: nothing about "
            "the .vast changes this -- the counts below are the file's own expansion, which "
            "needs no container, but the campaign cannot be run until one can.",
            field=f"execution.generate[{index}].{name}",
            severity="unchecked"))
    return problems


def _batch_composition_report(config_path):
    """Compose a batch-mode ``.vast`` and report its counts.

    Composition stops at the first failure by design: a batch sweep is a
    deterministic cartesian expansion, so an infeasible cell means the sweep's
    own bounds are wrong — something to fix in the file, not to skip past.
    """
    from robovast.common.config_generation import \
        generate_scenario_variations  # pylint: disable=import-outside-toplevel
    from robovast.common.errors import (  # pylint: disable=import-outside-toplevel
        ExecPathUnavailable, ImageNotBuilt)
    from robovast.common.variation.base_variation import \
        VariationInfeasibleError  # pylint: disable=import-outside-toplevel
    unchecked = []
    try:
        campaign_data = generate_scenario_variations(
            variation_file=config_path, output_dir=None)
    except ImageNotBuilt as e:
        return _image_not_built_report(e)
    except ExecPathUnavailable as e:
        # Composed again without the queries that need one, exactly as the world query is
        # asked again without its overrides: the cartesian expansion this report exists to
        # count needs no container, and losing it would make a deployment that cannot exec
        # the least informative case rather than the second-best one. Reported, because a
        # count that arrived without the run-file query is not the same answer as one that
        # ran it, and only the caller can know that if it is said.
        try:
            campaign_data = generate_scenario_variations(
                variation_file=config_path, output_dir=None, container_queries=False)
        except Exception as retry:  # noqa: BLE001 - the report is what must still arrive
            return {"valid": False,
                    "problems": [_problem("generation", _message_with_next_step(retry))],
                    "configs": 0, "runs_per_config": 0, "total_trials": 0, "jobs": 0}
        unchecked.extend(_skipped_generator_problems(campaign_data.get("_generated")))
        unchecked.append(_problem(
            "generation",
            f"the simulator's input-files query did NOT run: {e} Next: nothing about the "
            ".vast changes this -- the configurations below are the file's own expansion, "
            "which needs no container, but whether a world made of several files brings "
            "all of them is unanswered until a command can run in one.",
            severity="unchecked"))
    except VariationInfeasibleError as e:
        # The message already names the config block and the plugin's reason; say
        # explicitly that the rest was never reached, so "one problem" is not read
        # as "one problem exists".
        return {"valid": False,
                "problems": [_problem(
                    "generation",
                    f"{e} — this parameter combination cannot be realized. "
                    "Composition stopped here, so any later configuration was "
                    "not checked.",
                    config=e.config_name)],
                "configs": 0, "runs_per_config": 0, "total_trials": 0, "jobs": 0}
    except Exception as e:  # noqa: BLE001 - a check the linter missed; report it
        return {"valid": False,
                "problems": [_problem("generation", _message_with_next_step(e))],
                "configs": 0, "runs_per_config": 0, "total_trials": 0, "jobs": 0}
    configs = campaign_data["configs"]
    execution = campaign_data.get("execution", {}) or {}
    runs_per_config = execution.get("runs", 1)
    return {"valid": not unchecked,
            "problems": (unchecked
                         + _build_context_advisories(config_path)
                         + _resource_advisories(config_path)
                         + _calibration_role_advisories(config_path)
                         + _liveness_advisories(config_path)),
            "configs": len(configs), "runs_per_config": runs_per_config,
            "total_trials": len(configs) * runs_per_config,
            "jobs": planned_job_count(execution, configs, runs_per_config,
                                      os.path.dirname(os.path.abspath(config_path))),
            "pods": planned_pod_statements(execution, configs, runs_per_config,
                                           os.path.dirname(os.path.abspath(config_path)))}


def _search_composition_report(config_path):
    """Compose a sample of a search-mode ``.vast`` and report what it produced.

    A search ``.vast`` has no ``configuration:`` block to expand, so the batch
    path would report zero configs and call the file valid — hiding exactly the
    infeasible draws a pre-flight check exists to surface. Infeasible draws are
    reported as advisories rather than errors: unlike a batch sweep's fixed
    cells, a probabilistic draw failing is an expected property of the search
    space, and the campaign tolerates it (skipping that param set) rather than
    dying.
    """
    from robovast.common.errors import (  # pylint: disable=import-outside-toplevel
        ExecPathUnavailable, ImageNotBuilt)
    from robovast.search.compose import \
        preview_search_sample  # pylint: disable=import-outside-toplevel
    unchecked = []
    try:
        sample = preview_search_sample(config_path)
    except ImageNotBuilt as e:
        return _image_not_built_report(e, jobs=True)
    except ExecPathUnavailable as e:
        # As the batch report: the draws this preview exists to compose need no container,
        # and a deployment that cannot exec should lose the run-file query rather than the
        # whole preview.
        try:
            sample = preview_search_sample(config_path, container_queries=False)
        except Exception as retry:  # noqa: BLE001 - the report is what must still arrive
            return {"valid": False,
                    "problems": [_problem("generation", _message_with_next_step(retry))],
                    "configs": 0, "runs_per_config": 0, "total_trials": 0, "jobs": 0}
        unchecked.extend(_skipped_generator_problems(sample.get("_generated")))
        unchecked.append(_problem(
            "generation",
            f"the simulator's input-files query did NOT run: {e} Next: nothing about the "
            ".vast changes this -- the sample below is the search space's own expansion, "
            "which needs no container, but whether a world made of several files brings "
            "all of them is unanswered until a command can run in one.",
            severity="unchecked"))
    except Exception as e:  # noqa: BLE001 - a check the linter missed; report it
        return {"valid": False,
                "problems": [_problem("generation", _message_with_next_step(e))],
                "configs": 0, "runs_per_config": 0, "total_trials": 0, "jobs": 0}

    problems = list(unchecked)
    if sample["infeasible"]:
        listed = "; ".join(f"{item['name']} {item['params']}"
                           for item in sample["infeasible"])
        # Still an advisory when the whole sample failed, and deliberately: this sample is
        # a handful of draws, so "none of 4 composed" is weak evidence about a space that
        # is merely mostly infeasible -- refusing the campaign would block a search whose
        # needle is real but rare. It is said in stronger words, and the run-time guard is
        # what acts on evidence: a campaign that measures nothing in two consecutive
        # batches is stopped, having observed batches rather than a sample.
        outlook = (
            "Nothing sampled composes, so as written this campaign may produce nothing "
            "at all; it will be stopped after two batches that measure nothing. Check "
            "the search_space bounds against what the variation plugins accept."
            if sample["composed"] == 0 else
            "The campaign skips such draws and continues, but a high rate here means "
            "much of the search space is infeasible — check the search_space bounds "
            "against the variation's constraints.")
        problems.append(_problem(
            "search-composition",
            f"{len(sample['infeasible'])} of {sample['distinct']} distinct parameter "
            f"set(s) could not be composed: {listed}. {outlook}",
            field="search.search_space", severity="advice"))

    # Counts describe one composed batch, not the whole campaign: how many configs a
    # search ultimately evaluates depends on its budget and on how many draws turn out
    # infeasible, neither of which is knowable before it runs.
    configs = sample["composed"]
    runs_per_config = sample["runs_per_config"]
    return {"valid": not unchecked,
            "problems": (problems + _build_context_advisories(config_path)
                         + _resource_advisories(config_path)
                         + _calibration_role_advisories(config_path)
                         + _liveness_advisories(config_path)),
            "configs": configs, "runs_per_config": runs_per_config,
            "total_trials": configs * runs_per_config,
            "jobs": planned_job_count(sample["execution"], sample["configs"], runs_per_config,
                                      os.path.dirname(os.path.abspath(config_path))),
            "pods": planned_pod_statements(sample["execution"], sample["configs"], runs_per_config,
                                           os.path.dirname(os.path.abspath(config_path)))}
