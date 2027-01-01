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
"""Kubernetes execution backend for the in-cluster campaign controller.

:class:`KubernetesBackend` is the
:class:`~robovast.execution.backends.ExecutionBackend`: it runs **one batch** of a
campaign as Kubernetes Jobs and leaves results at
``<campaign_root>/<config>/<run>/`` so the controller's scoring and store are
backend-agnostic. It runs **inside the service**, which drives each cluster
campaign in-process, on the service's own results volume.

The job-manifest toolkit lives here in :class:`BatchJobRunner` (built only via
:meth:`BatchJobRunner.for_batch`): it composes per-job Kubernetes manifests,
submits/polls/cleans up the Jobs, and writes the per-run job-link manifest.

Per batch it:

1. prepares the batch's config tree straight into ``campaign_root`` (reusing
   :func:`prepare_campaign_configs` and the :class:`BatchJobRunner` manifest building),
2. creates one Kubernetes Job per run and waits for completion. Each Job's init
   container fetches the campaign's inputs from the service's data plane as one tar
   stream, and an uploader container delivers the pod's whole output tree back the same
   way once every container of the pod is done -- so when a Job is complete its results
   are already under ``campaign_root``; then
3. materialises the per-run ``job`` symlinks and records ``_execution/execution.yaml``.

That leaves ``campaign_root`` **complete**, so the backend-agnostic analysis
postprocessing consumes it as one campaign.
``campaign_root`` **is** the campaign: the results volume is its durable home.

Batches of one search campaign share the root and never collide, because the job
names, ``<tag>.params.yaml`` and ``_jobs/<tag>`` are batch-namespaced by ``_job_tag``. A
``_batch_tag`` of ``None`` selects the classic single-batch layout.
"""

import copy
import hashlib
import logging
import os
import re
import shlex
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import yaml
from kubernetes import client

from robovast.common import (get_execution_env_variables, plan_containers,
                             prepare_campaign_configs, scenario_env)
from robovast.common.campaign_data import (KIND_INVALID, KIND_SIZING, PROBE_DIR,
                                           image_is_pullable, record_container_failures,
                                           record_intervention)
from robovast.common.common import get_scenario_parameters
from robovast.common.config import SCENARIO_CONTAINER, job_deadline_seconds
from robovast.common.execution import (COMPAT_VERSION_LABEL, build_job_parameter_documents,
                                       create_job_links, dump_multi_document_yaml,
                                       job_artifact_rel, node_label, plan_keys, pod_keys,
                                       read_job_links, recording_env, resolve_sidecar_image,
                                       run_reset_arguments, sidecar_backend_env,
                                       write_job_links_manifest)
from robovast.common.simulators import SIM_OVERRIDES_MOUNT, SIMULATION_CONTAINER, sim_job_overlay
from robovast.execution.backends import (CampaignConfigError, ExecutionBackend, RunOptions,
                                         refuse_unimportable,
                                         ShareStopped)
from robovast.execution.campaign_archive import job_documents
from robovast.execution.jobs import build_jobs, declared_runs_per_job
from robovast_decode.quantity import to_bytes

from . import pod_access, pod_upload
from .cluster_context import resolve_resources
from .admitted_jobs import AdmittedJobs, running_jobs
from .campaign_job import apply_campaign_pod_policy, campaign_job_manifest, pin_campaign_job
from .cluster_execution import (BLOCKED_GRACE_SECONDS, CONTENDED_GRACE_SECONDS,
                                _label_safe_campaign,
                                previous_container_log, resolve_pull_secret,
                                oom_killed_job_forensics, restarted_job_forensics,
                                scenario_done_marker_written, scenario_ended_job_forensics)
from .kubernetes_gpu import GPU_RESOURCE
from .manifests import (CALIBRATION_JOB_KIND, JOB_KIND_LABEL, MAIN_CONTAINER_NAME,
                        POD_TEMPLATE, SCENARIO_JOB_TTL_SECONDS)
# node_admission imports nothing from this package, so there is no cycle to route around
# by importing late.
from .node_admission import CREATE_ATTEMPT_LIMIT
from .node_admission import CREATED as _ADMIT_CREATED
from .node_placement import job_node_pool

logger = logging.getLogger(__name__)

#: Handed to the NVIDIA container runtime for a GPU container. The load-bearing member is
#: ``graphics``: it is what injects ``/dev/dri``, ``libEGL_nvidia`` and the glvnd ICD, and
#: without it the container gets the device but no way to render on it -- which is not an
#: error anywhere, just a job that quietly renders in software many times slower. ``all``
#: rather than an explicit list so one ``.vast`` key means the same thing here as it does
#: to Docker, which takes exactly this.
GPU_DRIVER_CAPABILITIES = "all"

def pull_policy_for(image_ref: str) -> str:
    """The ``imagePullPolicy`` a container running *image_ref* must carry.

    ``IfNotPresent`` for a digest-pinned ref, ``Always`` for anything else, and **always
    written out** -- never left to Kubernetes' default, which is the trap this exists to
    close. That default is ``IfNotPresent`` *except* for a ``:latest`` tag, where it
    silently becomes ``Always``; the campaign image is a floating ``:latest`` in the
    ordinary case, so under that default every container of every scenario pod would
    re-contact the registry on every start even though the node already has the image.

    Every container of every pod in a batch is then one registry round trip, all delivered
    in one instant, against a kubelet whose image-pull limiter defaults to five per second
    (``registryPullQPS``, burst ten). The pulls past the burst come back
    ``ErrImagePull: pull QPS exceeded`` -- not a blip but arithmetic, on every batch.

    The policy follows the ref rather than being chosen: a digest names the bytes, so
    "if not present" cannot serve anything stale, while a tag can be re-pushed under us
    and must be re-checked. That is why pinning (:meth:`BatchJobRunner._pin_image_refs`)
    is the half that does the work -- this half only stops the answer depending on
    whether the tag happens to read ``latest``.
    """
    return "IfNotPresent" if "@sha256:" in (image_ref or "") else "Always"


def _instance_type_command(cluster_config) -> str | None:
    """The provider's shell line for recording the node's instance type, or ``None``.

    Each cluster config implements ``get_instance_type_command`` — GCP and Azure query
    their metadata service for the machine type, bare-metal providers report the
    architecture. Best-effort: a provider that does not implement it (the base class
    raises) simply records no instance type, because sysinfo collection must never be the
    reason a campaign fails.

    .. todo::

       Only the ``uname -m`` implementations (rke2, minikube) have been exercised. The
       GCP and Azure commands query a cloud metadata service and are **untested** —
       verify the recorded ``instance_type`` on a real run on each before relying on it
       (a wrong URL or response shape would silently record an empty string).
    """
    try:
        return cluster_config.get_instance_type_command()
    except (NotImplementedError, AttributeError):
        logger.debug("cluster config %s records no instance type",
                     type(cluster_config).__name__)
        return None


#: The variable :func:`_run_output_dir_env` stamps on a job's containers.
RUN_OUTPUT_DIR_ENV = "RUN_OUTPUT_DIR"
#: The campaign root as a job's pod sees it.
_POD_CAMPAIGN_ROOT = "/out"


def _run_output_dir_env(job) -> tuple:
    """``RUN_OUTPUT_DIR``: where this job's run writes its results, for a job of one run.

    ``/out`` is the pod's campaign root and ``OUTPUT_DIR`` is a per-*job* subdir, so neither names the
    place this run's results land -- ``/out/<config>/<run>``, which scenario_execution derives from
    the run's parameter document. A process the scenario merely *launched* (a simulator brought up
    by a ROS launch file, say) therefore needs it named to drop a per-run artifact: writing to
    ``/out`` collides across runs, since every pod mirrors its ``/out`` into the same campaign prefix.

    A job of several items has no one directory to name, so the variable is left out rather than
    made wrong. Such a job runs the stepped shape, where nothing is launched: the simulator is in
    scenario-execution's process and is told each run's directory on ``reset()``.
    """
    if len(job.items) != 1:
        return ()
    return ((RUN_OUTPUT_DIR_ENV, f"{_POD_CAMPAIGN_ROOT}/{job.first.key}"),)


def run_of_output_dir(value) -> "tuple[str, int] | None":
    """``(config_name, run_number)`` of the run a ``RUN_OUTPUT_DIR`` value names.

    The inverse of :func:`_run_output_dir_env`, beside it so the two agree on one layout:
    a Job's name is a Kubernetes name and says nothing about its run, while this variable is
    the backend's own statement of it. ``None`` for a value of another shape. A calibration
    probe carries one of its own that names no run, and is told apart by its kind, not here.
    """
    prefix = f"{_POD_CAMPAIGN_ROOT}/"
    if not isinstance(value, str) or not value.startswith(prefix):
        return None
    config_name, _, run = value[len(prefix):].rpartition("/")
    if not config_name or not run.isdigit():
        return None
    return config_name, int(run)


def _merge_env(entries: list, values: dict) -> None:
    """Set each of *values* on a container's ``env`` list, replacing any entry of that name.

    Not an append: a name already on the list would then appear twice, and which one the
    kubelet applies is left to ordering rather than stated. Replacing in place gives the
    manifest one entry per name, which is also what a reader of `kubectl get job -o yaml`
    needs in order to tell what the container will actually see.
    """
    by_name = {e.get('name'): e for e in entries if isinstance(e, dict)}
    for name, val in values.items():
        name = str(name)
        if name in by_name:
            by_name[name]['value'] = str(val)
        else:
            entry = {'name': name, 'value': str(val)}
            by_name[name] = entry
            entries.append(entry)


def probe_tag(node_id: str) -> str:
    """The file/tag stem for a node's calibration probe.

    Derived from the node's identity hash, so it names no machine -- the same reason the
    identity label exists -- and is stable, so a re-run finds the same file.
    """
    return f"probe-{node_id}"


#: The env var carrying extra flags to the scenario runner; the entrypoint appends it to the
#: command line verbatim.
SCENARIO_PARAMS_ENV = "SCENARIO_EXECUTION_PARAMETERS"

#: What makes a probe report on the scenario runner itself. See
#: :data:`~.node_calibration.PROBE_TICK_REFUSE_RATIO` for what the resulting file is used for.
TICK_LOG_FLAG = "--tick-log"


def probe_manifest(base: dict, *, job_name: str, params_file: str, output_dir: str,
                   display_name: str) -> dict:
    """A calibration probe's manifest, from the manifest a real job of this batch would use.

    Derived rather than built, because the measurement is only worth anything if the probe
    runs what the campaign runs -- same image, same containers, same scenario, same declared
    resources. Four things differ **in what the pod runs**, and nothing else does:

    * the Job's **name**, since it is not one of the batch's jobs;
    * ``SCENARIO_PARAMETER_FILE``, pointing at the probe's own document, whose ``_output_dir``
      keeps the scenario's results out of the run tree;
    * ``OUTPUT_DIR``, which keeps the job artifacts -- the monitor CSVs this exists to read --
      out of it too;
    * ``RUN_OUTPUT_DIR``, which keeps what a **sidecar** writes per run out of it: a
      simulator's recording and pose record resolve against this variable and nothing else
      (see :func:`_run_output_dir_env`), so a probe that inherited the job's value wrote the
      simulator's records of the probe into ``/out/<config>/<run>`` -- a campaign result that no
      trial produced, overwritten only if that run happened to be scheduled later;
    * :data:`TICK_LOG_FLAG` on :data:`SCENARIO_PARAMS_ENV` -- the one difference that adds
      something rather than isolating something, and the reason it is confined to the probe:
      it is per-tick instrumentation on the trial's hot path, and the run that has to be
      validated is the one deciding the allocation.

    All three output overrides are needed: each governs a different part of what a job
    writes, and changing fewer leaves the probe writing into a real campaign run directory.

    Rewritten across **every** container, not only the main one: the sidecars are handed the
    same extra env, and a sidecar still writing to the old ``OUTPUT_DIR`` would put the
    simulator's and the system under test's own CSVs -- the two that matter most here -- back
    into the run tree.

    Beside those four, two pieces of **identity**, which no container reads and which
    therefore leave the measurement untouched:

    * the :data:`~.manifests.JOB_KIND_LABEL` label, on the Job and on the pod template, so
      every reader can tell a probe from a trial without matching on its name;
    * its own ``job-name-full``, because the deepcopy would otherwise hand the probe the
      display label of the job it was derived from -- putting a second row with job 0's name
      into every listing, indistinguishable from the real one.
    """

    manifest = copy.deepcopy(base)
    meta = manifest.setdefault("metadata", {})
    meta["name"] = job_name
    # ``setdefault`` on both levels: a minimal base manifest (an offline emit, a test) carries
    # neither key, and this is metadata rather than a container edit, so there is nothing to
    # refuse over.
    meta.setdefault("labels", {})[JOB_KIND_LABEL] = CALIBRATION_JOB_KIND
    template_meta = manifest["spec"]["template"].setdefault("metadata", {})
    template_meta.setdefault("labels", {})[JOB_KIND_LABEL] = CALIBRATION_JOB_KIND
    template_meta.setdefault("annotations", {})["job-name-full"] = display_name
    spec = manifest["spec"]["template"]["spec"]
    overrides = {"SCENARIO_PARAMETER_FILE": params_file, "OUTPUT_DIR": output_dir,
                 "RUN_OUTPUT_DIR": output_dir}
    for container in list(spec.get("containers") or []) + list(spec.get("initContainers") or []):
        for entry in container.get("env") or []:
            if entry.get("name") in overrides and "value" in entry:
                entry["value"] = overrides[entry["name"]]
            # `--tick-log` on the PROBE only. It is per-tick instrumentation on the trial's
            # hot path, and the run it has to validate is the one that decides the
            # allocation -- so campaign runs keep it off and pay nothing for it. Appended
            # rather than assigned: a campaign may already be passing flags of its own.
            if entry.get("name") == SCENARIO_PARAMS_ENV and "value" in entry:
                if TICK_LOG_FLAG not in (entry["value"] or ""):
                    entry["value"] = f"{entry['value']} {TICK_LOG_FLAG}".strip()
    # ... and added where the campaign passed none, since there is then no entry to append to.
    for container in spec.get("containers") or []:
        env = container.setdefault("env", [])
        if not any(e.get("name") == SCENARIO_PARAMS_ENV for e in env):
            env.append({"name": SCENARIO_PARAMS_ENV, "value": TICK_LOG_FLAG})
        break
    # A probe is one run, also when the job it derives from held several and so named no
    # run directory: every container that got the job's OUTPUT_DIR gets the probe's
    # RUN_OUTPUT_DIR too, or a sidecar's per-run records fall into the job's directory.
    for container in spec.get("containers") or []:
        env = container.get("env") or []
        names = {e.get("name") for e in env}
        if "OUTPUT_DIR" in names and "RUN_OUTPUT_DIR" not in names:
            env.append({"name": "RUN_OUTPUT_DIR", "value": output_dir})
    return manifest


def _bootstrap_role(container_name: str, roles=()) -> str:
    """Which bootstrap figure *container_name* takes.

    The declared ROLE decides where there is one, the container's name otherwise -- the same
    precedence :func:`calibrated_resources` applies, and for the same reason: a stack that
    bundles its own simulator serves the simulation role from its ``sut`` container.
    """
    from robovast.common.config import CONTAINER_ROLES  # noqa: PLC0415

    for role in (roles or ()):
        if role in CONTAINER_ROLES:
            return role
    return container_name


def _with_bootstrap(declared: dict, container_name: str = None, roles=()) -> dict:
    """*declared* as-is, or the bootstrap figures where it says nothing.

    Reached whenever a container has no measurement yet -- the probe itself, every job on a
    node still being measured, and every job on a node whose probe was refused. Under
    ``sizing: fixed`` the declaration is always there and this returns it untouched.

    **The limit is written explicitly, never left empty.** ``POD_TEMPLATE`` reads
    ``AVAILABLE_CPUS`` and ``AVAILABLE_MEM`` from ``resourceFieldRef: limits.cpu`` /
    ``limits.memory``, and the downward API substitutes the NODE's allocatable for an empty
    limit -- so a container would be told it has the whole machine, and ``/dev/shm``, sized
    from the same place, would turn an overrun into a SIGBUS with no reason attached. A
    wrong answer that looks right.
    """
    from .node_calibration import bootstrap_sizing  # noqa: PLC0415

    if (declared or {}).get("cpu") and (declared or {}).get("memory"):
        return declared
    cpu, memory = bootstrap_sizing(_bootstrap_role(container_name, roles))
    out = dict(declared or {})
    out.setdefault("cpu", cpu)
    out.setdefault("cpu_limit", out.get("cpu_limit") or cpu)
    out.setdefault("memory", memory)
    out.setdefault("memory_limit", out.get("memory_limit") or out["memory"])
    return out


def calibrated_resources(declared: dict, container_name: str, node_figures, roles=(),
                         bootstrap: bool = False, settings=None) -> dict:
    """*declared* re-sized for one node, or unchanged when that node is not calibrated yet.

    *settings* is the container's resolved calibration -- ``size_on`` having already chosen
    the statistic upstream, so what arrives here is one measured figure per resource and this
    function only has to place it. ``limit`` decides whether the ceiling follows the request
    or stays where it was declared.

    **CPU takes the measured figure; memory takes the measured maximum.** Both with their own
    headroom, both clamped to what the author declared, because calibration sizes a node's
    jobs *down* to what they need and has no business raising a ceiling someone set.

    **What ``limit: request`` buys is an IDENTICAL budget in every run, not a counter that
    reads zero.** A container sized at its own measurement sits against that measurement, so
    it throttles a little in most runs. That is what a tight, measured ceiling looks like and
    not by itself evidence of harm: ``run_validity_view`` reports ``quota_bound`` and
    ``throttle_ratio`` per run, and comparing those runs' realtime factor and verdicts with
    the rest is how to check whether the throttling changed anything a campaign measures.

    The property being protected is that the allocation is the same on every run of a node,
    so it cannot become a hidden variable between them. Sizing for a counter of zero instead
    would mean padding the largest container well beyond its measurement, which hands back
    much of the density that measuring exists to find.

    **A probe is judged far more strictly, and that is the asymmetry to keep in view.** It is
    refused outright for throttling past what its own statistic absorbs (see
    :func:`~.node_calibration.probe_refuse_ratio`), because a probe clipped while measuring
    reports its ceiling rather than its demand -- and a campaign sized from that would inherit
    it on every later run.

    The two resources are not symmetric and the asymmetry is the reason memory is read at the
    maximum whatever the role: exceeding a CPU reservation slows a container, exceeding a
    memory one kills it.
    """
    figures = (node_figures or {}).get(container_name)
    if not figures:
        return _with_bootstrap(declared, container_name, roles) if bootstrap else declared

    from .node_calibration import MIN_CPU, MIN_MEMORY  # noqa: PLC0415

    settings = settings or {}
    headroom = settings.get("headroom") or {}
    # What an author stated, over the built-in floor for this container's role. Both are floors
    # and the larger wins; the declared ceiling still wins over either.
    floor = settings.get("min") or {}
    # The bootstrap is the BASE on this path too, not only where no figures exist. Only the
    # measured resources are overwritten below, so everything else -- memory where the probe
    # could not read it, and the ceiling under `limit: declared` -- has to come from
    # somewhere. Under `sizing: calibrated` `declared` is empty by definition, so building on
    # it alone leaves a container with no limit at all: the downward API then substitutes the
    # NODE's allocatable, the run is told it has the whole machine, and `/dev/shm` follows.
    out = dict(_with_bootstrap(declared, container_name, roles) if bootstrap else declared)
    ceiling = _declared_cores(declared) or _declared_cores(out)

    cores = figures.get("cores")
    if cores:
        cpu = max(MIN_CPU, float(floor.get("cpu") or 0),
                  round(cores * float(headroom.get("cpu") or 1.0), 3))
        out["cpu"] = min(cpu, ceiling) if ceiling else cpu
        if settings.get("limit") == "request":
            # Request == limit: the container never throttles, and its budget is the same in
            # every run of the campaign. What the system under test needs, and what makes a
            # clipped plan impossible rather than merely unlikely.
            out["cpu_limit"] = out["cpu"]
        else:
            # The ceiling stays where the author -- or the bootstrap -- put it: a soft limit
            # is what lets a burst through, and calibration is about the reservation.
            out.setdefault("cpu_limit", declared.get("cpu_limit") or declared.get("cpu"))

    peak_bytes = figures.get("memory_peak")
    if peak_bytes:
        sized = _memory_reservation(peak_bytes, float(headroom.get("memory") or 1.0))
        # The floors first, then the ceiling. A measurement below what a container needs to
        # exist is the one thing this cannot detect for itself -- the probe reports a number,
        # not whether its run got far enough for that number to mean anything -- and unlike
        # CPU the cost of being wrong is the run rather than its speed.
        sized = max(sized, MIN_MEMORY, to_bytes(floor.get("memory")) or 0)
        declared_bytes = _declared_bytes(declared) or _declared_bytes(out)
        if declared_bytes:
            sized = min(sized, declared_bytes)
        out["memory"] = str(sized)
        # Memory request == limit for every role. A soft memory ceiling buys nothing: a
        # container that exceeds its limit is killed rather than slowed, so "allowed to burst"
        # means "allowed to die", and the only safe reading of a measurement is one the
        # container is actually held to.
        out["memory_limit"] = out["memory"]
    return out


def _memory_reservation(peak_bytes: float, headroom: float) -> int:
    """*peak_bytes* with headroom, rounded up the way a reservation is written.

    Reuses ``advice``'s granularity and rounding rather than repeating the arithmetic: it is
    already the authority for memory sizing and reads the very counter this figure came from.
    """
    from robovast.results_processing.advice import (  # noqa: PLC0415
        MEM_GRANULARITY_BYTES, ceil_to)

    return int(ceil_to(peak_bytes * headroom, MEM_GRANULARITY_BYTES))


def _declared_bytes(declared: dict):
    """The memory ceiling *declared* states, in bytes, or ``None``."""
    from .kube_client import parse_resource  # noqa: PLC0415

    raw = (declared or {}).get("memory_limit") or (declared or {}).get("memory")
    if raw is None:
        return None
    try:
        return int(parse_resource(str(raw)))
    except Exception:  # noqa: BLE001 - an unparseable ceiling is no ceiling
        return None


def _declared_cores(declared: dict):
    """The container's declared CPU ceiling in cores, or ``None`` when it has none.

    ``cpu_limit`` when the author split request from limit, otherwise ``cpu`` -- which is what
    the limit equals when they did not. Unreadable returns ``None``, so an exotic per-cluster
    form leaves calibration exactly as it was rather than clamping against a number that is
    not one.
    """
    from robovast_decode.quantity import to_cores  # noqa: PLC0415

    raw = declared.get("cpu_limit") or declared.get("cpu")
    if not raw:
        return None
    try:
        return to_cores(raw)
    except (TypeError, ValueError):
        return None


def stamp_resources(spec: dict, resources: dict) -> None:
    """Put *resources* on one container spec as separate requests and limits.

    ``cpu_limit`` / ``memory_limit`` are the ceiling and default to the reservation, which is
    what every campaign declared before they existed and keeps those manifests byte-identical.

    The two are stamped in one place for both the main container and the sidecars so they
    cannot drift: the request is what the cluster packs by -- and what RoboVAST's own
    admission measures a job with, via the rendered manifest -- while the limit only decides
    when the kernel starts throttling. Getting that backwards would either over-admit (pack by
    a ceiling nothing reserves) or throttle a container that reserved room it is not allowed to
    use.

    **Neither may be left empty.** ``POD_TEMPLATE`` reads ``AVAILABLE_CPUS`` / ``AVAILABLE_MEM``
    from ``resourceFieldRef: limits.cpu / limits.memory``, and the downward API substitutes the
    NODE's allocatable for an unset limit -- so a scenario would size itself to the whole
    machine and be wrong in a way that looks right.
    """
    res = spec.setdefault('resources', {})
    requests = res.setdefault('requests', {})
    limits = res.setdefault('limits', {})
    for key, limit_key in (('cpu', 'cpu_limit'), ('memory', 'memory_limit')):
        request = resources.get(key)
        if not request:
            continue
        limit = resources.get(limit_key) or request
        requests[key] = str(request)
        limits[key] = str(limit)


def _short_job_name(campaign: str, config_name: str, run_number: int) -> str:
    """Create a short Kubernetes job name (max 63 chars) for campaign-id-config-run.

    Format: <name6>-<HHMMSScc>-<config6chars><sha256_16chars>-<run_number>
    - campaign: "<name>-2026-02-27-14113025"
        -> name prefix: first 6 lowercase alphanumeric chars of <name>
        -> time suffix: last 8 chars of timestamp (HHMMSScc) = "14113025"
      e.g. "dynamic_obstacle-2026-02-27-14113025" -> "dynami-14113025"
           "campaign-2026-02-27-14113025"         -> "campai-14113025"
    - config_name: first 8 alphanumeric for readability, rest as 4-char hash for uniqueness
    - run_number: as-is (e.g. 0, 1, ...)
    Labels keep full campaign-id for identifying.
    """
    # Extract "<name>" from "<name>-YYYY-MM-DD-HHMMSScc" (6-8 digit tail)
    ts_match = re.search(r'\d{4}-\d{2}-\d{2}-(\d{6,8})$', campaign)
    hhmmss = ts_match.group(1) if ts_match else campaign[-8:]
    # Strip the timestamp suffix to get the name prefix
    raw_name = re.sub(r'-\d{4}-\d{2}-\d{2}-\d{6,8}$', '', campaign) if ts_match else campaign
    name_alpha = re.sub(r'[^a-z0-9]', '', raw_name.lower())[:6]
    # Kubernetes names must start with a letter; fall back to 'r' if name is empty or starts with digit
    if not name_alpha or name_alpha[0].isdigit():
        name_alpha = 'r' + name_alpha[:5]
    run_part = f"{name_alpha}-{hhmmss}"

    # First 6 alphanumeric chars for readability + 16-char SHA-256 for collision-free uniqueness
    config_alpha = re.sub(r"[^a-zA-Z0-9]", "", config_name)[:6].lower()
    config_hash = hashlib.sha256(config_name.encode()).hexdigest()[:16]
    config_part = f"{config_alpha}{config_hash}" if config_alpha else config_hash

    return f"{run_part}-{config_part}-{run_number}"


def pullable_digest(image_id: str | None) -> str | None:
    """A pullable ``repo@sha256:…`` ref from a pod container's ``imageID``, or None.

    Kubernetes reports the exact image a container ran as ``status.imageID`` — usually
    ``registry/repo@sha256:<digest>``, sometimes prefixed (``docker-pullable://…``). We
    keep only refs that carry an ``@sha256:`` digest (a plain local ``sha256:…`` id is
    not pullable and is rejected), stripping any ``scheme://`` prefix.
    """
    if not image_id:
        return None
    ref = image_id.split("://", 1)[-1]
    return ref if "@sha256:" in ref else None


def resolve_image_digest(container_statuses, image: str) -> str | None:
    """The immutable digest ref of the SUT *image* from a run pod's container statuses.

    Prefers the container whose ``image`` matches the resolved SUT tag; falls back to
    any container that yields a pullable digest. Returns None when nothing usable is
    found (an old node, a missing status) — the caller then leaves the image unpinned
    rather than guessing.
    """
    statuses = list(container_statuses or [])
    for match_wanted in (True, False):
        for cs in statuses:
            if match_wanted and getattr(cs, "image", None) != image:
                continue
            digest = pullable_digest(getattr(cs, "image_id", None))
            if digest:
                return digest
    return None


def all_jobs_waiting_for_capacity(remaining, contended) -> bool:
    """Whether NOTHING of this batch can currently run because it is queued.

    True only when every remaining job is *contended* -- waiting its turn for capacity or
    for an image pull the kubelet is rate-limiting, both of which recover on their own. While
    that holds, no run of this campaign can complete, so the per-run no-progress deadline is
    measuring a queue rather than the campaign, and a reader must not return a verdict.

    False while ANY job can run: that job completing is exactly the progress the deadline
    watches for, so the verdict stands.

    False for a job that is *blocked* but not contended -- an image that does not exist, a
    request no node can hold. Those look the same in ten minutes as in one, and hiding them
    behind a queue that does not exist is how a dead campaign gets a health certificate.

    False when the probe could not read the cluster (``contended`` is None): unknown is not
    "queued", and treating it as such would silence the deadline exactly when the cluster is
    unreadable.
    """
    if not remaining or not contended:
        return False
    return all(job in contended for job in remaining)


#: See :attr:`BatchJobRunner._campaign_node`.
_NOT_RESOLVED = object()


class BatchJobRunner:
    """Build, submit and clean up the Kubernetes Jobs for **one** batch.

    Constructed only via :meth:`for_batch` from a pre-built ``campaign_data``
    (the controller has already composed it). Runs in the service, whose results volume
    holds the campaign; the Kubernetes client uses the in-cluster service account.
    Building manifests touches no API; only :meth:`run_batch_in_pod` does.
    """

    #: The nodes this batch wrote a probe parameter document for. The node set is live, so
    #: the list read when the probes start is not necessarily the one the documents were
    #: written from, and a probe is only started for a node in both. A class attribute for
    #: the reason below: every construction path has it, and one that wrote no documents
    #: starts no probes.
    _probe_nodes_written: "tuple[str, ...]" = ()

    #: The process-wide admission queue, or ``None`` for "create every job at once".
    #: A class attribute so that every construction path has it -- ``for_batch`` sets it, and
    #: the offline callers that build a bare runner (manifest emit, ``vast prepare``, the
    #: tests) inherit the old behaviour without having to know the queue exists.
    admission = None

    #: Cooperative-stop signal, set by :meth:`for_batch`. Class-level default so a
    #: runner built another way (offline manifest emit, tests) has no stop wired.
    _state = None

    #: Called once this batch's configurations are staged, set by :meth:`for_batch`.
    #: Class-level default for the same reason as ``_state``: a runner built another way
    #: stages nothing anybody is waiting on.
    on_configs_staged = None

    #: SUT image ref and the immutable digest captured from the run pods; class-level
    #: defaults so a runner built another way (offline manifest emit, tests) is safe.
    image = None
    _resolved_image_digest = None
    _resolved_image_digests: dict = {}

    #: Effective per-Job ``activeDeadlineSeconds`` and the set of Jobs already logged
    #: as hard-killed on it. Class-level defaults for runners not built via
    #: :meth:`for_batch`.
    _deadline_seconds = None
    _deadline_killed = frozenset()
    #: ``(job, container)`` pairs already recorded as killed at a measured figure. A kill can
    #: be seen on more than one poll, and through the restart path as well as the pod's end.
    _sizing_recorded = frozenset()
    #: Nodes whose probe this batch cancelled because it had no job left to place (see
    #: :meth:`drop_probes_with_no_work_left_to_size`). Still held, and still unmeasured,
    #: but not for a reason that says anything about whether the node CAN be measured.
    _probes_cancelled = frozenset()

    #: How long a batch tolerates jobs stuck unable to start (image pull / config
    #: error) before failing with the Kubernetes reason. The shared value, because the
    #: rollout wait and the image-build status read make the same trade -- see
    #: :data:`~.cluster_execution.BLOCKED_GRACE_SECONDS`.
    _BLOCKED_GRACE_SECONDS = BLOCKED_GRACE_SECONDS

    #: The longer tolerance for a job that only waits for a busy cluster -- see
    #: :data:`~.cluster_execution.CONTENDED_GRACE_SECONDS`.
    _CONTENDED_GRACE_SECONDS = CONTENDED_GRACE_SECONDS

    #: Jobs already dropped by :meth:`_drop_job` -- a restarted container or a pod that
    #: never started. Either keeps being reported on every poll until its pod is gone, and
    #: deleting a Job is asynchronous, so without this one fault is recorded -- and its
    #: trial discarded -- several times over. It is also the batch's tally of what it
    #: lost, which the end of :meth:`run_batch` reads to tell a flaky cluster from a fault
    #: every job of the batch shares. ``None`` here rather than a set because the class is
    #: populated attribute by attribute (see :meth:`for_batch`) and a mutable class
    #: attribute would be shared by every runner in the process; :meth:`_drop_job`
    #: replaces it with a per-instance set on first use.
    _invalidated = None
    #: Nodes whose probe lost a container, ``{node id: what died}``. Kept because a probe
    #: that CRASHED and one that merely measured badly are refused by different code at
    #: different moments, and only this says which happened: what a dead stack wrote is a
    #: fragment, so the refusal reading it names whichever statistic that fragment fails
    #: rather than the container that died. ``None`` rather than a dict for the reason
    #: given above -- a mutable class attribute would be shared by every runner in the
    #: process -- and :meth:`_fail_on_crashed_probes` replaces it on first use.
    _probe_failures = None
    #: Pods whose scenario container was seen ended while the pod ran on, ``{pod name:
    #: monotonic time first seen}``, and the pods already found to hold its done marker.
    #: ``None`` and an empty frozenset for the reason given for ``_invalidated``; see
    #: :meth:`_scenarios_ended_without_marker`.
    _scenario_ended_seen = None
    _done_marker_found = frozenset()
    #: How long after a scenario container is seen ended its pod is asked for the done
    #: marker. The marker is written before the container ends, so this only spares a pod
    #: on its way out -- uploader done, pod not yet ``Succeeded`` -- an exec.
    _MARKER_CHECK_GRACE_SECONDS = 5.0
    #: How often a batch that is blocked repeats why, so a long wait for
    #: capacity stays visible in the log instead of scrolling past.
    _BLOCKED_LOG_INTERVAL_SECONDS = 60.0

    #: The campaign's job node id once :meth:`_campaign_node_id` has resolved it, ``None`` for
    #: a campaign that is not confined. The sentinel marks "not asked yet", because ``None``
    #: is itself an answer. Class-level default for runners not built via :meth:`for_batch`.
    _campaign_node = _NOT_RESOLVED

    @classmethod
    def for_batch(cls, *, campaign_data, campaign_id, batch_tag, runs, cluster_config,
                  namespace, image, kube_context=None, log_tree=False, state=None,
                  built_images=None, image_digest_cache=None, admission=None,
                  image_label_cache=None, build_lock_cache=None,
                  on_configs_staged=None, sidecar_image=None, images_fixed=False):
        self = cls()
        self.on_configs_staged = on_configs_staged
        # The process-wide admission queue, or None. None means "create every job at once",
        # which is what every offline caller (manifest emit, `vast prepare`, the tests) needs.
        self.admission = admission
        self.cluster_config = cluster_config
        self.namespace = namespace
        # Used only for resolve_resources() (per-cluster resource lists); the
        # Kubernetes API client uses in-cluster config (see _ensure_k8s_initialized).
        self.kube_context = kube_context
        self.log_tree = log_tree
        # Cooperative-stop signal; ``None`` for offline callers (manifest emit, tests).
        self._state = state

        self.campaign = campaign_id
        self.campaign_data = campaign_data
        self.configs = campaign_data.get("configs", [])
        self.num_runs = runs
        # The SUT image ref the run pods use; captured back as an immutable digest
        # after the batch runs (see run_batch_in_pod) so the campaign records the
        # exact image the runs recorded their bags with.
        self.image = image
        self._resolved_image_digest = None
        #: Outstanding calibration probes, ``{job key: node id}``. Kept apart from the
        #: batch's own jobs so a probe never reaches ``get_remaining_jobs`` alongside them.
        self._probes: "dict[str, str]" = {}
        #: This campaign's calibration, fetched once per batch. Held here rather than asked
        #: of the queue on each lookup, because the queue serves it under the lock it holds
        #: while draining -- see :meth:`_node_figures`.
        self._calibration = None
        self._resolved_image_digests = {}
        # The campaign's sidecar, fixed to a digest by the service before its first pod
        # (``RunOptions.sidecar_image``); the deployment's own ref for a runner built without
        # a campaign behind it. _pin_image_refs fixes whichever it is before any manifest.
        self._sidecar_image = sidecar_image or resolve_sidecar_image()
        self._registry_ca_file = None
        # ``None`` ⇒ classic single-batch layout; the controller sets
        # a tag per search batch so jobs, param files and `_jobs/<tag>` don't collide.
        self._batch_tag = batch_tag

        execution_params = campaign_data.get("execution", {}) or {}
        #: ``fixed`` or ``calibrated`` -- see ``ExecutionConfig.sizing``. Read once here so
        #: the sizing path does not have to reach back into the campaign document, and so a
        #: runner built for an offline emit (which has no campaign) defaults to ``fixed``.
        # Inferred where the file does not say, by the same rule the model applies: what
        # reaches a backend is the PARSED YAML rather than the validated model, so reading
        # the key alone made every campaign that declared nothing run as `fixed` -- the
        # opposite of what declaring nothing asks for, and silently.
        from robovast.common.config import infer_sizing  # noqa: PLC0415
        self.sizing_mode = infer_sizing(execution_params)
        self.pre_command = execution_params.get("pre_command")
        self.post_command = execution_params.get("post_command")
        self.run_as_user = execution_params.get("run_as_user", 1000)

        # Declared before anything may reach the cluster: _pin_image_refs below asks the
        # registry, which needs these to exist. They stay None for every offline caller
        # (manifest emit, tests), whose _ensure_k8s_initialized finds no kubeconfig.
        self.k8s_client = None
        self.k8s_batch_client = None
        self.k8s_api_client = None
        self._k8s_initialized = False

        # One container plan, shared with exec_in_container.
        self.plan = plan_containers(execution_params, images=built_images,
                                    explicit_main=image)
        # Before anything is put in a manifest: every ref these pods will run, resolved
        # to the bytes it names right now. Shared across the campaign's batches by the
        # backend, so a sweep asks the registry once and not once per batch.
        # Shared across the campaign's batches for the same reason the digest cache is: the
        # labels of a ref cannot change between two batches of one campaign, and asking the
        # registry per batch would put a round trip in front of every one of a sweep's.
        self._image_label_cache = {} if image_label_cache is None else image_label_cache
        # Shared with the backend for the same reason as the two caches above, and for one
        # more: the backend is asked for a campaign's locks after the batch, when no runner
        # is alive, and only a runner holds the registry credentials to read them.
        self._build_lock_cache = {} if build_lock_cache is None else build_lock_cache
        self._pin_image_refs(image_digest_cache, images_fixed=images_fixed)
        # Immediately after the pin and before any manifest is written, so the verdict is
        # about the exact bytes the pods will run and no pod is created if it fails.
        self._check_image_compat()
        # Once per campaign, not per job: a `list_node()` per job would add an API call to
        # every one of a sweep's runs to answer a question whose answer cannot change
        # between them.
        self._discover_gpu_support()
        # Builds self.manifest and sets self.env.
        self.manifest = self.get_job_manifest(
            self.plan.main.image or image,
            self.plan.main.resources or {},
            execution_params.get("env", []),
            self.run_as_user,
        )
        # Always cap a Job's wall-clock time so a scenario that never shuts itself
        # down is force-killed by Kubernetes (``DeadlineExceeded``) instead of hanging
        # the campaign forever. ``execution.timeout`` is one run's budget, so this is the
        # deadline of a Job of one run; each Job's manifest sets it again for the runs it
        # holds (``create_job_manifest``).
        # The figure comes from ``common.config`` because the campaign status derives its
        # stall threshold from the same declaration -- were the two to diverge, a Job could
        # be killed while the status still called it healthy.
        self._deadline_seconds = job_deadline_seconds(execution_params)
        self.manifest["spec"]["activeDeadlineSeconds"] = self._deadline_seconds
        # Pod-level, so it has to be decided across every container of the plan rather
        # than inside get_job_manifest -- which sees only the main container and would
        # therefore lose the case that matters most, a GPU on the simulation sidecar.
        self._apply_pod_gpu_runtime()
        # Jobs already logged as hard-killed on the deadline, so the wait loop warns
        # once per job rather than every poll.
        self._deadline_killed = set()

        return self

    def _ensure_k8s_initialized(self):
        """Initialise Kubernetes clients from the in-cluster service account."""
        if self._k8s_initialized:
            return
        from .kube_client import load_kube_config  # pylint: disable=import-outside-toplevel

        # In-cluster in the service pod; host kubeconfig for host-side dry-runs / tests.
        load_kube_config(context=self.kube_context)
        self.k8s_client = client.CoreV1Api()
        self.k8s_batch_client = client.BatchV1Api()
        self.k8s_api_client = client.ApiClient()
        self._k8s_initialized = True

    # -- manifest toolkit ---------------------------------------------------

    def replace_template(self, elem, tmpl, idx):
        if isinstance(elem, dict):
            for key, value in elem.items():
                elem[key] = self.replace_template(value, tmpl, idx)
        elif isinstance(elem, list):
            for i, item in enumerate(elem):
                elem[i] = self.replace_template(item, tmpl, idx)
        elif isinstance(elem, str):
            elem = elem.replace(tmpl, str(idx))
        return elem

    def _job_tag(self, index: int) -> str:
        """Flat, slash-free job tag for job *index*, namespaced by the batch when set.

        Used for the (globally unique, K8s-safe) job name and the
        ``<tag>.params.yaml`` file, so these never collide across batches.

        **The batch tag is flattened, because it is not always flat.** A batch whose
        parameter sets ask for different repetition counts is tagged ``batch-<n>/reps-<k>``
        -- the grouping is real and the slash belongs in ``_jobs/``, where it is a directory
        (see :meth:`_job_artifact_path`). It cannot survive here: this tag names a *file*,
        where the slash became an unmade directory and the campaign died on
        ``_transient/batch-1/reps-3-job-0.params.yaml`` before its first run, and a
        Kubernetes Job, where a slash is not a legal DNS-1123 label. This method promised
        "flat, slash-free" and left it to its caller to be true; only a campaign with
        non-uniform repetitions ever made it false.
        """
        if not self._batch_tag:
            return f"job-{index}"
        # Replaced rather than stripped, so ``batch-1/reps-3`` and ``batch-1/reps-5`` stay
        # distinct -- they are different jobs and this tag is what keys them apart.
        return f"{self._batch_tag.replace('/', '-')}-job-{index}"

    def _job_artifact_path(self, index: int) -> str:
        """Path of the job's artifact dir under ``_jobs/`` (no leading ``_jobs/``).

        Nested ``<batch>/job-<idx>`` when batched (matching the local layout), else
        flat ``job-<idx>``. This is the symlink target base used by ``job_links``.
        """
        return job_artifact_rel(index, self._batch_tag)

    def _build_job_manifest(self, *, job_short_name, job_full_name, item_tag,
                            sim_overlay=None, node_figures=None,
                            total_jobs, init_cmd, extra_main_env=()):
        """Assemble a job manifest.

        The callers differ only in job naming, the initContainer fetch command, and
        a few extra env vars (``extra_main_env``); everything else (volumes, the init
        container, the main container env, the secondary containers, the file agent, the
        uploader) is identical and lives here.
        """
        job_manifest = copy.deepcopy(self.manifest)

        self.replace_template(job_manifest, "$JOB_NAME", job_short_name)
        self.replace_template(job_manifest, "$JOB_FULL_NAME", job_full_name)
        self.replace_template(job_manifest, "$ITEM", item_tag)
        self.replace_template(job_manifest, "$TOTAL_JOB_NUM", str(total_jobs))

        # How every container of this pod reaches the data plane: the address, the
        # campaign id and the campaign's scoped token out of its Secret. Nothing else
        # that reaches storage is ever in a pod.
        access_env = pod_access.campaign_pod_env(self.namespace, self.campaign)

        spec = job_manifest['spec']['template']['spec']
        if node_figures or self._sizing_is_calibrated():
            # The MAIN container too, not only the sidecars. Its resources were stamped once
            # onto the base manifest at batch setup, so without this the container running
            # the scenario would be the one container a calibrated node did not re-size --
            # and on the ROS shape that is the scenario, a third of the pod.
            #
            # `node_figures` alone is not the condition, and the difference is the whole
            # first job on every node: before anything is measured there are no figures, so
            # gating on them left the main container with NO resources at all rather than
            # the bootstrap. An empty limit is not merely generous -- POD_TEMPLATE reads
            # AVAILABLE_CPUS/AVAILABLE_MEM from `resourceFieldRef: limits.*`, and the
            # downward API substitutes the NODE's allocatable for an absent limit, so the
            # scenario sizes itself to the whole machine and the probe measures a container
            # that was never bounded.
            main_role = getattr(getattr(self, "plan", None), "main", None)
            main_name = getattr(main_role, "name", None) or SCENARIO_CONTAINER
            declared = {}
            requests = (spec['containers'][0].get('resources') or {}).get('requests') or {}
            if requests.get('cpu'):
                declared['cpu'] = requests['cpu']
            if requests.get('memory'):
                declared['memory'] = requests['memory']
            limits = (spec['containers'][0].get('resources') or {}).get('limits') or {}
            if limits.get('cpu'):
                declared['cpu_limit'] = limits['cpu']
            if limits.get('memory'):
                declared['memory_limit'] = limits['memory']
            # `declared` is empty under `sizing: calibrated`, and that is the case the
            # bootstrap exists for -- so the guard asks whether anything will be produced,
            # not whether anything was written in the file.
            # Looked up under MAIN_CONTAINER_NAME, not under the role: the probe measures
            # what the monitor wrote, and the main container's file is `resource_usage_main`
            # whatever the `.vast` calls the container -- the same mismatch
            # `_probe_container_limits` aliases past. Keyed by the role instead, the lookup
            # misses on every node and the container silently keeps the bootstrap for the
            # whole campaign, which is not a visible failure: it is a container running at a
            # figure nobody chose, throttling against it.
            #
            # The ROLE still decides the statistic and the bootstrap, so it is passed on
            # separately -- falling back to the scenario role, since that is what the main
            # container runs when the `.vast` names no block for it.
            sized = calibrated_resources(declared, MAIN_CONTAINER_NAME, node_figures,
                                         roles=(getattr(main_role, "roles", ())
                                                or (main_name,)),
                                         bootstrap=self._sizing_is_calibrated(),
                                         settings=self._calibration_by_container().get(
                                             MAIN_CONTAINER_NAME))
            if sized:
                stamp_resources(spec['containers'][0], sized)

        # The pull secret for an agent-built experiment image pushed to a private registry
        # (see RegistryConfig), and the campaign nodes' toleration -- the same policy every
        # admitted campaign Job carries.
        apply_campaign_pod_policy(
            spec, resolve_pull_secret(self.cluster_config, self.k8s_client, self.namespace))

        # Hosts the cluster's DNS cannot resolve (ROBOVAST_EXTRA_HOST_ALIASES). This
        # covers what the *pod* resolves; the image pull itself is the node's container
        # runtime, which no pod spec reaches — see BaseConfig.get_host_aliases.
        try:
            host_aliases = self.cluster_config.get_host_aliases()
        except Exception:  # noqa: BLE001 - never block a run on an optional alias list
            logger.warning("could not resolve host aliases for the campaign Job",
                           exc_info=True)
            host_aliases = []
        if host_aliases:
            spec['hostAliases'] = host_aliases

        # Volumes: config (populated by initContainer), out (shared output), dshm (shared /dev/shm),
        # ipc (named sockets between main and secondary containers)
        #
        # `dshm` is mounted into EVERY container of the pod, which is what lets ROS 2's
        # default Fast DDS use its shared-memory transport between the scenario, the sut
        # and the simulator. Without a `sizeLimit` a memory-backed emptyDir is sized from
        # the pod's memory limits -- and a campaign that declares none is therefore handed
        # the whole node's memory as its /dev/shm, charged to whichever container faults
        # the page. Overrunning it kills that container with SIGBUS (exit 135), not with a
        # clean OOMKilled, which is why such a death arrives unexplained. `execution.shm_size`
        # bounds it; unset keeps the previous behaviour so no existing campaign changes.
        dshm = {'medium': 'Memory'}
        shm_size = (self.campaign_data.get('execution', {}) or {}).get('shm_size')
        if shm_size:
            dshm['sizeLimit'] = shm_size
        spec['volumes'] = [
            {'name': 'config', 'emptyDir': {}},
            {'name': 'out', 'emptyDir': {}},
            {'name': 'dshm', 'emptyDir': dshm},
            {'name': 'ipc', 'emptyDir': {}},
            {'name': 'tmp', 'emptyDir': {}},
        ]

        spec['initContainers'] = [
            {
                'name': 'fetch-inputs',
                'image': self._sidecar_image,
                'imagePullPolicy': pull_policy_for(self._sidecar_image),
                'command': ['sh', '-c', init_cmd],
                'env': list(access_env),
                'volumeMounts': [
                    {'name': 'config', 'mountPath': '/config'}
                ],
            }
        ]

        shared_volume_mounts = [
            {'name': 'config', 'mountPath': '/config', 'readOnly': True},
            {'name': 'out', 'mountPath': '/out', 'readOnly': False},
            {'name': 'dshm', 'mountPath': '/dev/shm'},
            {'name': 'ipc', 'mountPath': '/ipc'},
            {'name': 'tmp', 'mountPath': '/tmp'},
        ]

        # Add environment variables and volume mounts to the main (robovast) container
        containers = spec['containers']
        scenario_file_name = os.path.basename(
            self.campaign_data.get('scenario_file', 'scenario.osc')
        )
        if containers:
            if 'env' not in containers[0]:
                containers[0]['env'] = []

            env_vars = get_execution_env_variables(0, item_tag)
            for name, val in env_vars.items():
                containers[0]['env'].append({
                    'name': str(name),
                    'value': "" if val is None else str(val)
                })

            # Add PRE_COMMAND and POST_COMMAND if specified
            if self.pre_command:
                containers[0]['env'].append({'name': 'PRE_COMMAND', 'value': str(self.pre_command)})
            if self.post_command:
                containers[0]['env'].append({'name': 'POST_COMMAND', 'value': str(self.post_command)})
            if self.log_tree:
                containers[0]['env'].append({'name': 'SCENARIO_EXECUTION_PARAMETERS', 'value': '-t'})

            # SCENARIO_FILE / SIMULATION / SCENARIO_MODE, derived from the .vast by the
            # same helper container-exec uses.
            for name, val in scenario_env(self.campaign_data).items():
                containers[0]['env'].append({'name': name, 'value': str(val)})

            # With no simulation sidecar the simulator runs in THIS container (the stepped
            # shape), so the job's own resolved simulator environment belongs here. It goes
            # after `scenario_env` deliberately: that carries the backend's contribution
            # computed once for the campaign, from the campaign's own `sim:` block, and a
            # per-configuration `sim:` axis is exactly what has to win over it. Without this
            # the axis is composed, staged and reported correctly and then never reaches the
            # simulator, so every cell of the sweep runs the campaign's default world.
            if not any(sc.name == SIMULATION_CONTAINER for sc in self.plan.sidecars):
                _merge_env(containers[0]['env'], (sim_overlay or {}).get('env') or {})

            for k, v in extra_main_env:
                containers[0]['env'].append({'name': k, 'value': v})

            containers[0]['volumeMounts'] = shared_volume_mounts

        # Add secondary containers (they receive the same env so a
        # sim/SUT server resolves file-valued reset parameters identically).
        for sc in self.plan.sidecars:
            sc_name = sc.name
            sc_resources = calibrated_resources(
                resolve_resources(sc.resources, self.kube_context), sc_name, node_figures,
                roles=getattr(sc, "roles", ()), bootstrap=self._sizing_is_calibrated(),
                settings=self._calibration_by_container().get(sc_name))
            secondary_env = [
                {'name': 'CONTAINER_NAME', 'value': sc_name},
                {'name': 'SCENARIO_FILE', 'value': scenario_file_name},
            ]
            for k, v in extra_main_env:
                secondary_env.append({'name': k, 'value': v})
            for env_var in self.env:
                if isinstance(env_var, dict):
                    for key, value in env_var.items():
                        secondary_env.append({'name': key, 'value': str(value)})
            # A sidecar with no command runs the scenario-execution server, so the
            # scenario can drive it with remote(). One that declares a command runs that
            # instead -- a simulator, or a stack RoboVAST does not drive. BOTH go through
            # secondary_entrypoint.sh: it sources the ROS overlay, tees stdout into the
            # job's log dir and starts the resource monitor, none of which a container
            # gets when its command is exec'd as the entrypoint. Passing the command by
            # env rather than as argv is what lets the same entrypoint serve both.
            # The backend's own env, for the container the backend describes. scenario_env
            # puts it on the main container, which is only right when the simulator IS the
            # main container (the stepped shape); in the ROS shape it is this sidecar.
            # The job's own resolved values win over the campaign default: a world belongs
            # to a configuration, and this sidecar is running one.
            sc_backend_env = dict(sidecar_backend_env(
                self.campaign_data.get('execution') or {}, sc_name))
            if sc_name == SIMULATION_CONTAINER and sim_overlay:
                sc_backend_env.update(sim_overlay.get('env') or {})
            for key, value in sc_backend_env.items():
                secondary_env.append({'name': key, 'value': value})
            # The simulator's command is the one per-configuration thing in the plan: it
            # names the world. Everything else about this container -- image, resources,
            # packages -- stays campaign-level.
            sc_cmd = sc.command
            if sc_name == SIMULATION_CONTAINER and sim_overlay and sim_overlay.get('command'):
                sc_cmd = sim_overlay['command']
            if sc_cmd:
                secondary_env.append({'name': 'ROBOVAST_CONTAINER_COMMAND',
                                      'value': shlex.join(list(sc_cmd))})
            secondary_spec = {
                'name': sc_name,
                'image': sc.image,
                'imagePullPolicy': pull_policy_for(sc.image),
                # A NATIVE SIDECAR: an init container with restartPolicy Always. That is
                # what ties the pod's lifetime to the scenario rather than to whichever
                # container happens to run longest. As an ordinary container, a sidecar
                # running a simulator never exits -- a simulator has no reason to -- so the
                # Job stayed at 0/1 forever after the scenario had finished and uploaded
                # its results, and the controller polled "1/1 job(s) still running" until
                # something killed it. The command-less sidecars hid this: their
                # scenario-execution server has a --watchdog that ends it when the client
                # disconnects, so `sut` stopped and only `simulation` was left behind.
                #
                # Kubelet starts native sidecars before the regular containers and
                # terminates them after the last one exits, so this also fixes the
                # start-up order for free: the simulator is up before the scenario.
                # Stable since k8s 1.29.
                'restartPolicy': 'Always',
                'command': ['/usr/bin/tini', '--', '/bin/bash',
                            '/config/secondary_entrypoint.sh'],
                'env': secondary_env,
                'resources': {
                    'requests': {},
                    'limits': {},
                },
                'volumeMounts': shared_volume_mounts,
            }
            stamp_resources(secondary_spec, sc_resources)
            self._apply_gpu_to_container(secondary_spec, secondary_env,
                                         self._gpu_request(sc_resources, sc))
            if self.run_as_user is not None:
                secondary_spec.setdefault('securityContext', {})['runAsUser'] = self.run_as_user
            # Appended AFTER fetch-inputs, which is an ordinary init container and
            # therefore runs to completion first -- it is what populates /config, and a
            # sidecar reads secondary_entrypoint.sh from there.
            spec['initContainers'].append(secondary_spec)

        # The uploader: one regular container that delivers what the campaign does not
        # hold of the pod's /out once every container of the pod has written its marker on
        # /ipc. A regular container rather than a post-run step of each, so the tree is
        # walked and sent once and a Job is complete only when its results are home -- the
        # driver's wait loop reads a finished Job as delivered results. It runs the sender
        # from /config, where the pod's inputs bring it. See `uploader_script`.
        spec['containers'].append({
            'name': pod_upload.UPLOADER_CONTAINER,
            'image': self._sidecar_image,
            'imagePullPolicy': pull_policy_for(self._sidecar_image),
            'command': pod_upload.uploader_command(
                self.campaign, [sc.name for sc in self.plan.sidecars]),
            'env': list(access_env),
            'resources': pod_upload.UPLOADER_RESOURCES,
            'volumeMounts': [
                {'name': 'out', 'mountPath': '/out'},
                {'name': 'ipc', 'mountPath': '/ipc'},
                {'name': 'config', 'mountPath': pod_upload.CONFIG_DIR, 'readOnly': True},
            ],
        })
        # The file agent: ships the growth of the run's log and line files and bags to the campaign
        # while the run runs, and signs `done.agent` after its final drain, which the
        # uploader waits for. See `robovast/execution/data/file_agent.py`.
        spec['containers'].append({
            'name': pod_upload.AGENT_CONTAINER,
            'image': self._sidecar_image,
            'imagePullPolicy': pull_policy_for(self._sidecar_image),
            'command': pod_upload.agent_command([sc.name for sc in self.plan.sidecars]),
            'env': list(access_env),
            'resources': pod_upload.AGENT_RESOURCES,
            'volumeMounts': [
                {'name': 'out', 'mountPath': '/out'},
                {'name': 'ipc', 'mountPath': '/ipc'},
                {'name': 'config', 'mountPath': '/config', 'readOnly': True},
            ],
        })
        # A deadline or a stop TERMs every container at once; the uploader's handler
        # delivers what /out holds within this window, so a hard-killed run still lands
        # its evidence.
        spec['terminationGracePeriodSeconds'] = max(
            int(spec.get('terminationGracePeriodSeconds') or 0),
            pod_upload.UPLOAD_TERMINATION_GRACE)

        return job_manifest

    def create_job_manifest(self, job, total_jobs: int, node_figures=None,
                            also_reads=()) -> dict:
        """Create a manifest for one job: its items, one run by default.

        ``/out`` is this pod's emptyDir shaped as the campaign root, delivered to the
        campaign once the pod is done, so each run's results land at
        ``<campaign>/<config>/<run>/`` via its parameter document's ``_output_dir``.
        Job-level artifacts go to a per-job subdir, and the configuration's files are
        staged at ``/config/<deploy path>`` -- where the campaign's own copy would otherwise
        be, so ``/config`` is the view belonging to the cell that is running. The job's
        param file ships in ``_transient/`` and so lands at ``/config/<job-tag>.params.yaml``.

        Everything read off a configuration here is read off the FIRST item's, after
        :meth:`_assert_one_pod` has checked that every item of the job resolves to the same
        pod -- which is what makes the one manifest right for every run the job holds.

        The inputs request names the job's tag, so the pod is sent its own documents and
        no other job's (see :func:`~robovast.execution.campaign_archive.iter_inputs_tar`).
        *also_reads* names further tags whose documents this pod reads -- a calibration
        probe derived from this manifest reads its own parameter document.
        """
        self._assert_one_pod(job)
        job_tag = self._job_tag(job.index)
        params_name, sim_name = job_documents(job_tag)
        sim_overlay = self._sim_overlay(job)
        # The simulator's overrides document ships per job (``<job-tag>.sim.yaml``, unique
        # like the parameter file) but is READ at a fixed path, because a backend builds
        # its command before any job exists and argv cannot expand an environment
        # variable. The whole ``_transient/`` tree lands in ``/config``, so the
        # reconciliation is this one copy.
        sim_rename = (
            f"(cp /config/{sim_name} {SIM_OVERRIDES_MOUNT} 2>/dev/null || true); "
            if sim_overlay["document"] else "")
        # Each configuration's own files, staged where the campaign's copy would have been.
        # Copied per declared path rather than mirroring `<config>/_config/` wholesale,
        # because that directory also holds this cell's RECORDS -- `config.yaml`,
        # `scenario.config`, `sim.config`, `sut.config` -- and `scenario.config` at
        # `/config/scenario.config` is the entrypoint's default parameter file. Composition
        # knows exactly which paths are inputs, so they are named rather than filtered out
        # of a wholesale copy by a list that would have to grow with every new record.
        #
        # Named on the inputs request as `config_file=<config>:<rel>`, and the data plane
        # emits the cell's copy after the campaign's, so the later member wins on
        # extraction.
        staged = [deploy_rel for deploy_rel, _src in (job.first.config.get("_config_files") or [])]
        query = "&".join(
            ["job=" + quote(tag, safe="") for tag in (job_tag, *also_reads)]
            + ["config_file=" + quote(f"{job.first.config_name}:{rel}", safe="") for rel in staged])
        init_cmd = (
            pod_access.fetch_command(f"/campaigns/{self.campaign}/inputs", "/config", query)
            + " && " + (sim_rename.rstrip("; ") or "true"))
        extra_env = (
            ('SCENARIO_PARAMETER_FILE', f"/config/{params_name}"),
            ('OUTPUT_RESULT_PER_SCENARIO', 'true'),
            # Job artifacts land in the nested _jobs/<batch>/job-<idx> layout
            # (matching local), while the K8s job name / param file stay flat
            # (slash-free, globally unique). See _job_artifact_path / _job_tag.
            ('OUTPUT_DIR', f"/out/_jobs/{self._job_artifact_path(job.index)}"),
            ('SCENARIO_OUTPUT_DIR', '/out'),
        ) + _run_output_dir_env(job) + tuple(recording_env(
            self.campaign_data.get("execution") or {}, job.first.config,
            self._vast_dir()).items())
        manifest = self._build_job_manifest(
            job_short_name=_short_job_name(self.campaign, job_tag, job.index),
            job_full_name=f"{self.campaign}-{job_tag}",
            item_tag=job_tag,
            total_jobs=total_jobs,
            init_cmd=init_cmd,
            extra_main_env=extra_env,
            sim_overlay=sim_overlay,
            node_figures=node_figures,
        )
        # The budget is one run's, and this Job holds as many runs as the plan gave it.
        manifest["spec"]["activeDeadlineSeconds"] = job_deadline_seconds(
            self.campaign_data.get("execution") or {}, len(job.items))
        return manifest

    def _vast_dir(self) -> str:
        return os.path.dirname(self.campaign_data.get("vast") or "")

    def _assert_one_pod(self, job) -> None:
        """Every item of *job* resolves to the first item's pod.

        The plan packs runs by pod key, so this holds for every job it makes; it is checked
        where the manifest is built because that is where the first item's configuration is
        read for all of them, and a job that broke the rule would run every other item's
        run in a pod made for the first.
        """
        keys = pod_keys(self.campaign_data.get("execution") or {}, job.configs, self._vast_dir())
        first = keys[job.first.config_name].key
        apart = [name for name, pod in keys.items() if pod.key != first]
        if apart:
            raise CampaignConfigError(
                f"job {job.index} packs runs of {', '.join(apart)} with {job.first.config_name}, "
                "whose pod differs; a job holds only runs whose pod would be the same")

    def _sim_overlay(self, job) -> dict:
        """This job's resolved simulator command, environment and overrides document.

        Asked of the backend with the job's first configuration's block: every item's pod is
        the same (:meth:`_assert_one_pod`), and what differs per run -- the world, where the
        backend states it per run -- reaches the simulator through each run's ``_reset``.
        """
        return sim_job_overlay(self.campaign_data.get("execution") or {},
                               job.first.config.get("sim") or {}, self._vast_dir())

    def _build_jobs(self):
        """The jobs: up to ``execution.runs_per_job`` runs each, packed within groups of
        configurations whose pod would be the same (:func:`~robovast.common.execution.pod_key`).

        Deterministic, so the jobs used to write per-job param files match the
        jobs used to create job manifests.
        """
        execution = self.campaign_data.get("execution") or {}
        return build_jobs(self.configs, self.num_runs, declared_runs_per_job(execution),
                          plan_keys(execution, self.configs, self._vast_dir()))

    @staticmethod
    def _jobs_already_done(jobs, campaign_root: str) -> set:
        """Indices of *jobs* whose every run already has a verdict under *campaign_root*.

        Empty for a campaign starting now -- the root is bare, so this is one ``isfile``
        miss per job and the batch behaves exactly as it always did. It is not empty for a
        campaign being **re-entered**: one whose driver a service restart took away, whose
        root the restarted service still holds, and whose jobs are therefore about to be
        planned a second time. Creating those again would re-run work that is finished
        and overwrite its results.

        The verdict, not the presence of a job artifact directory: ``test.xml`` is the
        evidence ``_run_batch_mode`` builds the store from and
        ``reconstruct_status_from_disk`` decides finished-vs-crashed on, so using anything
        else here would let two readers disagree about the same run.

        A job of several items that landed *partly* is not done and is created again whole:
        its runs share one simulator process, which cannot be re-entered halfway, and the
        runs it produced before are produced again.
        """
        return {job.index for job in jobs
                if all(os.path.isfile(os.path.join(campaign_root, item.key, "test.xml"))
                       for item in job.items)}

    def _write_job_param_files(self, out_dir, campaign_root=None):
        """Write one scenario-parameter file per job into ``out_dir/_transient/`` so they
        upload with the campaign and are mirrored into each job's ``/config`` as
        ``job-<idx>.params.yaml``."""
        # Already resolved against the .vast's location by config generation; prepending the
        # .vast's directory again doubles it whenever the project's config path has a
        # directory part.
        scenario_path = self.campaign_data["scenario_file"]
        scenario_name = next(iter(get_scenario_parameters(scenario_path).keys()))
        transient_dir = os.path.join(out_dir, "_transient")
        os.makedirs(transient_dir, exist_ok=True)
        jobs = self._build_jobs()
        execution = self.campaign_data.get("execution") or {}
        for job in jobs:
            docs = build_job_parameter_documents(
                job, scenario_name,
                run_reset=lambda config: run_reset_arguments(execution, config, self._vast_dir()))
            params_name, sim_name = job_documents(self._job_tag(job.index))
            with open(os.path.join(transient_dir, params_name), "w") as f:
                f.write(dump_multi_document_yaml(docs))
            # The simulation channel's per-job document: the first item's, which is also the
            # process default the first run is reset with (its document says the same).
            document = self._sim_overlay(job)["document"]
            if document:
                with open(os.path.join(transient_dir, sim_name), "w") as f:
                    yaml.dump(document, f, default_flow_style=False, sort_keys=False)
        # Canonical link manifest, consumed by the controller's upload-to-share
        # compression to materialise <config>/<run>/job symlinks into the tar.gz, and
        # by readers resolving a job's artifacts while it is still running. Written in
        # per-batch mode too: the manifest is batch-aware, so the batch-namespaced job
        # tag does not break the target path.
        #
        # Seeded with what the campaign already has, because THIS DIRECTORY IS UPLOADED TO
        # THE CAMPAIGN PREFIX: a manifest holding only this batch overwrites the campaign's
        # at the same key, and every earlier batch's runs stop resolving. The damage is not
        # even consistent -- ``download_prefix`` skips a file whose local size matches the
        # remote, so a same-sized batch-only copy is sometimes skipped and sometimes not, and
        # a four-batch campaign was observed keeping exactly its last two batches.
        # *campaign_root* is absent only for the one-shot template dir (``vast prepare``),
        # which has no campaign to accumulate onto.
        write_job_links_manifest(
            transient_dir, jobs, self._batch_tag,
            base=read_job_links(campaign_root) if campaign_root else None)
        # A calibration probe's parameter document, one per node. Written HERE so it uploads
        # with everything else: a probe is created later, while the batch is already running,
        # and its /config is mirrored from this same prefix.
        #
        # Deliberately NOT added to the job-link manifest above. That manifest is what makes a
        # job's artifacts resolvable from <config>/<run>/job, and a probe has no run to
        # resolve from -- it is not one of the campaign's runs.
        self._write_probe_param_files(transient_dir, jobs, scenario_name)

    #: Probes are queued under their own owner, never the campaign's. ``states(campaign)``
    #: feeds ``created_names``, which feeds ``get_remaining_jobs`` and ``jobs_by_name`` -- and
    #: a probe is in none of those, so letting its name in there would have the batch loop
    #: asking about a job it has no plan for.
    _PROBE_OWNER_SUFFIX = "#probes"

    def _probe_owner(self) -> str:
        return f"{self.campaign}{self._PROBE_OWNER_SUFFIX}"

    def _raise_if_stopped(self, what: str) -> None:
        """End this batch when the campaign's runs were asked to stop.

        *what* says where the stop landed ("before staging", "during"), because the
        message becomes the campaign's recorded reason. Silent when no state drives this
        runner: an offline caller has no campaign to stop.
        """
        if self._state is not None:
            self._state.raise_if_stopped(
                f"campaign {self.campaign} stopped {what} batch {self._batch_tag}")

    def _poll_wait(self, seconds: float) -> None:
        """Wait *seconds* between polls of the batch, ending the batch if a stop lands.

        The batch wait is the longest -- hours, on the campaigns worth stopping --
        and it is where the stop must be read rather than slept through: the service's own
        teardown deletes the Jobs, but it is this loop noticing that winds the campaign
        down.
        """
        if self._state is None:
            time.sleep(seconds)
        elif self._state.wait_for_stop(seconds):
            self._raise_if_stopped("during")

    def _start_probes(self, jobs, total_jobs):
        """Queue one calibration probe per uncalibrated node. Returns the calibration, or None.

        Each probe is **pinned** to the node it measures and runs at the DECLARED sizing --
        it is the thing that decides what that node's sizing should be, so it cannot use it.

        Queued at a higher priority than the campaign's own work, though the gate already
        keeps that work off an unmeasured node: a probe that loses the race for capacity to
        another campaign would leave this one waiting on a node nothing is measuring.
        """
        from functools import partial  # noqa: PLC0415

        from .node_admission import campaign_start_key  # noqa: PLC0415
        from .node_calibration import NodeCalibration, probe_output_dir  # noqa: PLC0415

        admission = self.admission
        if admission is None:
            return None
        self._warn_about_containers_with_no_role()
        calibration = admission.calibration(self.campaign, NodeCalibration)
        self._calibration = calibration
        node_ids = self._probe_node_ids(total_jobs)
        if not node_ids or not jobs:
            return calibration
        # Narrowed to the nodes whose parameter document this batch wrote. A node that joined
        # the cluster since then has none, and one manifest serves every probe -- so a tag the
        # inputs route cannot answer for would lose the whole batch's probes rather than leave
        # the one node unmeasured. That node is measured by the next batch, which writes its
        # document before it asks for it.
        unwritten = [n for n in node_ids if n not in self._probe_nodes_written]
        if unwritten:
            logger.info("Batch %s: %d node(s) appeared after this batch's inputs were "
                        "written and are measured by the next batch", self._batch_tag,
                        len(unwritten))
        node_ids = [n for n in node_ids if n in self._probe_nodes_written]
        if not node_ids:
            return calibration
        sizing = self._job_sizing(jobs[0], total_jobs)
        # **A probe no node could ever hold is a configuration fault, not a wait.** Under
        # calibrated sizing a probe runs at the bootstrap -- a deployment-wide default rather
        # than anything this campaign chose -- so it can exceed the smallest node without the
        # `.vast` saying anything wrong. Unchecked, the probe simply never places, and because
        # a node being measured accepts no work, that node sits idle for the whole batch with
        # nothing said. Checked here for the same reason the batch's own sizing is checked
        # before it is enqueued.
        try:
            admission.preflight(sizing, node_id=self._campaign_node_id())
        except Exception as exc:  # noqa: BLE001 - re-raised with what makes it actionable
            raise CampaignConfigError(
                f"A calibration probe needs {sizing.cpu:g} cpu and no node can hold it. Under "
                "execution.sizing: calibrated a probe runs at the deployment's bootstrap "
                "(ROBOVAST_BOOTSTRAP_CPU / _MEMORY) summed over this campaign's containers, "
                "so this is the cluster's default being larger than its smallest node rather "
                "than anything the campaign declared. Lower the bootstrap for a role, or "
                "declare execution.containers.<name>.resources so the probe is sized from the "
                f"campaign instead. ({exc})") from exc
        base = self.create_job_manifest(
            jobs[0], total_jobs, also_reads=[probe_tag(node_id) for node_id in node_ids])
        # A probe runs one run, whatever the first job holds, so it gets one run's budget.
        base.setdefault("spec", {})["activeDeadlineSeconds"] = job_deadline_seconds(
            (getattr(self, "campaign_data", None) or {}).get("execution") or {})
        started = campaign_start_key(self.campaign)
        for index, node_id in enumerate(node_ids):
            # **A node its probe can never fit is left out now, and says so.** The check above
            # asks whether ANY node can hold the probe; a mixed cluster answers yes while its
            # smallest node cannot. Queued anyway, that probe never places, and a node being
            # measured takes no work -- so the node sat idle for the whole batch, reported only
            # as "being measured". Skipping it costs the capacity it never gave, and nothing
            # else: its runs are runs that do not happen, which keeps the campaign comparable.
            capacity = admission.capacity_of(node_id)
            if capacity is not None and not capacity.holds(sizing):
                reason = (f"its calibration probe needs {sizing.cpu:g} cpu / "
                          f"{sizing.memory // (1024 ** 2)}Mi and the node holds at most "
                          f"{capacity.cpu:g} cpu / {capacity.memory // (1024 ** 2)}Mi once "
                          f"the service's reserve is off where it is held")
                calibration.skip(node_id, reason)
                logger.warning("Batch %s: leaving node %s out of this campaign: %s. Lower "
                               "execution.containers.*.resources to use it.",
                               self._batch_tag, node_id, reason)
                continue
            key = _short_job_name(self.campaign, probe_tag(node_id), index)
            if not calibration.claim_probe(node_id, key):
                continue
            self._probes[key] = node_id
            admission.submit(
                self._probe_owner(),
                [(key, sizing,
                  partial(self._create_probe, base, key, probe_output_dir(node_id)))],
                started_at=started, priority=1, campaign=self.campaign, pin=node_id)
            logger.info("Batch %s: measuring node %s before placing work on it",
                        self._batch_tag, node_id)
        return calibration

    def _campaign_alias(self):
        """The campaign's ``execution.kubernetes.jobs.node`` alias, or ``None``."""
        from robovast.common.execution import job_node_alias  # noqa: PLC0415

        return job_node_alias(getattr(self, "campaign_data", None) or {})

    def _campaign_node_id(self):
        """The node id every job of this campaign is confined to, or ``None`` for the pool.

        Resolved from the alias once per runner, against the cluster as it is now: a node's
        standing moves underneath the registry, so a check made when the alias was
        registered does not hold at launch. Narrowing only -- the node is looked for inside
        the job node pool, and the result is ANDed onto it (:meth:`_pin`).

        An alias that names no usable node is a :class:`CampaignConfigError`, raised before
        a single Job of the campaign exists; the message names the alias and never a node.
        """
        if self._campaign_node is not _NOT_RESOLVED:
            return self._campaign_node
        alias = self._campaign_alias()
        if alias is None:
            self._campaign_node = None
            return None
        from .node_placement import AliasUnresolved, resolve_job_node_alias  # noqa: PLC0415

        self._ensure_k8s_initialized()
        try:
            node_id = resolve_job_node_alias(self.k8s_client, alias, pool=job_node_pool())
        except AliasUnresolved as exc:
            raise CampaignConfigError(f"execution.kubernetes.jobs.node: {exc}") from exc
        self._campaign_node = node_id
        return node_id

    def _pin(self, manifest, node_id):
        """Confine the pod to the operator's node pool, then to one node.

        The node is the one admission granted, or -- where nothing granted one: no queue, an
        unlabelled node -- the node the campaign is confined to, so a confined campaign's pod
        is confined on every path that creates it. See
        :func:`~.campaign_job.pin_campaign_job`.
        """
        return pin_campaign_job(manifest, node_id or self._campaign_node_id())

    def _create_probe(self, base, key, output_dir, node_id=None):
        """Create one probe Job. Signature matches the queue's create callback."""
        # The node names the probe as well as its parameter file: ``_job_display_name`` only
        # strips the campaign prefix, so this string is what the job listing shows. It is the
        # identity hash ``probe_tag`` is built from, which names no machine.
        node = node_id or self._probes.get(key)
        manifest = probe_manifest(
            base, job_name=key,
            params_file=f"/config/{job_documents(probe_tag(node))[0]}",
            output_dir=f"/out/{output_dir}",
            display_name=f"calibration probe · {node}")
        self._pin(manifest, node_id)
        try:
            self.k8s_batch_client.create_namespaced_job(namespace=self.namespace,
                                                        body=manifest)
        except client.exceptions.ApiException as exc:
            if exc.status != 409:
                raise

    def _node_figures(self, node_id):
        """This campaign's calibrated figures for *node_id*, or ``None``.

        One lookup used by BOTH the manifest and the queue's arithmetic, so the two cannot
        disagree about what a job on that node costs.

        **Reads the calibration this runner already holds, and must never ask the queue for
        it.** The queue hands this out under its own lock, and one caller of this is the
        ``sizing_for_node`` callback -- which the queue invokes from inside ``drain``, with
        that lock held. Going back through the queue therefore deadlocks a non-reentrant
        lock, and the symptom is the worst kind: the batch loop never completes its first
        iteration, so nothing is created, nothing is logged, and the campaign simply sits
        there until its no-progress deadline calls it stalled.
        """
        if not node_id or self._calibration is None:
            return None
        return self._calibration.calibrated(node_id)

    def _sizing_for_node(self, job, total_jobs, calibration):
        """``(node_id) -> JobSizing | None`` matching what the manifest will ask for.

        The queue's arithmetic and the manifest have to agree, or admission over- or
        under-fills a node by exactly the amount calibration changed. Both go through
        :func:`calibrated_resources`, so there is one rule rather than two that can drift.
        """
        if calibration is None:
            return None
        # One rendering per node and set of figures. The queue asks this for every queued
        # item on every node on every drain, under its lock, so rendering a manifest per ask
        # costs queue length times node count per pass -- during which no finished run is
        # replaced and every status read waits. Every job of a batch is the same shape,
        # so the answer changes only when the node's figures do; a node's figures are
        # replaced, never mutated, so identity is the test.
        rendered: dict = {}

        def _sizing(node_id):
            figures = self._node_figures(node_id)
            if not figures:
                return None
            cached = rendered.get(node_id)
            if cached is None or cached[0] is not figures:
                cached = (figures, self._job_sizing(job, total_jobs, node_figures=figures))
                rendered[node_id] = cached
            return cached[1]

        return _sizing

    @staticmethod
    def _campaign_reader(campaign_root):
        """``rel -> bytes`` over the campaign root, the shape the probe readers take."""
        def read(rel: str) -> bytes:
            return Path(campaign_root, rel).read_bytes()
        return read

    def _refuse_a_bootstrap_that_did_not_hold(self, campaign_root, job_name):
        """Fail the campaign when a bootstrap-sized run hit a limit it never chose.

        **Only for a campaign running on the bootstrap**, which is `sizing: calibrated`
        where calibration did not apply -- a pilot with no more jobs than nodes, or a
        cluster that can grow. Everywhere else the allocation was either declared by the
        author or measured on the node, and a run that hits it is reported and kept: that is
        `run_validity_view`'s job, and discarding such a run silently would be worse than
        labelling it.

        A bootstrap is different in kind. **Nobody chose it for this workload** -- it is a
        cluster-wide default that exists to get the first probe off the ground. A run that
        OOMs or throttles hard against it is not evidence about the stack; it is evidence
        that the default does not fit, and every further run of the campaign would carry the
        same fault. Continuing would spend the budget producing data whose allocation was
        never right, and the fault would surface later wearing the stack's clothes.

        Raises, so the campaign stops and the operator sees why. Best-effort on the read
        itself: a counter that cannot be fetched is not a verdict, and must never be the
        reason a campaign dies.
        """
        if not self._sizing_is_calibrated() or getattr(self, "_calibration_applies", True):
            return
        # Belt and braces on the same question: a campaign with measured figures is not on
        # the bootstrap, whatever any flag says.
        calibration = getattr(self, "_calibration", None)
        if calibration is not None and calibration.outcome().get("calibrated"):
            return
        from .node_calibration import (probe_refuse_ratio,  # noqa: PLC0415
                                       read_probe_measurement, read_trial_window)

        index = getattr(self, "_job_index_by_name", {}).get(job_name)
        if index is None:
            return
        percentiles = self._container_percentiles()
        job_prefix = f"_jobs/{self._job_artifact_path(index)}/"
        read = self._campaign_reader(campaign_root)
        # Judged over the job's trial, as a probe is: its counters span the run plus its
        # containers' bring-up and teardown, and only the trial is what the allocation was
        # for. A run with no window leaves the whole life in.
        runs = getattr(self, "_job_runs_by_name", {}).get(job_name) or []
        windows = [read_trial_window(read, f"{run}/") for run in runs]
        if not windows or any(w is None for w in windows):
            logger.warning(
                "%s: its run recorded no trial window; its bootstrap check covers the "
                "containers' whole lives, bring-up and teardown included", job_name)
            windows = None
        try:
            measured = read_probe_measurement(
                read, job_prefix,
                self._probe_container_files(), limits=self._probe_container_limits(),
                percentiles=percentiles, windows=windows)
        except Exception as exc:  # noqa: BLE001 - a counter we cannot read is not a verdict
            logger.debug("could not read counters for %s: %s", job_name, exc)
            return

        killed = sorted(n for n, st in (measured or {}).items()
                        if (st or {}).get("oom_kills", 0) > 0)
        # Judged against each container's OWN tolerance, like a probe is: a flat strict ratio
        # here would fail a campaign for throttling that the container's percentile absorbs
        # by construction, which is the reading the tolerance exists to prevent.
        capped = {n: st["throttled_ratio"] for n, st in (measured or {}).items()
                  if (st or {}).get("throttled_ratio", 0)
                  > probe_refuse_ratio(percentiles.get(n, 100.0))}
        if not killed and not capped:
            return
        what = []
        if killed:
            what.append(f"OOM-killed: {', '.join(killed)}")
        if capped:
            what.append("throttled against its own limit: "
                        + ", ".join(f"{k} {v:.1%}" for k, v in sorted(capped.items())))
        raise CampaignConfigError(
            f"{job_name} ran on the BOOTSTRAP allocation and {'; '.join(what)}.\n\n"
            f"Calibration does not apply to this campaign -- no more jobs than the cluster "
            f"has nodes, or a cluster that can grow -- so every container runs on the "
            f"deployment's default, which does not fit this workload. Every remaining run "
            f"would carry the same fault.\n\n"
            f"Raise ROBOVAST_BOOTSTRAP_CPU / ROBOVAST_BOOTSTRAP_MEMORY for the role named "
            f"above, or set execution.sizing: fixed and declare what this campaign needs.")

    def _fail_on_crashed_probes(self, job_label, campaign_root) -> None:
        """Fail the campaign when an outstanding probe lost a workload container.

        **The restart sweep the batch's own jobs get, asked about the probes too.** A probe
        is in neither ``created_names`` nor ``jobs_by_name`` -- deliberately, so it never
        reaches ``get_remaining_jobs`` alongside the batch's work -- and
        :meth:`_invalidate_restarted_jobs` scopes itself to those names. Without this, the
        one signal that condemns a job which still looks healthy is never asked about the
        one job class whose failure holds a node, and with it the campaign, indefinitely.

        It has to be asked, because a probe pod runs what a trial runs: its workload
        containers are native sidecars carrying ``restartPolicy: Always``, so one that dies
        is restarted rather than ending the Job. The probe goes on writing monitor samples
        for a stack that keeps dying, and what is read out of it is a measurement of the
        restart loop -- refused, eventually, for whichever statistic that fragment fails,
        while the container's own error appears nowhere the campaign reports.

        A probe runs one of this campaign's own configurations, so a workload container that
        dies in it is not a flaky trial to drop and re-sample: every run would meet the same
        fault. Stopping here is the cheapest honest outcome, and the evidence is captured
        before the Job is deleted because the kubelet keeps a dead container's log only for
        as long as it keeps the pod.

        Best-effort about the *reading*, never about the response: a pod list that fails
        leaves the probe to be judged a cycle later, by whichever door it reaches next.
        """
        from .node_calibration import probe_output_dir  # noqa: PLC0415

        if not self._probes:
            return
        try:
            crashed = restarted_job_forensics(self.k8s_client, self.namespace, job_label,
                                              job_names=list(self._probes))
        except Exception as exc:  # noqa: BLE001 - probe failed this iteration
            logger.warning("Batch %s: could not check for restarted probes: %s",
                           self._batch_tag, exc)
            return
        crashed = {**self._scenarios_ended_without_marker(job_label, list(self._probes)),
                   **crashed}
        failed = []
        for key, entry in sorted(crashed.items()):
            node_id = self._probes.pop(key, None)
            if node_id is None:
                continue
            if self._probe_failures is None:
                self._probe_failures = {}
            self._probe_failures[node_id] = entry["detail"]
            failed.append((node_id, entry["detail"]))
            logger.warning("Batch %s: calibration probe for node %s -- %s",
                           self._batch_tag, node_id, entry["detail"])
            # Evidence first, and never at the cost of the response -- the same order and
            # the same reason as an invalidated job's.
            try:
                self._capture_container_failures(entry, key, probe_output_dir(node_id), (),
                                                 campaign_root)
            except Exception as exc:  # noqa: BLE001 - a diagnostic must not raise
                logger.warning("Batch %s: could not capture evidence for probe %s: %s",
                               self._batch_tag, key, exc)
            # The pod is pinned and restarting, so it holds its node until something deletes
            # it. The reservation behind it is released by the queue's own ``cancel`` as this
            # batch unwinds; what has to happen here is the deletion, which nothing else
            # reaches on a campaign that ends by raising.
            self._delete_job(key)
            if self._calibration is not None:
                self._calibration.abandon(node_id, key)
        if failed:
            node_id, detail = failed[0]
            raise self._probe_crash_error(node_id, detail, others=len(failed) - 1)

    def _collect_probes(self, campaign_root) -> None:
        """Read whichever probes have finished, and let their nodes take work.

        Best-effort throughout: a probe that cannot be read leaves its node on the declared
        sizing, which is what a cluster with calibration off does anyway. Losing an
        optimisation must never cost the campaign.
        """
        from .node_calibration import (probe_completed, probe_output_dir,  # noqa: PLC0415
                                       read_probe_measurement, read_probe_tick_ratio,
                                       read_trial_window)

        admission = self.admission
        if admission is None or not self._probes:
            return
        calibration = self._calibration
        if calibration is None:
            return
        # **Only probes the queue actually CREATED can be finished.** "Not among the jobs
        # still running" is true of a job that ended and equally of one that was never
        # created -- so a probe still waiting for room read as one that ran and produced no
        # verdict, and with a refusal now fatal that ended the campaign with a diagnosis
        # naming the wrong cause and a remedy that could not have helped. Seen on a node the
        # bootstrap pod does not fit, where the probe is unplaceable rather than broken.
        created = {name for name, state in admission.states(self._probe_owner()).items()
                   if state == _ADMIT_CREATED}
        outstanding = [k for k in self._probes if k in created]
        if not outstanding:
            return
        try:
            done = set(outstanding) - set(self.get_remaining_jobs(outstanding))
        except Exception as exc:  # noqa: BLE001 - retried next cycle
            logger.debug("Batch %s: could not poll probes: %s", self._batch_tag, exc)
            return
        for key in done:
            node_id = self._probes.pop(key, None)
            admission.finished(key)
            if node_id is None:
                continue
            prefix = f"{probe_output_dir(node_id)}/"
            read = self._campaign_reader(campaign_root)
            # The scenario's own verdict, not "did we read a file": the monitor writes its
            # CSVs whether or not the run got anywhere.
            completed = probe_completed(read, prefix)
            window = read_trial_window(read, prefix)
            if completed and window is None:
                logger.warning(
                    "Batch %s: probe for node %s recorded no trial window; its figures and "
                    "its throttle check cover the containers' whole lives, bring-up and "
                    "teardown included", self._batch_tag, node_id)
            try:
                measured = read_probe_measurement(
                    read, prefix,
                    self._probe_container_files(), limits=self._probe_container_limits(),
                    percentiles=self._container_percentiles(),
                    windows=None if window is None else [window])
            except Exception as exc:  # noqa: BLE001 - see docstring
                logger.warning("Batch %s: could not read probe for node %s: %s",
                               self._batch_tag, node_id, exc)
                measured = {}
            tick = read_probe_tick_ratio(read, prefix)
            if not calibration.record(node_id, key, measured, completed=completed,
                                      percentiles=self._container_percentiles(),
                                      tick_ratio=tick):
                self._refuse_a_probe_that_could_not_measure(node_id, calibration)
                calibration.abandon(node_id, key)
            else:
                self._note_allocation(calibration, node_id)

    def _note_allocation(self, calibration, node_id) -> None:
        """Keep what *node_id*'s figures came to, for the campaign's record of the node.

        Rendered, not recomputed: the pod spec a job gets on that node is what its runs had,
        so its containers' requests and limits are read from the same manifest the queue
        sizes from (:meth:`_job_sizing`). Every job of a batch is the same shape, and the
        figures are frozen once set, so one rendering is every run's.
        """
        template = getattr(self, "_sizing_template", None)
        if template is None:
            return
        job, total_jobs = template
        spec = self.create_job_manifest(job, total_jobs,
                                        node_figures=self._node_figures(node_id))
        spec = spec["spec"]["template"]["spec"]
        containers = list(spec.get("containers") or [])
        containers += [c for c in (spec.get("initContainers") or [])
                       if c.get("restartPolicy") == "Always"]
        calibration.note_allocation(
            node_id, rule=self._calibration_by_container(),
            allocated={c.get("name"): dict(c.get("resources") or {}) for c in containers})

    def _refuse_a_probe_that_could_not_measure(self, node_id, calibration) -> None:
        """Fail the campaign when a node's probe was refused.

        **A refused probe is not a node that merely stays unmeasured.** Its jobs would run at
        the seed while every calibrated node's ran at a measured figure, so the campaign
        silently mixes two sizings -- the inconsistency calibration exists to remove,
        reintroduced by the act of failing to measure. Continuing spends the whole budget
        producing runs that are not comparable with each other, and nothing in the results
        says so.

        Raised at the moment of refusal rather than at the end of the batch: the remaining
        runs would all carry the same fault, so the cheapest honest outcome is to stop.

        Not raised where calibration does not apply -- a pilot, or a cluster that can grow --
        because nothing was measured there by design and the campaign is not mixing anything.
        """
        if not getattr(self, "_calibration_applies", False):
            return
        # **A container that died outranks the statistic it made unreadable.** A probe whose
        # stack crashed still writes samples, so it is refused for what that fragment fails
        # -- too few samples, nothing usable, no verdict -- and every one of those reasons
        # describes the measurement rather than the fault. Where the crash is on record it is
        # the cause, and the statistic is its consequence.
        crash = (self._probe_failures or {}).get(node_id)
        if crash:
            raise self._probe_crash_error(node_id, crash)
        reason = (calibration.outcome().get("refused") or {}).get(node_id)
        if not reason:
            return
        remedy = self._remedy_for(reason)
        raise CampaignConfigError(
            f"Node {node_id} could not be calibrated: {reason}.\n\n"
            f"An unmeasured node runs at the starting allocation while measured ones run at "
            f"their own figures, so the campaign would mix two sizings and its runs would "
            f"not be comparable.\n\n"
            f"{remedy}, or set execution.sizing: fixed to declare the sizing outright.")

    def _probe_crash_error(self, node_id, detail, others: int = 0) -> CampaignConfigError:
        """The terminal error for a probe that lost a container, wherever it was noticed.

        One function for both doors -- the restart sweep, and a refusal reading what a
        crashed probe left behind -- because they are one fault seen at two moments, and a
        reader must not get a different diagnosis depending on which saw it first.

        Deliberately NOT the sizing message its siblings raise. That one ends on
        ``execution.sizing: fixed``, which is sound advice for a node that could not be
        measured and wrong for one whose container died: a declared reservation runs the
        same trial into the same fault with the measuring removed.
        """
        also = (f" {others} further probe(s) of this batch failed the same way."
                if others else "")
        return CampaignConfigError(
            f"Node {node_id}'s calibration probe lost a container: {detail}.{also}\n\n"
            f"A probe runs one of this campaign's own configurations, so a workload "
            f"container dying in it is the campaign's to fix rather than the allocation's -- "
            f"every run would meet the same fault.\n\n"
            f"What that container printed before it died is in "
            f"_execution/container_failures.json, beside the probe's own output under "
            f"{PROBE_DIR}/.")

    def _remedy_for(self, reason: str) -> str:
        """What would actually change the outcome, for the reason this probe was refused.

        The five reasons are not one fault with one fix, and a message that offers the same
        remedy to all of them sends the reader to edit something that has no bearing on what
        happened -- the "raise the allocation" advice reads especially wrong on a probe whose
        scenario never reached a verdict, where nothing about the allocation was in question.
        """
        declared = any(getattr(c, "resources", None) is not None
                       for c in (getattr(getattr(self, "plan", None), "containers", None) or ()))
        raise_it = ("Raise execution.containers.<name>.resources for the container named above"
                    if declared else
                    "Raise ROBOVAST_BOOTSTRAP_CPU / ROBOVAST_BOOTSTRAP_MEMORY for its role")
        if "throttled" in reason:
            # The measurement was of the ceiling, so the ceiling is what has to move.
            return raise_it
        if "OOM-killed" in reason:
            return ("Raise the memory for the container named above -- "
                    + ("execution.containers.<name>.resources.memory" if declared
                       else "ROBOVAST_BOOTSTRAP_MEMORY for its role"))
        if "no verdict" in reason:
            # Nothing to do with sizing: the probe runs a real trial, and that trial failed.
            return ("The probe runs one of this campaign's own configurations, so its "
                    "scenario failing is the campaign's to diagnose rather than the "
                    "allocation's -- read that node's probe log under _calibration/, and fix "
                    "what stopped the trial reaching a verdict")
        if "samples" in reason:
            return ("The trial finished too quickly to measure, so the figures would rest on "
                    "a handful of ticks -- lengthen the trial, or size this campaign yourself")
        return ("The probe produced nothing readable -- check that node's monitor output "
                "under _calibration/, and whether its runtime exposes the cgroup counters")

    def abandon_outstanding_probes(self) -> int:
        """Free every node this batch was still measuring, and delete its probe. Returns how
        many.

        A probe that will never report -- because the batch is over, stopped, or failed -- has
        to release its node, or ``accepts_work`` answers False for that node for the rest of
        the campaign and the node is excluded from work it could have taken. Losing the
        measurement costs the declared sizing on that node, which is what a cluster with
        calibration switched off does anyway: a worse allocation, never a wrong result.

        **The pod goes with the record.** A probe is pinned, so one still running holds its
        node against every other campaign until its own ``activeDeadlineSeconds`` -- a trial's
        outer backstop, many times a trial -- to produce a measurement nothing will read. That
        is the same step a crashed probe already gets, for the same reason.

        Idempotent, and safe to call when there is no calibration at all. Best-effort on the
        delete: this runs in the batch's ``finally``, where a raise would replace the reason
        the campaign is unwinding with a consequence of it.
        """
        outstanding = list(self._probes.items())
        self._probes.clear()
        calibration = self._calibration
        for key, node_id in outstanding:
            if calibration is not None:
                calibration.abandon(node_id, key)
            try:
                self._delete_job(key)
            except Exception as exc:  # noqa: BLE001 - see docstring
                logger.warning("Batch %s: could not delete the calibration probe for node "
                               "%s: %s", self._batch_tag, node_id, exc)
        if outstanding:
            logger.info("Batch %s: abandoned %d calibration probe(s); their nodes stay on "
                        "the declared sizing", self._batch_tag, len(outstanding))
        return len(outstanding)

    def drop_probes_with_no_work_left_to_size(self) -> int:
        """Cancel the probes the queue has not created yet. Returns how many.

        Called once the batch has created every job it defined: from that moment no run of
        this batch can be placed on the node a probe is queued for, so creating it would
        spend a trial's worth of that node on a figure nothing in this batch can use -- and
        it would take that capacity from whatever else the cluster is running.

        **A probe already created is left to finish.** It is most of a trial in already, and
        what it measures still sizes the next batch of a search, which re-probes only the
        nodes it has no figures for.

        The node stays held until the batch ends, so nothing requeued later in the batch --
        a retried run -- lands on it at the declared sizing beside runs sized from figures.
        It is not charged toward :data:`~.node_calibration.UNMEASURED_BATCH_LIMIT`, though:
        that limit tells a node that cannot be measured from one that was busy, and a probe
        cancelled for want of work is evidence of neither. The batch reports it separately
        (:meth:`cancelled_probe_nodes`), and the next batch probes the node again.
        """
        admission = self.admission
        if admission is None or not self._probes:
            return 0
        dropped = admission.drop_planned(self._probe_owner())
        self._probes_cancelled = self._probes_cancelled | {
            self._probes[k] for k in dropped if k in self._probes}
        if dropped:
            logger.info(
                "Batch %s: every job of this batch exists, so %d calibration probe(s) that "
                "had not started were cancelled; their nodes (%s) stay on the declared "
                "sizing", self._batch_tag, len(dropped),
                ", ".join(sorted(str(self._probes.get(k)) for k in dropped)))
        return len(dropped)

    def unmeasured_nodes(self) -> list:
        """Nodes this campaign held for measuring and never measured. Empty is the norm.

        **A node that ends a batch with no figures does not simply lose an optimisation.**
        It is held while its probe is outstanding, so it takes no work; when the probe is
        abandoned it becomes eligible again, is re-probed on the next batch, hits whatever
        stopped it the first time, and is held again. The campaign then runs to completion
        on the rest of the cluster and nothing in its results says a machine sat out.

        Reported rather than decided here: whether that ends the campaign is the caller's
        question, and this store does not know what a campaign is.

        A node the campaign has SKIPPED is not sitting out -- it has been left out, which is a
        decision already taken. Counting it again would re-ask a settled question and, since
        the tally only ever grows, would report it for every remaining batch.
        """
        calibration = self._calibration
        if calibration is None or not getattr(self, "_calibration_applies", False):
            return []
        outcome = calibration.outcome()
        settled = set(outcome.get("calibrated") or []) | set(outcome.get("skipped") or {})
        return sorted(n for n in (self._probes.values() if self._probes else ())
                      if n not in settled)

    def weigh_unmeasured_nodes(self) -> dict:
        """``{node_id: consecutive batches it has now gone unmeasured}``. Empty is the norm.

        **Call once per batch, at its end**: unlike :meth:`unmeasured_nodes` this RECORDS as
        well as reports, and calling it twice would charge one batch twice. Kept separate for
        exactly that reason -- the pure question has several callers and this one has one.

        Why a count at all: at the end of a single batch the two causes of an unmeasured node
        are indistinguishable, and they want opposite responses. See
        :data:`~.node_calibration.UNMEASURED_BATCH_LIMIT`, which is where the number a caller
        weighs this against is argued.
        """
        nodes = [n for n in self.unmeasured_nodes() if n not in self._probes_cancelled]
        calibration = self._calibration
        if not nodes or calibration is None:
            return {}
        return {node_id: calibration.unmeasured_batch(node_id) for node_id in nodes}

    def cancelled_probe_nodes(self) -> list:
        """Nodes that sat out this batch because their probe was cancelled for want of work.

        Unmeasured like the nodes :meth:`weigh_unmeasured_nodes` counts, and reported beside
        them, but never charged: the probe did not lose a race for capacity, the batch simply
        finished placing its jobs before the queue reached it.
        """
        return sorted(n for n in self._probes_cancelled if n in self.unmeasured_nodes())

    def skip_unmeasured_nodes(self, node_ids, reason: str) -> None:
        """Leave *node_ids* out of this campaign for good.

        The decision is the caller's -- how many unmeasured batches are too many is a campaign
        policy, not a property of the store -- while what skipping MEANS is the store's.
        """
        calibration = self._calibration
        if calibration is None:
            return
        for node_id in node_ids:
            calibration.skip(node_id, reason)

    def skipped_nodes(self) -> dict:
        """``{node_id: why}`` for the machines this campaign left out. Empty is the norm."""
        calibration = self._calibration
        return calibration.skipped() if calibration is not None else {}

    def has_usable_node(self) -> bool:
        """Whether any node can still take a run.

        A calibrated node can, and so can one whose probe is still out -- it is a node this
        campaign has not given up on. Only when every one has been skipped is there nowhere
        left, and that is a campaign that cannot run rather than a smaller one.
        """
        calibration = self._calibration
        if calibration is None:
            return True
        return bool(calibration.outcome().get("calibrated") or self.unmeasured_nodes())

    def _probe_container_limits(self) -> dict:
        """``{container: declared cpu ceiling}`` -- what each container could at most use.

        Handed to the measurement so a reading above a container's own quota is discarded as
        impossible rather than believed as a peak. Without it the probe's bring-up samples
        size a node from numbers no cgroup could produce.
        """
        from robovast_decode.quantity import to_cores  # noqa: PLC0415

        limits = {}
        plan = getattr(self, "plan", None)
        for container in (getattr(plan, "containers", None) or ()):
            declared = resolve_resources(container.resources or {}, self.kube_context)
            ceiling = declared.get("cpu_limit") or declared.get("cpu")
            cores = to_cores(ceiling) if ceiling else None
            if cores:
                limits[container.name] = cores
                if container is getattr(plan, "main", None):
                    limits[MAIN_CONTAINER_NAME] = cores
        return limits

    def _calibration_settings(self, container) -> dict:
        """One container's resolved calibration: its own block over `.env` over the role rule.

        Resolved HERE because this is the layer that knows a container's role, and the role
        is what both defaults key on. The calibration store is handed the results rather than
        the rules -- it must not know what a container is for -- which is also why the same
        resolution feeds the probe's throttle tolerance and the allocation: a container
        cannot be judged against one statistic and then sized from another.
        """
        from .node_calibration import calibration_defaults  # noqa: PLC0415

        out = calibration_defaults(_bootstrap_role(getattr(container, "name", "") or "",
                                                   getattr(container, "roles", ()) or ()))
        declared = getattr(container, "calibration", None)
        if declared is None:
            return out

        def _field(obj, name):
            """One field of a calibration block, whether it arrived as a model or a mapping.

            The plan carries what the `.vast` stated, and that is a plain mapping on the path
            through a container block. Reading it with ``getattr`` alone returned ``None`` for
            every field, so a stated block resolved to the role defaults -- configured in the
            file, inert in the allocation, and silent about it.
            """
            if isinstance(obj, Mapping):
                return obj.get(name)
            return getattr(obj, name, None)

        for field in ("size_on", "limit"):
            value = _field(declared, field)
            if value is not None:
                out[field] = value
        headroom = _field(declared, "headroom")
        if headroom is not None:
            # Per field, so stating only `cpu` keeps the memory default rather than losing it.
            out["headroom"] = {
                **out["headroom"],
                **{f: _field(headroom, f) for f in ("cpu", "memory")
                   if _field(headroom, f) is not None}}
        floor = _field(declared, "min")
        if floor is not None:
            # Per field for the same reason, over an empty default: a floor an author states is
            # something they know about this container, and no role rule can know it for them.
            out["min"] = {**(out.get("min") or {}),
                          **{f: _field(floor, f) for f in ("cpu", "memory")
                             if _field(floor, f) is not None}}
        return out

    def _calibration_by_container(self) -> dict:
        """``{container: resolved settings}`` for every container this job runs.

        The main container appears under BOTH the name the `.vast` gave it and
        :data:`MAIN_CONTAINER_NAME`, because the monitor writes its files under the latter --
        the same aliasing `_probe_container_limits` already applies, for the same reason.
        """
        out = {}
        plan = getattr(self, "plan", None)
        for container in (getattr(plan, "containers", None) or ()):
            name = getattr(container, "name", None)
            if not name:
                continue
            settings = self._calibration_settings(container)
            out[name] = settings
            if container is getattr(plan, "main", None):
                out[MAIN_CONTAINER_NAME] = settings
        return out

    def _container_percentiles(self) -> dict:
        """``{container: percentile}``, for the probe reader and the refusal tolerance."""
        return {name: float(settings.get("size_on") or 95.0)
                for name, settings in self._calibration_by_container().items()}

    def _probe_container_files(self) -> dict:
        """``{container: resource_usage file}`` for every container a job runs.

        The main container's file is named ``main`` rather than by its role, which is the
        same mismatch ``advice.py`` has to translate; the sidecars use their role names.
        """
        files = {MAIN_CONTAINER_NAME: "resource_usage_main.csv"}
        for sidecar in getattr(getattr(self, "plan", None), "sidecars", None) or []:
            name = getattr(sidecar, "name", None)
            if name:
                files[name] = f"resource_usage_{name}.csv"
        return files

    def _write_probe_param_files(self, transient_dir, jobs, scenario_name) -> list:
        """One ``<probe tag>.params.yaml`` per node. Returns the node ids written.

        Derived from the batch's FIRST job, so a probe runs a configuration the campaign
        actually contains rather than something invented for measuring. Its ``_output_dir`` is
        rewritten to the reserved probe directory, which is what keeps the scenario's results
        out of the run tree -- see ``probe_parameter_documents``.

        Silent no-op without an admission queue, or where calibration does not apply. The
        files are small, but writing them for a campaign that will never create a probe would
        leave a reader wondering which node ran what.
        """
        from .node_calibration import probe_parameter_documents  # noqa: PLC0415

        node_ids = self._probe_node_ids(len(jobs))
        if not node_ids or not jobs:
            return []
        # The first job's first item: a probe measures one run, whatever the job holds.
        base_docs = build_job_parameter_documents(jobs[0], scenario_name)[:1]
        for node_id in node_ids:
            docs = probe_parameter_documents(base_docs, node_id)
            with open(os.path.join(transient_dir, job_documents(probe_tag(node_id))[0]),
                      "w", encoding="utf-8") as handle:
                handle.write(dump_multi_document_yaml(docs))
        # What :meth:`_start_probes` may name in a manifest: a probe asks the inputs route
        # for its own tag, and the route answers 404 for a tag it has no document for.
        self._probe_nodes_written = tuple(node_ids)
        return node_ids

    def _probe_node_ids(self, total_jobs: int) -> list:
        """Nodes this batch should measure before it places work on them.

        Empty when there is no queue to ask, when calibration does not apply to a campaign
        this size, or when every node is already calibrated -- the last being the ordinary
        case for every batch of a search after the first.
        """
        from .node_calibration import calibration_applies  # noqa: PLC0415
        from .node_calibration import NodeCalibration  # noqa: PLC0415

        admission = self.admission
        if admission is None:
            return []
        node_ids = admission.node_ids()
        # Narrowed to the campaign's node BEFORE the question below, so whether a probe is
        # worth running is judged against the one machine this campaign will use rather than
        # the whole cluster -- and no other node is measured for work it will never get.
        confined = self._campaign_node_id()
        if confined is not None:
            node_ids = [n for n in node_ids if n == confined]
        calibration = admission.calibration(self.campaign, NodeCalibration)
        # Whether this campaign ASKED to be measured is `execution.sizing`, in its own
        # `.vast`. Whether the cluster and the campaign's shape make a probe worth running
        # is `calibration_applies`. Both have to hold.
        # **Decided once for the campaign, then kept.** `total_jobs` is this BATCH's count,
        # and the question is about the campaign's work against the cluster's nodes -- so
        # re-deciding per batch judges a long search by whichever batch happened to be
        # smallest, and a search that ramps its repetitions flips to "does not apply" while
        # its nodes stay measured. Everything downstream then reads that a campaign running
        # on measured figures is running on the bootstrap.
        if calibration.applies is None:
            calibration.applies = self._sizing_is_calibrated() and calibration_applies(
                total_jobs, len(node_ids), admission.growable())
        applies = calibration.applies
        # Mirrored onto the runner because a runner is per batch and reads it often; the
        # store holds the decision, this is a read of it.
        self._calibration_applies = applies
        if not applies:
            calibration.enabled = False
            return []
        return [n for n in node_ids if calibration.calibrated(n) is None]

    def _publish_space_wait(self, short) -> None:
        """Put a wait for disk space on the campaign's ``stage``, and take it off again.

        The queue's refusal reaches the campaign log already; the stage is what a person
        watching the campaign reads, and a campaign that stopped starting Jobs has to say why
        there. Cleared the moment the disk has room, so it never outlives the wait.
        """
        if self._state is None or short == getattr(self, "_space_wait_shown", None):
            return
        from .node_admission import DISK_WAIT  # noqa: PLC0415
        self._space_wait_shown = short
        try:
            self._state.update(stage=f"{DISK_WAIT}{short}" if short else None)
        except Exception:  # noqa: BLE001 - status reporting must not fail a batch
            logger.debug("Could not publish the disk wait for batch %s", self._batch_tag,
                         exc_info=True)

    def _publish_capacity_wait(self, waiting: bool) -> None:
        """Tell the status whether this batch is queued, if anyone is listening.

        Best-effort and idempotent: a campaign driven without a control state (a unit
        test) simply has nobody to tell, and reporting a queue must never be
        able to fail a batch.
        """
        if self._state is None:
            return
        try:
            self._state.update(waiting_for_capacity=waiting)
        except Exception:  # noqa: BLE001 - status reporting must not fail a batch
            logger.debug("Could not publish capacity wait for batch %s",
                         self._batch_tag, exc_info=True)

    def _warn_about_containers_with_no_role(self) -> None:
        """Name the containers calibration will treat as ad-hoc, in the campaign log.

        A role comes from the container's NAME -- `scenario`, `simulation`, `sut` -- and
        there is no way to declare one. A container named anything else therefore gets the
        ad-hoc bootstrap rather than its role's, and is sized on the SUSTAINED figure rather
        than the peak once measured.

        For a system under test called something else, both are wrong and only the first is
        loud: too small a bootstrap OOMs or throttles and stops the campaign, while sizing
        the thing under test on its sustained figure just lets it throttle mid-plan, which
        looks like the stack failing. So it is said up front, at INFO's louder neighbour, in
        the log the campaign keeps.

        Only under `calibrated`: with a declared figure the name decides nothing.
        """
        from robovast.common.config import CONTAINER_ROLES  # noqa: PLC0415

        plan = getattr(self, "plan", None)
        if plan is None or not self._sizing_is_calibrated():
            return
        adhoc = sorted(c.name for c in plan.containers
                       if not set(getattr(c, "roles", ()) or ()) & set(CONTAINER_ROLES))
        if not adhoc:
            return
        logger.warning(
            "execution.sizing is calibrated and %s %s not named after a role (%s), so each "
            "takes the ad-hoc bootstrap and is sized on its sustained use rather than its "
            "peak. If one of them is the system under test, rename it to '%s' -- the peak "
            "rule exists so the thing under test never throttles mid-plan, and it keys on "
            "the name.",
            ", ".join(adhoc), "is" if len(adhoc) == 1 else "are",
            "/".join(CONTAINER_ROLES), "sut")

    def _sizing_is_calibrated(self) -> bool:
        """Whether this campaign's reservations are measured rather than declared.

        Defaults to False for a runner with no campaign behind it -- the offline manifest
        emit and `vast prepare` -- so those keep refusing a pod that declares nothing, which
        is still the fault there: nothing is going to measure it.
        """
        return getattr(self, "sizing_mode", "fixed") == "calibrated"

    def _job_sizing(self, job, total_jobs, node_figures=None):
        """What one of this batch's pods asks the scheduler for, summed over its containers.

        Takes a *rendered* job manifest, not ``self.manifest``. That distinction cost a live
        run: the base manifest carries only the main container, because the sidecars -- where
        the simulator and the system under test live, and so nearly all of the request -- are
        appended per job in :meth:`_build_job_manifest`. Sizing from the base counted 1 core
        of a 4.75-core pod, and the queue admitted a whole batch at once.

        Every job of a batch is the same shape, so one rendering serves the batch.

        Native sidecars are included: Kubernetes adds a ``restartPolicy: Always`` init
        container's requests to the pod's effective total, and so does the scheduler.
        """
        from .kube_client import parse_resource  # noqa: PLC0415
        from .node_admission import JobSizing  # noqa: PLC0415

        spec = self.create_job_manifest(
            job, total_jobs, node_figures=node_figures)["spec"]["template"]["spec"]
        cpu = 0.0
        memory = 0
        gpu = 0
        containers = list(spec.get("containers") or [])
        containers += [c for c in (spec.get("initContainers") or [])
                       if c.get("restartPolicy") == "Always"]
        unsized = []
        for container in containers:
            requests = (container.get("resources") or {}).get("requests") or {}
            container_cpu = parse_resource(requests.get("cpu"))
            if container_cpu <= 0:
                unsized.append(container.get("name") or "<unnamed>")
            cpu += container_cpu
            memory += int(parse_resource(requests.get("memory")))
            gpu += int(parse_resource(requests.get(GPU_RESOURCE)))
        # A pod that asks for nothing "fits" every node, so the queue would admit the whole
        # plan in one pass -- the mass submission it exists to prevent, with no error
        # anywhere and preflight passing trivially. Refused at launch rather than paced into
        # a cluster that cannot hold it.
        #
        # Under `sizing: calibrated` a zero declaration is the NORMAL case rather than the
        # fault: the figure is measured per node and the bootstrap allocation is what the
        # first job asks for. What must still be refused is a pod that reaches admission
        # with no figure from either source, which is `_bootstrap_sizing` returning nothing.
        if cpu <= 0 and not self._sizing_is_calibrated():
            raise CampaignConfigError(
                "No container declares execution.containers.<name>.resources.cpu "
                f"({', '.join(unsized)}), so this campaign's pod would be admitted as "
                "needing zero cores and its whole plan created at once. Declare cpu (and "
                "memory) for the containers that do the work, or set "
                "execution.sizing: calibrated to have them measured per node.")
        if unsized and not self._sizing_is_calibrated():
            # Not fatal -- the queue still paces on what was declared -- but it paces on
            # less than the pod actually takes, so the cluster is oversubscribed by
            # whatever these use.
            logger.warning(
                "Campaign %s: %s declare no resources.cpu, so admission sizes this pod at "
                "%g cores and undercounts what it really takes. Declare cpu for every "
                "container.", self.campaign, ", ".join(unsized), cpu)
        return JobSizing(cpu=cpu, memory=memory, gpu=gpu)

    def get_remaining_jobs(self, job_names):
        """Which of *job_names* are still running, in one listing. See
        :func:`~.admitted_jobs.running_jobs`; a Job its deadline killed is named on the way.
        """
        label = f"jobgroup=scenario-runs,campaign-id={_label_safe_campaign(self.campaign)}"
        return running_jobs(self.k8s_batch_client, self.namespace, label, job_names,
                            on_status=self._log_if_deadline_killed)

    def _log_if_deadline_killed(self, job_name, status):
        """Emit a clear, greppable WARNING the first time *job_name* is seen to have
        been force-killed by ``activeDeadlineSeconds``.

        Kubernetes marks such a Job with a ``Failed`` condition whose reason is
        ``DeadlineExceeded``. These runs typically produce no ``/test.xml`` artifact,
        so this log line is the record that the job was hung and hard-stopped — for
        later analysis (grep ``HARD-KILLED by activeDeadlineSeconds``)."""
        if status is None or job_name in self._deadline_killed:
            return
        for cond in (status.conditions or []):
            if cond.type == "Failed" and cond.reason == "DeadlineExceeded":
                # ``_deadline_killed`` is a class-level frozenset for offline runners;
                # promote to an instance set before recording.
                if not isinstance(self._deadline_killed, set):
                    self._deadline_killed = set()
                self._deadline_killed.add(job_name)
                logger.warning(
                    "Campaign %s batch %s: job %s HARD-KILLED by activeDeadlineSeconds "
                    "(%ss per run it held) — likely hung, no self-shutdown.",
                    self.campaign, self._batch_tag, job_name, self._deadline_seconds)
                return

    def cleanup_jobs(self, campaign=None):
        """Delete jobs. If campaign is given, only delete jobs with that campaign-id label."""
        label_selector = "jobgroup=scenario-runs"
        if campaign is not None:
            label_safe = _label_safe_campaign(campaign)
            label_selector = f"jobgroup=scenario-runs,campaign-id={label_safe}"
        try:
            logger.debug(f"Deleting jobs with label selector '{label_selector}'")
            self.k8s_batch_client.delete_collection_namespaced_job(
                namespace=self.namespace,
                label_selector=label_selector,
                body=client.V1DeleteOptions(
                    grace_period_seconds=0, propagation_policy="Background"
                ),
            )
            logger.info("Successfully deleted scenario-runs jobs")
        except client.rest.ApiException as e:
            logger.error(f"Error deleting jobs with label selector: {e}")

    def cleanup_pods(self, campaign=None):
        """Delete pods. If campaign is given, only delete pods with that campaign-id label."""
        label_selector = "jobgroup=scenario-runs"
        if campaign is not None:
            label_safe = _label_safe_campaign(campaign)
            label_selector = f"jobgroup=scenario-runs,campaign-id={label_safe}"
        try:
            logger.debug(f"Deleting pods with label selector '{label_selector}'")
            self.k8s_client.delete_collection_namespaced_pod(
                namespace=self.namespace,
                label_selector=label_selector,
                body=client.V1DeleteOptions(
                    grace_period_seconds=0, propagation_policy="Background"
                ),
            )
            logger.debug("Successfully cleaned up scenario-runs pods")
        except client.rest.ApiException as e:
            logger.error(f"Error deleting pods with label selector: {e}")

    def get_job_manifest(self, image: str, resources: dict, env: list,
                         run_as_user: int = None) -> dict:
        """Generate the base Kubernetes job manifest from templates.

        Args:
            image: Image for the container the scenario runs in
            resources: Resource limits/requests for that container (cpu, memory)
            env: List of environment variables
            run_as_user: UID to run container as (defaults to 1000 if None)

        Returns:
            Dictionary containing the job manifest
        """
        if run_as_user is None:
            run_as_user = 1000

        # Normalize resources: may be a dict or a Pydantic model
        if hasattr(resources, 'cpu'):
            # `gpu` is carried through here too. Listing only cpu/memory silently dropped
            # a declared GPU for any model-shaped input, which is exactly the shape of
            # failure this whole path has to avoid: no error, just software rendering.
            resources = {'cpu': resources.cpu, 'memory': resources.memory,
                         'gpu': getattr(resources, 'gpu', None)}

        # Resolve per-cluster resource values for the active Kubernetes context
        resources = resolve_resources(resources, self.kube_context)

        self.env = env or []

        logger.debug(f"Using run_as_user={run_as_user} for job containers")

        # The per-job values stay placeholders here, stamped on each Job built from this
        # (`_build_job_manifest`); the campaign's own values are known now.
        manifest = campaign_job_manifest(
            name="$JOB_NAME", namespace=self.namespace, jobgroup="scenario-runs",
            campaign_id=self.campaign, ttl_seconds=SCENARIO_JOB_TTL_SECONDS,
            annotations={"total-job-num": "$TOTAL_JOB_NUM"},
            pod_name="scenario-runs", pod_annotations={"job-name-full": "$JOB_FULL_NAME"},
            pod_spec=yaml.safe_load(POD_TEMPLATE.format(
                image=image, pull_policy=pull_policy_for(image))))

        # No queue-membership label, deliberately: this Job is admitted by RoboVAST's own
        # controller (node_admission.AdmissionController), which creates it only once the
        # cluster has room for it, so there is nothing left for an external queue to gate.
        # Ordering across concurrent campaigns is the controller's too, by campaign start
        # time, so no priority-class label carries it either.

        main_container = manifest['spec']['template']['spec']['containers'][0]
        main_container.setdefault('securityContext', {})['runAsUser'] = run_as_user

        stamp_resources(main_container, resources)
        # In the stepped shape the simulator IS this container, so this is where its GPU
        # goes; in the ROS shape the sidecar below carries it instead.
        main_env = main_container.setdefault('env', [])
        self._apply_gpu_to_container(
            main_container, main_env,
            self._gpu_request(resources, getattr(getattr(self, "plan", None), "main", None)))

        # Add custom environment variables
        if env:
            for env_var in env:
                if isinstance(env_var, dict):
                    for key, value in env_var.items():
                        main_container.setdefault('env', []).append({
                            'name': key,
                            'value': str(value)
                        })
        return manifest

    def _pin_image_refs(self, cache, *, images_fixed: bool = False) -> None:
        """Fix every image ref this campaign's pods run to the digest it names now.

        Before the pods are written, which gets three things at once:

        * the kubelet stops re-contacting the registry for an image the node already has,
          because a digest ref takes ``IfNotPresent`` (see :func:`pull_policy_for`);
        * every pod of the campaign provably runs the same bytes, instead of a floating
          tag that may be re-pushed between batch 1 and batch 50 -- a campaign whose
          system under test changes underneath it is not one experiment;
        * the launch record and ``execution.yaml`` name what ran rather than what was asked
          for, which is what a replay of the campaign runs from.

        *cache* is the backend's per-campaign dict, so a sweep asks the registry once for
        each distinct ref and not once per batch.

        **Refuses rather than runs a tag.** A ref whose digest cannot be read -- a registry
        that does not have it, does not answer, or will not name the bytes -- would leave the
        campaign running bytes nothing recorded, and every replay of it unable to say what it
        repeats. The refusal names each such ref and why, before any pod exists.

        *images_fixed* is a replay (``RunOptions.images_fixed``): every ref is a digest from
        the launch record already, nothing is asked of the registry, and a ref that is not
        one is refused as a gap in that record rather than resolved.
        """
        if cache is None:
            cache = {}
        try:
            self._ensure_k8s_initialized()
        except Exception:  # noqa: BLE001 - offline manifest emit and tests reach no cluster
            logger.debug("no cluster to resolve image digests against", exc_info=True)
        sidecar = self._sidecar_image
        # Which containers run each ref, so a refusal can say what it is refusing.
        users: dict = {}
        for container in self.plan.containers:
            if container.image:
                users.setdefault(container.image, []).append(f"container {container.name!r}")
        users.setdefault(sidecar, []).append("the sidecar")
        if self.image:
            users.setdefault(self.image, ["the scenario container"])
        if images_fixed:
            unfixed = sorted(ref for ref in users if not image_is_pullable(ref))
            if unfixed:
                raise CampaignConfigError(
                    "the launch record this campaign replays fixes no digest for "
                    + "; ".join(f"{', '.join(users[ref])} ({ref})" for ref in unfixed)
                    + ". A replay runs only recorded digests, and resolving these now could "
                      "run bytes the source campaign never ran.")
        for ref in sorted(users):
            if not cache.get(ref):
                cache[ref] = self._resolve_digest(ref)

        def pinned(ref):
            return cache.get(ref) or ref

        unpinned = {ref: users[ref] for ref in sorted(users)
                    if not image_is_pullable(cache.get(ref) or "")}
        self._refuse_unpinned_images(unpinned)
        import dataclasses  # noqa: PLC0415 - only this method rebuilds the plan
        self.plan = dataclasses.replace(self.plan, containers=tuple(
            dataclasses.replace(c, image=pinned(c.image)) if c.image else c
            for c in self.plan.containers))
        self._sidecar_image = pinned(sidecar)
        self.image = pinned(self.image) if self.image else self.image
        moved = {ref: got for ref, got in cache.items() if got and got != ref}
        if moved:
            logger.info("Pinned %d image ref(s) to their digests for %s: %s",
                        len(moved), self.campaign,
                        ", ".join(f"{r} -> {d.rsplit('@', 1)[-1]}"
                                  for r, d in sorted(moved.items())))

    def build_lock(self, image: str) -> dict:
        """The build lock inside *image*, read from the registry; ``{}`` when unreadable.

        On the runner because this is where the registry credentials live -- the same ones
        :meth:`_resolve_digest` uses, resolved from this deployment's pull Secret. The
        backend cannot do it: it has no Kubernetes client of its own, so it holds the cache
        and lets a runner fill it.

        Cached per campaign, not per batch: what an image contains cannot change between two
        batches of one campaign, and the read fetches a layer.
        """
        if not image:
            return {}
        if image in self._build_lock_cache:
            return self._build_lock_cache[image]
        from robovast.service.image_build import parse_build_manifest_files  # noqa: PLC0415

        from .registry_client import manifest_build_lock  # noqa: PLC0415
        lock = {}
        try:
            registry = self.cluster_config.get_registry_config()
            lock = parse_build_manifest_files(manifest_build_lock(
                image, dockerconfigjson=self._registry_dockerconfig(registry),
                insecure=getattr(registry, "insecure", False),
                ca_path=self._registry_ca_path(registry)))
        except Exception:  # noqa: BLE001 - a record must never fail a campaign
            logger.warning("could not read the build lock of %s", image, exc_info=True)
        self._build_lock_cache[image] = lock
        return lock

    def _refuse_unpinned_images(self, unresolved: dict) -> None:
        """Refuse the campaign when an image it runs could not be fixed to a digest.

        *unresolved* is ``{ref: [what runs it]}``. Asked with the **pull** credential, which is
        the question the kubelet asks a moment later, and before any pod exists: a refusal
        costs no pods, where launching would leave the campaign running bytes nothing recorded.

        Every ref is named with the registry's own answer, because the three need different
        responses: an image the registry does not have was never pushed and has to be built,
        a registry that did not answer has to be reached, and one that will not name the bytes
        has to be configured to. One refusal lists them all, so a reader fixes every one
        rather than relaunching to find the next.
        """
        if not unresolved:
            return
        from .registry_client import digest_unread_reason  # noqa: PLC0415 - optional path
        registry, no_registry = None, ""
        try:
            registry = self.cluster_config.get_registry_config()
        except Exception as exc:  # noqa: BLE001 - reported as the reason, not swallowed
            no_registry = f"this deployment has no registry to ask ({exc})"
        reasons = {}
        for ref in unresolved:
            if no_registry:
                reasons[ref] = no_registry
                continue
            try:
                reasons[ref] = digest_unread_reason(
                    ref, dockerconfigjson=self._registry_dockerconfig(registry),
                    insecure=getattr(registry, "insecure", False),
                    ca_path=self._registry_ca_path(registry))
            except Exception as exc:  # noqa: BLE001 - the failure IS the reason
                reasons[ref] = f"reading it failed: {exc}"
        raise CampaignConfigError(
            f"refusing to launch {self.campaign}: every image a campaign runs is fixed to a "
            f"digest before any pod starts, and {len(unresolved)} could not be:\n"
            + "\n".join(f"  {ref} ({', '.join(unresolved[ref])}): {reasons[ref]}"
                        for ref in sorted(unresolved))
            + "\nChecked before any pod was created, with the credential the kubelet uses. An "
              "image robovast builds for a campaign is identified by its inputs, so one the "
              "registry does not have has never been pushed -- rebuild it (vast image build) "
              "and launch again. If the image is one you supplied, check the reference and its "
              "pull credentials. A registry that did not answer is retried by launching again.")

    def _check_image_compat(self) -> None:
        """Refuse the campaign here if this host cannot drive the image its pods will run.

        Asked at **submission**, host-side, which is where a workload's admission is decided
        everywhere else -- rather than by the workload inspecting its own image, which can only
        report a mismatch by failing one init container per job in the batch.

        The refs are pinned to digests immediately above, so this binds to the exact bytes the
        pods will run, and a refusal costs no pods at all.

        **Fail closed.** A compat check that cannot read the image has not established
        anything -- and running anyway is how an incompatible image becomes a campaign that
        fails obscurely halfway through. ``ROBOVAST_SKIP_IMAGE_COMPAT_CHECK`` is the
        documented way past this check for the case it cannot distinguish: a registry that is
        briefly unreachable. It waives the label read only; the digest the pin above needs is
        never waived.

        The **scenario image only**. The sidecar sets no label and a user's system-under-test
        is not a robovast image at all, so an absent label on those means "not applicable",
        not "unreadable" -- failing closed on them would refuse every campaign with a SUT.
        """
        from robovast.common.execution import check_image_compat  # noqa: PLC0415

        if not self.image:
            return
        if os.environ.get("ROBOVAST_SKIP_IMAGE_COMPAT_CHECK"):
            logger.warning(
                "Image protocol check skipped for %s: ROBOVAST_SKIP_IMAGE_COMPAT_CHECK is set. "
                "The campaign runs without having established that this host can drive %s.",
                self.campaign, self.image)
            return
        labels = self._image_labels(self.image)
        # `None` is "the registry could not be asked", `{}` is "asked, and it carries no
        # labels". Only the second says anything about the image, so only the second may be
        # answered with "rebuild it" -- see check_image_compat's `unreadable`.
        unreadable = labels is None
        raw = ((labels or {}).get(COMPAT_VERSION_LABEL) or "").strip()
        version = int(raw) if raw.isdigit() else None
        if version is not None:
            source = "registry label"
        elif unreadable:
            source = "the registry would not answer for it"
        else:
            source = f"the registry reports no {COMPAT_VERSION_LABEL} label on it"
        problem = check_image_compat(self.image, version=version, source=source,
                                    unreadable=unreadable)
        if problem:
            raise CampaignConfigError(
                f"{problem}\n"
                f"Checked before any pod was created, against the digest these pods would "
                f"run. Set ROBOVAST_SKIP_IMAGE_COMPAT_CHECK=1 to run anyway -- which is the "
                f"right move only when the registry is unreachable and you know the image.")

    def _image_labels(self, ref: str):
        """Every label *ref* carries per the registry, or ``None`` if it could not be asked.

        The three states `manifest_labels` reports, passed through rather than flattened: a
        caller deciding whether to RUN *ref* must not read "could not ask" as "carries no
        labels". Anything raised on the way is `None` too -- it is another way of not having
        asked.
        """
        from .registry_client import (LAUNCH_PATIENCE,  # noqa: PLC0415 - optional path
                                      manifest_labels)
        if ref in self._image_label_cache:
            return self._image_label_cache[ref]
        labels = None
        try:
            registry = self.cluster_config.get_registry_config()
            # The patient budget, because this read decides whether a campaign launches:
            # unread means refused, and the outage that makes it unread -- concurrent
            # multi-gigabyte pulls after a service upgrade starving a small request of
            # egress -- lasts minutes. Every other caller of this reader keeps the short
            # default, since a status read that stalls for minutes is worse than one that
            # says it does not know.
            labels = manifest_labels(
                ref, dockerconfigjson=self._registry_dockerconfig(registry),
                insecure=getattr(registry, "insecure", False),
                ca_path=self._registry_ca_path(registry),
                patience_s=LAUNCH_PATIENCE)
        except Exception:  # noqa: BLE001 - "could not ask" is an answer; the caller decides
            # Warning, not debug. This path makes the compat check refuse the campaign, and a
            # refusal whose cause is only visible at debug level is one nobody can act on: the
            # incident that motivated this was diagnosable solely because registry_client
            # happened to log its own warning a line earlier.
            logger.warning("could not read the labels of %s, so this campaign cannot be "
                           "checked against it", ref, exc_info=True)
        self._image_label_cache[ref] = labels
        return labels

    def _resolve_digest(self, ref: str) -> str:
        """*ref* as ``repo@sha256:…`` if this deployment's registry will say, else ``""``.

        Uses the **pull** credential, because the question is what the kubelet will
        resolve the ref to, and the kubelet uses that one. A ref that is a digest already is
        returned as it is, without a registry: it names the bytes, and a replay's refs are
        all of this kind.
        """
        from .registry_client import manifest_digest  # noqa: PLC0415 - optional path
        if image_is_pullable(ref):
            return ref
        try:
            registry = self.cluster_config.get_registry_config()
        except Exception:  # noqa: BLE001 - a registry is optional
            return ""
        try:
            return manifest_digest(
                ref, dockerconfigjson=self._registry_dockerconfig(registry),
                insecure=getattr(registry, "insecure", False),
                ca_path=self._registry_ca_path(registry))
        except Exception:  # noqa: BLE001 - "" is refused by the caller, with the reason
            logger.warning("could not resolve %s to a digest", ref, exc_info=True)
            return ""

    def _registry_dockerconfig(self, registry) -> str:
        """The pull Secret's ``.dockerconfigjson``, or ``""``. Never returned to a client."""
        return registry_dockerconfig(self.k8s_client, self.namespace, registry)

    def _registry_ca_path(self, registry) -> str:
        """The registry CA materialised to a file for ``requests``' ``verify=``, or ``""``.

        Cached on the instance: one file per runner, not one per ref.
        """
        if self._registry_ca_file is not None:
            return self._registry_ca_file
        self._registry_ca_file = registry_ca_file(self.k8s_client, self.namespace, registry)
        return self._registry_ca_file

    def _discover_gpu_support(self) -> None:
        """Record whether this cluster can schedule GPUs, and how they must be requested.

        Both answers come from the live cluster, so a campaign needs no per-cluster
        configuration to do the right thing: the same ``.vast`` renders on a GPU where one
        is advertised and in software where none is. A cluster that cannot answer is a
        cluster without GPUs as far as this run is concerned -- never an error, because a
        CPU-only cluster is the ordinary case and must behave exactly as it did before.
        """
        self._gpu_capacity = 0
        self._gpu_runtime_class = None
        try:
            from .kubernetes_gpu import get_cluster_allocatable_gpus, gpu_runtime_class_for
            self._gpu_capacity = get_cluster_allocatable_gpus(
                kube_context=self.kube_context)
            if self._gpu_capacity:
                # Asked rather than assumed, and "cannot tell" is not "no" -- see
                # gpu_runtime_class_for for why an unreadable answer still names the class.
                self._gpu_runtime_class = gpu_runtime_class_for(
                    kube_context=self.kube_context)
        except Exception as exc:  # noqa: BLE001 - absence of GPUs is not a failure
            logger.debug("Could not determine GPU support (%s); assuming none", exc)

    def _gpu_request(self, resources, container=None) -> int:
        """How many GPUs one container requests: ``resources.gpu``, none unless declared.

        Opt-in, not "one wherever the cluster has one": a request is charged against
        ``nvidia.com/gpu`` at admission, and time-slicing replicas cap concurrency
        (:data:`DEFAULT_GPU_REPLICAS`), so a device claimed by a campaign that never renders
        caps it for nothing. A world with a camera or image sensor declares ``gpu: 1``.
        """
        declared = (resources or {}).get('gpu')
        return 0 if declared is None else int(declared)

    def _apply_gpu_to_container(self, spec, env_list, count) -> None:
        """Put *count* GPUs on one container spec, with the env the runtime needs."""
        if not count:
            return
        # Both requests and limits. Kubernetes defaults one from the other when a *Pod* is
        # created, but admission sizes a job from the Job's pod *template*, which no pod has
        # been created from yet -- so a request left empty is measured as zero GPUs and the
        # job is admitted onto a node with none.
        spec['resources'].setdefault('requests', {})[GPU_RESOURCE] = str(count)
        spec['resources'].setdefault('limits', {})[GPU_RESOURCE] = str(count)
        # NVIDIA_VISIBLE_DEVICES is deliberately NOT set, and the asymmetry with a plain
        # `docker run --gpus` (which sets it to `all`) is the point: there, nothing allocates
        # devices, so the container must claim them. Here the device plugin injects the
        # UUID it allocated into exactly the container that requested one, and overriding
        # that with `all` would hand every container every GPU regardless of quota.
        env_list.append({'name': 'NVIDIA_DRIVER_CAPABILITIES',
                         'value': GPU_DRIVER_CAPABILITIES})

    def _apply_pod_gpu_runtime(self) -> None:
        """Set ``runtimeClassName`` when any container of the plan wants a GPU.

        ``runtimeClassName`` is a pod field with no per-container form, so one container
        asking for a GPU decides it for the pod. On RKE2 it is also the only thing that
        makes the request usable: nvidia is a registered runtime rather than the default
        one, so without it the kubelet allocates the device and the container gets no
        driver, no ``/dev/dri`` and no way to render -- while the quota is still charged.
        """
        plan = getattr(self, "plan", None)
        if plan is None or not getattr(self, "_gpu_runtime_class", None):
            return
        wants = any(self._gpu_request(resolve_resources(c.resources, self.kube_context), c)
                    for c in plan.containers)
        if wants:
            self.manifest['spec']['template']['spec']['runtimeClassName'] = \
                self._gpu_runtime_class

    def gpu_resources_requested(self) -> bool:
        """Whether any container of this campaign requests a GPU.

        No longer feeds an admission pre-flight: the GPU count now travels in the
        ``JobSizing`` the controller admits against, so a request no node can satisfy is
        caught by ``preflight`` alongside cpu and memory rather than by a separate check
        that a queue's quota covered the resource at all.
        """
        plan = getattr(self, "plan", None)
        if plan is None:
            return False
        return any(self._gpu_request(resolve_resources(c.resources, self.kube_context), c)
                   for c in plan.containers)

    def _capture_image_digest(self, job_label: str) -> None:
        """Record the immutable digest the run pods actually used for the SUT image.

        Two sources, and the order matters. The **plan** was pinned to digests before any pod
        was written, so it answers for every container without a cluster round trip and without
        a pod having to still exist, and it is what the launch record holds. The batch's
        **pods** are then read for the containers the plan does not name (the data-plane
        containers; the scenario container under its pod name ``robovast``).

        Best-effort on the pod half only: an unreadable status leaves whatever the plan already
        established, and never blocks the campaign.
        """
        if self._resolved_image_digest and self._resolved_image_digests:
            return  # already captured (search mode calls this per batch)
        # Both halves, not just the singular: up-front pinning fills `_resolved_image_digest`
        # on the FIRST call, so guarding on it alone made every later batch return here -- and
        # a per-container digest the first batch missed could then never be filled in by a
        # later one. That is half of how a campaign ends up with `image_revision` recorded and
        # `image_revisions` absent.
        #
        # A ref pinned BEFORE the pods were written is already the digest those pods ran:
        # a digest ref cannot resolve to different bytes, so there is nothing to read back.
        # Taking it here is what up-front pinning promised ("execution.yaml records what ran
        # rather than what was asked for") and what this method did not do -- it read the
        # digest off the batch's pods instead, which is a race a SHORT batch loses: its pods
        # are reaped before the read, and `image_revision` is written "unknown" for a
        # campaign whose image was pinned all along. The pod read below still runs: it is
        # the only source of a PER-CONTAINER digest.
        if self.image and "@sha256:" in self.image and not self._resolved_image_digest:
            self._resolved_image_digest = self.image
        # The same argument, per container. `_pin_image_refs` resolved every ref in the plan to
        # a digest before any pod was written, so the plan already holds the per-role answer the
        # pod read below goes looking for -- and holds it whether or not there is a pod left to
        # ask. Seeding from it is what makes the record survive the case that produced this
        # comment: a RESUME, whose pods were reaped long before it started, recording a perfectly
        # good `image_revision` from the pin above and no `image_revisions` at all.
        planned = getattr(getattr(self, "plan", None), "containers", ()) or ()
        per_role = {c.name: c.image for c in planned
                    if c.image and "@sha256:" in c.image}
        try:
            pods = self.k8s_client.list_namespaced_pod(
                self.namespace, label_selector=job_label).items
            # Sidecars are NATIVE sidecars now, so they report under
            # init_container_statuses; reading only container_statuses would see the
            # scenario container alone and pin every role to its digest.
            statuses = [cs for pod in pods
                        for cs in ((pod.status.container_statuses or [])
                                   + (pod.status.init_container_statuses or []))]
            digest = resolve_image_digest(statuses, self.image)
            # One digest per container, so a consumer can ask for the image a PARTICULAR
            # role ran. The single `image_revision` is the scenario container's, which is
            # the wrong answer for anything the simulator produced: the run view compiles
            # a run's geometry from the world the recording names, and that world and its
            # exporter live in the simulation image. Keyed on the container's own digest,
            # it was compiled -- or rather, failed to compile -- in the scenario image.
            # The pod read only FILLS what the plan does not name -- the data-plane containers,
            # and the scenario container under its pod name `robovast`. A planned container
            # was pulled by the digest the launch record holds, so those bytes are that digest,
            # and keeping the record's spelling of it is what keeps `image_revisions` and
            # `launch.yaml` from naming one image two ways.
            observed = {}
            for cs in statuses:
                name = getattr(cs, "name", None)
                pullable = pullable_digest(getattr(cs, "image_id", None))
                if name and pullable and name not in observed:
                    observed[name] = pullable
            per_role = {**observed, **per_role}
        except Exception as exc:  # noqa: BLE001 - never block the run on a status read
            logger.debug("Could not resolve SUT image digest for %s: %s",
                         self.campaign, exc)
            digest = ""
        if per_role:
            self._resolved_image_digests = per_role
        if digest and not self._resolved_image_digest:
            self._resolved_image_digest = digest
            logger.info("Pinned SUT image for %s to %s", self.campaign, digest)

    # -- in-pod execution ---------------------------------------------------

    def _invalidate_restarted_jobs(self, job_label, job_names, jobs_by_name,
                                   campaign_root) -> None:
        """Drop every job of this batch whose container crashed and was restarted, or whose
        scenario container ended without writing its done marker.

        The response to a restart, and the whole of it. Each job is recorded in the
        intervention ledger, its evidence captured while the pod still exists, and then
        deleted -- ``get_remaining_jobs`` treats a gone Job as finished, so the batch drains
        around the hole exactly as it does for an operator's ``stop_job``. Its siblings
        finish, the cell scores over the samples it has left, and a cell that lost all of
        them degrades to ``no_sample``, which the search loop already handles.

        Order matters and is the same as ``stop_job``'s: record, *then* delete. The pod
        dies asynchronously and takes its evidence with it.
        """
        try:
            restarted = restarted_job_forensics(self.k8s_client, self.namespace,
                                                job_label, job_names=job_names)
        except Exception as exc:  # noqa: BLE001 - probe failed this iteration
            logger.warning("Batch %s: could not check for restarted containers: %s",
                           self._batch_tag, exc)
            return
        restarted = {**self._scenarios_ended_without_marker(job_label, job_names),
                     **restarted}
        for job_name, entry in sorted(restarted.items()):
            self._record_a_kill_at_a_measured_figure(job_name, entry, campaign_root)
            self._drop_job(job_name, entry["detail"], jobs_by_name=jobs_by_name,
                           campaign_root=campaign_root, forensics=entry)

    def _scenarios_ended_without_marker(self, job_label, job_names) -> dict:
        """The jobs whose scenario container ended without writing ``done.main``, as
        :func:`~.cluster_execution.restarted_job_forensics` would report them.

        The entrypoint sets the trap that writes the marker only once it reaches the
        post-run block, so a step before it that fails -- a tool missing from the image, a
        pre- or post-command that does not exist, a recorder that refuses its arguments --
        ends the container with no marker. The uploader and the file agent are regular
        containers waiting for it, so the pod would run on to its deadline.

        A pod whose scenario container has ended is asked, once it has been seen ended for
        :attr:`_MARKER_CHECK_GRACE_SECONDS`, whether the marker exists; the pod object
        cannot say, and a complete run's upload can outlast any fixed wait. A pod found to
        hold it is not asked again. A question that could not be answered is asked again
        on the next pass rather than read as an absent marker.
        """
        try:
            ended = scenario_ended_job_forensics(self.k8s_client, self.namespace,
                                                 job_label, job_names=job_names)
        except Exception as exc:  # noqa: BLE001 - probe failed this iteration
            logger.warning("Batch %s: could not check for ended scenario containers: %s",
                           self._batch_tag, exc)
            return {}
        if self._scenario_ended_seen is None:
            self._scenario_ended_seen = {}
        now = time.monotonic()
        out = {}
        for job_name, entry in sorted(ended.items()):
            pod_name = entry["pod_name"]
            if pod_name in self._done_marker_found:
                continue
            first_seen = self._scenario_ended_seen.setdefault(pod_name, now)
            if now - first_seen < self._MARKER_CHECK_GRACE_SECONDS:
                continue
            written = scenario_done_marker_written(self.namespace, pod_name,
                                                   entry["witness"])
            if written:
                self._done_marker_found = self._done_marker_found | {pod_name}
            elif written is False:
                out[job_name] = entry
        return out

    def _record_a_kill_at_a_measured_figure(self, job_name, entry, campaign_root) -> None:
        """Record a run lost to memory this campaign MEASURED, so the campaign can report it.

        **A measurement is a prediction about every run, and this run disproves it.** The probe
        sees one run's peak; every other run is sized from it, so a demand the probe did not see
        is not met once -- the same figure meets the next run, and the next. Nothing else in the
        loop says so: the invalidation above says a trial was lost, which is true of a flake too.

        Written to the campaign's own ledger rather than kept in memory, because the Job that
        carried the evidence is deleted moments later and the fact has to outlive it -- and
        because that ledger is what the service reads to report it (see
        ``ServiceBase._findings_from_record``).

        Only a figure this campaign measured is recorded: a container killed at what its author
        DECLARED is a campaign asking for too little, which the author states and this must not
        second-guess.
        """
        calibration = getattr(self, "_calibration", None)
        node = (entry or {}).get("node")
        figures = calibration.calibrated(node) if calibration and node else None
        if not figures:
            return
        for record in (entry or {}).get("containers") or ():
            if record.get("reason") != "OOMKilled":
                continue
            container = record.get("container")
            measured = (figures.get(container) or {}).get("memory_peak")
            if not measured:
                continue
            if (job_name, container) in self._sizing_recorded:
                continue
            self._sizing_recorded = self._sizing_recorded | {(job_name, container)}
            limit = to_bytes(record.get("memory_limit"))
            gib = 1024 ** 3
            at = f" at {limit / gib:.2f}GiB" if limit else ""
            try:
                record_intervention(
                    Path(campaign_root), kind=KIND_SIZING, job_dir="", job_name=job_name,
                    source="runner",
                    detail=(f"container {container} was OOM-killed{at} -- memory this campaign "
                            f"MEASURED on its node ({measured / gib:.2f}GiB peak)"))
            except Exception as exc:  # noqa: BLE001 - a record must not fail the response
                logger.warning("Batch %s: could not record the sizing fault for %s: %s",
                               self._batch_tag, job_name, exc)

    def _record_oom_kills_at_measured_figures(self, job_label, job_names,
                                              campaign_root) -> None:
        """Record the jobs whose pod ended on a container OOM-killed at a measured figure.

        The restart path sees a container the pod restarts, and a scenario container killed
        while its pod runs on. A kill that ended the pod is read here. Asked only once some
        node has figures: before that there is no measured figure to be killed at.
        """
        calibration = getattr(self, "_calibration", None)
        if calibration is None or not calibration.outcome().get("calibrated"):
            return
        try:
            killed = oom_killed_job_forensics(self.k8s_client, self.namespace, job_label,
                                              job_names=job_names)
        except Exception as exc:  # noqa: BLE001 - probe failed this iteration
            logger.warning("Batch %s: could not check for OOM-killed containers: %s",
                           self._batch_tag, exc)
            return
        for job_name, entry in sorted(killed.items()):
            self._record_a_kill_at_a_measured_figure(job_name, entry, campaign_root)

    def _drop_blocked_jobs(self, expired, reasons_by_job, jobs_by_name,
                           campaign_root) -> None:
        """Drop the jobs of this batch whose pod never started, once their grace is spent.

        The counterpart of :meth:`_invalidate_restarted_jobs` for the other way a job can
        fail to deliver a trial. A pod that cannot start has nothing to capture -- no
        container ever ran -- so this is that method without the forensics.

        The caller has already established that this is a *subset* of the batch (see the
        run loop); a whole batch that cannot start is a configuration fault and fails the
        campaign instead.
        """
        for job_name in sorted(expired):
            self._drop_job(job_name, f"pod never started -- {reasons_by_job[job_name]}",
                           jobs_by_name=jobs_by_name, campaign_root=campaign_root)

    def _drop_job(self, job_name, detail, *, jobs_by_name, campaign_root,
                  forensics=None) -> None:
        """Discard one job of this batch, record why, and let the batch drain around it.

        The single response to a job that cannot deliver a usable trial, whichever way it
        got there: a container the kubelet restarted (its state is gone) or a pod that
        never started at all. The job is recorded in the intervention ledger, its evidence
        captured while the pod still exists, and then deleted -- ``get_remaining_jobs``
        treats a gone Job as finished, so the batch drains around the hole exactly as it
        does for an operator's ``stop_job``. Its siblings finish, the cell scores over the
        samples it has left, and a cell that lost all of them degrades to ``no_sample``,
        which the search loop already handles.

        Order matters and is the same as ``stop_job``'s: record, *then* delete. The pod
        dies asynchronously and takes its evidence with it.

        *forensics* is the restart record whose container logs must be captured before the
        pod is collected; a job whose pod never started has none and passes ``None``.
        """
        if self._invalidated is None:
            self._invalidated = set()
        if job_name in self._invalidated:
            return
        self._invalidated.add(job_name)
        job = jobs_by_name.get(job_name)
        runs = job.run_keys if job else ()
        job_dir = f"_jobs/{self._job_artifact_path(job.index)}" if job else ""
        logger.warning(
            "Batch %s: invalidating job %s -- %s. Its %d run(s) are discarded; the "
            "rest of the batch continues.",
            self._batch_tag, job_name, detail, len(runs) or 1)
        # Evidence first, and never at the cost of the response: a diagnostic that
        # raises would turn the failure it documents into a different, worse one.
        if forensics is not None:
            try:
                self._capture_container_failures(forensics, job_name, job_dir, runs,
                                                 campaign_root)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Batch %s: could not capture evidence for %s: %s",
                               self._batch_tag, job_name, exc)
        try:
            record_intervention(
                Path(campaign_root), kind=KIND_INVALID, job_dir=job_dir,
                job_name=job_name, source="runner", detail=detail, runs=runs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Batch %s: could not record the invalidation of %s: %s",
                           self._batch_tag, job_name, exc)
        self._delete_job(job_name)

    def _delete_job(self, job_name) -> None:
        """Delete one Job of this campaign, tolerating one that has already gone.

        A 404 is the expected end of a race with the job controller, and it reports that
        what this asks for has happened -- so it is not an error to pass on.
        """
        try:
            self.k8s_batch_client.delete_namespaced_job(
                job_name, self.namespace, grace_period_seconds=0,
                propagation_policy="Background")
        except client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise

    def _capture_container_failures(self, entry, job_name, job_dir, runs,
                                    campaign_root) -> None:
        """Write what the dead containers of *job_name* died of, before the pod is gone.

        The one artifact with a deadline. A restarted container's previous log lives only
        as long as the kubelet keeps its pod, and this method is called moments before the
        Job is deleted -- so this is the last point at which the question "why did it die?"
        can still be answered at all. The campaign that motivated this had it answered by a
        single formatted sentence, hours later, with the pod long collected.
        """
        records = []
        for container in entry.get("containers") or ():
            record = dict(container)
            pod_name = record.get("pod_name")
            log_text, log_status = ("", "unavailable")
            if pod_name:
                log_text, log_status = previous_container_log(
                    self.k8s_client, self.namespace, pod_name, record["container"],
                    previous=record.get("log") != "current")
            record.update({
                "job_name": job_name,
                "job_dir": job_dir,
                "runs": list(runs),
                "batch": self._batch_tag,
                "detected_at": datetime.now(timezone.utc).isoformat(),
                "log_status": log_status,
                "log_lines": len(log_text.splitlines()) if log_text else 0,
                "log_tail": log_text,
            })
            records.append(record)
        record_container_failures(Path(campaign_root), records)

    def run_batch_in_pod(self, campaign_root: str, token: str):
        """Run one batch; its results land under *campaign_root* as the Jobs finish.

        *token* is the campaign's scoped data-plane token, minted by the service; it goes
        into the campaign's Secret here, before the first Job that needs it exists.
        """
        self._ensure_k8s_initialized()
        # Before anything is staged, probed or created: a job node alias that names no
        # usable node refuses the campaign here, so no Job of it ever exists.
        self._campaign_node_id()
        # And before the staging itself, which writes this batch's whole config tree and
        # mints the campaign's Secret: minutes on a large sweep, and every second of it
        # after a stop is work for a campaign that will not read it.
        self._raise_if_stopped("before staging")

        # 1. Prepare this batch's config tree + per-job parameter files, straight into the
        #    campaign root: that is what the Jobs' init containers fetch, and the campaign
        #    root is the campaign.
        prepare_campaign_configs(
            campaign_root, self.campaign_data, cluster=True,
            instance_type_command=_instance_type_command(self.cluster_config))
        # Everything this batch reads from the workspace has been read: what follows works
        # from the campaign's own copy, so the workspace may change from here.
        if self.on_configs_staged is not None:
            self.on_configs_staged()
        self._write_job_param_files(campaign_root, campaign_root)
        pod_access.ensure_campaign_secret(self.k8s_client, self.namespace, self.campaign,
                                          token)


        # 2. Build and submit one Job per job of the plan, then wait.
        # The up-front "can these jobs ever be admitted?" check is admission.preflight()
        # below: it asks whether the request fits any node's allocatable, which is the
        # question, asked of the cluster directly.
        jobs = self._build_jobs()
        total_jobs = len(jobs)
        # Derived rather than read back off a rendered manifest: under admission a job's
        # manifest is not built until there is room for it, but its name has to exist now --
        # the plan, the artifact paths and job_links all key on it, and they must agree.
        job_names = [_short_job_name(self.campaign, self._job_tag(job.index), job.index)
                     for job in jobs]
        # What the campaign root already holds. Empty for a campaign starting now -- so this
        # costs one `isfile` miss per job and changes nothing -- and, for one being re-entered
        # after its driver was taken away, the work that must not be run a second time. See
        # `_jobs_already_done`.
        done = self._jobs_already_done(jobs, campaign_root)
        if done:
            # Through the campaign's own logger, so this lands in its controller.log and
            # travels with the results: a campaign that lost part of a batch to a restart
            # is not the same artifact as one that ran clean, and it has to be able to say
            # so afterwards, not only while it is happening.
            logger.info("Batch %s: %d of %d job(s) already have every verdict; "
                        "adopting their results instead of re-running them.",
                        self._batch_tag, len(done), total_jobs)
            if self._state is not None:
                # And live, for whoever is watching the campaign right now.
                self._state.update(stage=f"resumed — adopted {len(done)} of {total_jobs} "
                                         f"job(s) finished before the restart")
        pending = [(job, name) for job, name in zip(jobs, job_names)
                   if job.index not in done]

        def _create_job(job, name, node_id=None):
            # The node's figures, or None while it is uncalibrated. **This is the same lookup
            # the queue made when it decided the job fits**, and it has to be: the queue
            # admits against JobSizing while Kubernetes reserves what the manifest says, so a
            # manifest built without them asks for the declared size on a node the queue
            # already counted as holding the smaller one -- over-admission, silently, on
            # exactly the nodes calibration was supposed to help.
            manifest = self.create_job_manifest(
                job, total_jobs, node_figures=self._node_figures(node_id))
            # Pinned to the node admission reserved room on, inside the operator's node
            # pool, so the placement and the reservation are one decision. See _pin.
            self._pin(manifest, node_id)
            try:
                self.k8s_batch_client.create_namespaced_job(namespace=self.namespace,
                                                            body=manifest)
            except client.exceptions.ApiException as exc:
                if exc.status == 409:
                    logger.debug("Batch %s: job %s already exists.", self._batch_tag, name)
                else:
                    raise

        from functools import partial  # noqa: PLC0415

        admission = self.admission
        job_label = f"jobgroup=scenario-runs,campaign-id={_label_safe_campaign(self.campaign)}"
        tracker = AdmittedJobs(
            admission=admission, owner=self.campaign, batch_api=self.k8s_batch_client,
            core_api=self.k8s_client, namespace=self.namespace, label_selector=job_label,
            blocked_grace=self._BLOCKED_GRACE_SECONDS,
            contended_grace=self._CONTENDED_GRACE_SECONDS,
            list_remaining=self.get_remaining_jobs)
        # The last moment before this batch exists on the cluster. A stop that arrived
        # while the configs were being staged has already had the service tear down
        # whatever Jobs were there; creating this batch's now would leave Jobs behind that
        # nothing asked for and nothing is waiting on.
        self._raise_if_stopped("before creating the jobs of")
        if not pending:
            # Every job this batch plans already has its results. Nothing to create and
            # nothing to queue -- and nothing to probe for either: calibration measures
            # nodes in order to place work on them, and there is none to place.
            logger.info("Batch %s: all %d job(s) already finished in an earlier life of "
                        "this campaign; waiting on nothing.", self._batch_tag, total_jobs)
        elif admission is None:
            # No queue: create everything at once. This is the path every offline caller
            # and every existing test takes.
            tracker.submit((name, None, partial(_create_job, job, name))
                           for job, name in pending)
            logger.info("Batch %s: created %d of %d job(s); waiting for completion...",
                        self._batch_tag, len(pending), len(job_names))
        else:
            from .node_admission import AdmissionRefused, campaign_start_key  # noqa: PLC0415

            # Kept for the record of what a calibrated node gave its runs (_note_allocation).
            self._sizing_template = (jobs[0], total_jobs)
            sizing = self._job_sizing(jobs[0], total_jobs)
            campaign_node = self._campaign_node_id()
            try:
                admission.preflight(sizing, node_id=campaign_node)
            except AdmissionRefused as exc:
                # Before a single job exists, because a request no node can hold otherwise
                # leaves the campaign waiting forever having created nothing -- and every
                # diagnosis path downstream reads pods, so none of them can see it.
                raise CampaignConfigError(str(exc)) from exc
            # Name -> index, kept because a finished job is reported by NAME and its
            # artifacts live under its INDEX. Recorded here, where the pairing already
            # exists, rather than re-derived from position later -- creation order varies
            # under admission and an index recovered by counting would be wrong.
            self._job_index_by_name = {n: j.index for j, n in zip(jobs, job_names)}
            # Name -> the runs it served, whose verdicts hold the trial windows its counters
            # are judged over.
            self._job_runs_by_name = {n: list(j.run_keys) for j, n in zip(jobs, job_names)}
            calibration = self._start_probes(jobs, total_jobs)
            # A confined campaign is pinned to its node and does NOT reserve it: it always
            # has another job queued, so a claim would renew for its whole life and shut
            # every lower-ranked campaign out of that node. See WorkItem.reserves.
            confinement = ({"pin": campaign_node, "reserves": False}
                           if campaign_node is not None else {})
            tracker.submit(
                ((name, sizing, partial(_create_job, job, name)) for job, name in pending),
                started_at=campaign_start_key(self.campaign),
                sizing_for_node=self._sizing_for_node(jobs[0], total_jobs, calibration),
                accepts_node=(calibration.accepts_work if calibration else None),
                **confinement)
            logger.info("Batch %s: queued %d of %d job(s) for admission; creating as "
                        "room appears...", self._batch_tag, len(pending), len(job_names))
        # Job name -> its planned work, so a restart can be resolved to the runs it ruins
        # and to the artifact dir the ledger keys on. Built here and NOT read back from
        # ``_transient/job_links.yaml``: that manifest is downloaded after this loop
        # (`_write_job_links`), so on the first batch it does not exist yet.
        jobs_by_name = dict(zip(job_names, jobs))

        last_blocked_log = 0.0
        # Per owner, so the campaign's own refusal and its probes' cannot starve each other
        # out of the rate limit: they are refused for different reasons at different moments,
        # and one shared timer prints whichever came first and hides the other.
        last_refusal_log: "dict[str, float]" = {}
        while True:
            self._raise_if_stopped("during")
            if admission is not None:
                # **Probes first, then the drain** (in `poll`). A node is held while its
                # probe is out and freed the moment that probe reports -- per node, so one
                # finishing does not wait for the others. Draining first spent that freedom
                # on the NEXT poll instead of this one, leaving a measured node idle for a
                # cycle for no reason.
                # **Asked before the probes are read, not after.** Both questions are
                # about the same pod, and the one that gets there first decides what the
                # campaign reports: a crashed probe's fragment reads as a bad measurement,
                # so collecting first ends the campaign naming a statistic and hiding the
                # container that died.
                self._fail_on_crashed_probes(job_label, campaign_root)
                self._collect_probes(campaign_root)
            # Deleting a Job is asynchronous, so one already dropped keeps reporting itself
            # blocked for a poll or two; its timer must not expire again.
            rnd = tracker.poll(ignore_blocked=self._invalidated or ())
            if rnd.given_up:
                # Read before `over`: a given-up Job is neither planned nor running, so a
                # batch of them is otherwise a batch that finished with every run empty.
                causes = "; ".join(f"{job}: {why}" for job, why in sorted(rnd.given_up.items()))
                raise CampaignConfigError(
                    f"{len(rnd.given_up)} job(s) of batch {self._batch_tag} could not be "
                    f"created after {CREATE_ATTEMPT_LIMIT} attempts each, so the batch cannot "
                    f"run. The API server's answer is the cause: {causes}")
            remaining, planned_count = rnd.remaining, rnd.planned
            if not planned_count:
                # Every job this batch defined exists, so an uncreated probe has nothing left
                # to size and its place in the queue is capacity held from the cluster.
                self.drop_probes_with_no_work_left_to_size()
            if admission is not None:
                # What the drain in `poll` found about space, published as it does.
                self._publish_space_wait(admission.space_shortfall())
            if admission is not None:
                for name in rnd.done:
                    self._refuse_a_bootstrap_that_did_not_hold(campaign_root, name)
            if rnd.over:
                # Cleared on the way out, not left to the next batch's first probe: between
                # those two moments the campaign is still in `running`, and a flag that
                # outlived its wait would suppress a verdict for a batch that is not queued
                # at all. Same failure `stage` had before a phase change learned to clear it.
                self._publish_capacity_wait(False)
                break
            if rnd.blocked is None:
                # Could not check pods this cycle: "unknown", and the grace timers stand.
                logger.warning("Batch %s: could not check for blocked jobs: %s",
                               self._batch_tag, rnd.blocked_error)
            blocked, contended = rnd.blocked, rnd.contended
            # Publish whether this batch can run at all. A reader cannot judge a per-run
            # deadline while every job is queued for capacity, and only this loop knows.
            # Written every cycle, including the False case, so the flag never outlives the
            # wait that set it.
            waiting = all_jobs_waiting_for_capacity(remaining, contended)
            if admission is not None and planned_count and not remaining:
                # A fact the queue holds, not something inferred from pods that do not exist:
                # inferring it reports a merely-queued campaign as stalled.
                waiting = True
            self._publish_capacity_wait(waiting)
            if blocked:
                # A Job whose pod can't start (bad/missing image, no pull creds, ...) stays
                # "active" with a Pending pod forever. Once its grace window is spent the
                # batch fails with Kubernetes' own message, so the campaign reports *why*
                # instead of hanging. The window depends on what the pod waits for: a pod
                # waiting its turn for a node or an image pull starts by itself, anything
                # else looks the same in ten minutes as in one (AdmittedJobs).
                now = time.monotonic()
                reasons = "; ".join(sorted(set(blocked.values())))
                if rnd.fresh:
                    last_blocked_log = now
                    logger.warning(
                        "Batch %s: %d of %d job(s) cannot start%s: %s",
                        self._batch_tag, len(blocked), len(job_names),
                        "" if any(j not in contended for j in blocked)
                        else " yet (waiting their turn)", reasons)
                elif now - last_blocked_log >= self._BLOCKED_LOG_INTERVAL_SECONDS:
                    # Re-state it periodically: at 2s per iteration the "still running"
                    # line below otherwise buries a 15-minute wait under 450 lines that
                    # look like progress.
                    last_blocked_log = now
                    logger.warning("Batch %s: %d of %d job(s) still cannot start after "
                                   "%.0fs: %s", self._batch_tag, len(blocked),
                                   len(job_names),
                                   now - min(tracker.blocked_since.values()), reasons)
                if rnd.expired:
                    # The whole batch, or part of it — and that is the whole distinction.
                    # Every job of a batch runs the same images with the same reservation,
                    # so a cause that lives in the CONFIGURATION blocks all of them: a
                    # reference that names nothing, a credential the registry refuses, a
                    # reservation no node can hold. Such a campaign must still fail here,
                    # and fail fast, because no batch of it will ever run.
                    #
                    # A cause that blocks only SOME of them is, by that fact alone, not in
                    # the configuration — it is the cluster this batch happened to land in.
                    # Failing the campaign for it would end a long search mid-flight over
                    # a few jobs of one batch, discarding every batch already finished.
                    # So those jobs are dropped, exactly as a restarted one is, and the batch
                    # runs on with what is left.
                    if len(blocked) == len(job_names):
                        raise CampaignConfigError(
                            f"none of this batch's {len(job_names)} scenario job(s) could "
                            f"start — Kubernetes reports: {reasons}. Every job of a batch "
                            f"runs the same images with the same reservation, so a whole "
                            f"batch blocked points at the campaign rather than at the "
                            f"cluster: an image reason at the execution image reference "
                            f"and its pull credentials, an OOMKilled init container at that "
                            f"step's memory limit, an Unschedulable one at a reservation no "
                            f"node can satisfy (the message above names it).")
                    self._drop_blocked_jobs(rnd.expired, blocked, jobs_by_name,
                                            campaign_root)
            # No grace period, deliberately: unlike a blocked pod, a restart has already
            # happened. The container lost its state, so every extra second spent waiting
            # buys a more convincing wrong answer rather than a chance of recovery.
            #
            # What is NOT deliberate is failing the campaign for it: one flaky sidecar in
            # one job of one batch would end a long search and orphan the batches that
            # had already finished. The trial is what the restart invalidates; the batch
            # around it is fine and the batches after it were never in question. So: drop
            # that job, record why, and keep going.
            self._invalidate_restarted_jobs(job_label, job_names, jobs_by_name,
                                            campaign_root)
            self._record_oom_kills_at_measured_figures(job_label, job_names, campaign_root)
            logger.info("Batch %s: %d/%d job(s) still running...",
                        self._batch_tag, len(remaining), len(job_names))
            if admission is not None and (planned_count or self._probes):
                # WHY nothing was created, not just that nothing was. The queue computes this
                # on every drain; without logging it an operator can see that a campaign is
                # waiting at "queued for capacity" and never what for. Rate-limited to
                # the blocked-log interval, because at 2s per iteration it would otherwise
                # repeat 450 times in a fifteen-minute wait.
                #
                # **Both owners, because a campaign queues its work and its probes
                # separately** and either can be the one that cannot be placed. The probes
                # are the case that was silent: refusals key on the item's owner, a probe's
                # owner is `<campaign>#probes`, and only the campaign's own key was ever
                # read -- so the queue recorded why a pinned probe could not be placed, on
                # every drain, and no one printed it. A campaign then ended on
                # `unmeasured_nodes` naming a cause it had never observed, six minutes after
                # the queue knew the real one. The `self._probes` half of the guard matters
                # for the same reason: once the campaign's own jobs are all created
                # `planned_count` is 0, which is exactly when an outstanding probe is the
                # only thing left waiting.
                for owner, what in ((self.campaign, "jobs"),
                                    (self._probe_owner(), "calibration probes")):
                    reason = admission.refusal(owner)
                    if not reason:
                        continue
                    if time.monotonic() - last_refusal_log.get(owner, 0.0) < \
                            self._BLOCKED_LOG_INTERVAL_SECONDS:
                        continue
                    last_refusal_log[owner] = time.monotonic()
                    logger.info("Batch %s: %s: %s", self._batch_tag, what, reason)
            self._poll_wait(2)
        # A stop that landed while the last jobs were being torn down leaves the loop
        # via the empty-remaining path; catch it here too before the result download.
        self._raise_if_stopped("during")
        # The loop breaks on an empty `remaining` BEFORE probing, so a restart in the last
        # job's last seconds is otherwise never seen. The pods are still here -- cleanup
        # runs at the end of this method -- so ask once more.
        self._invalidate_restarted_jobs(job_label, job_names, jobs_by_name, campaign_root)
        self._record_oom_kills_at_measured_figures(job_label, job_names, campaign_root)
        if self._invalidated and len(job_names) > 1 and \
                len(self._invalidated) >= len(job_names):
            # Every job of a multi-job batch dropped is not a flake, it is a fault they
            # share -- a world file that does not exist, an image that cannot run here.
            # Carrying on would spend the rest of the budget producing cells with no
            # sample, so this is the case still worth ending the campaign for, and it is
            # the backstop for dropping jobs one at a time rather than failing the batch
            # around them: losing part of a batch is survivable, losing all of it is a
            # verdict. A single-job batch is exempt: one flake is 100% of one job.
            raise CampaignConfigError(
                f"every job in batch {self._batch_tag} ({len(job_names)}) was dropped -- a "
                f"container restarted, a scenario container ended without its done marker, "
                f"or a pod that never started. That is a fault they "
                f"share, not a flake. Evidence: _execution/interventions.json for what was "
                f"dropped and why; _execution/container_failures.json and the "
                f"container_failure table for the crashes among them.")
        logger.info("Batch %s: all jobs finished.", self._batch_tag)
        self._capture_image_digest(job_label)
        if self._deadline_killed:
            logger.warning(
                "Batch %s: %d job(s) hard-killed on the deadline of %ss per run they held: %s",
                self._batch_tag, len(self._deadline_killed), self._deadline_seconds,
                ", ".join(sorted(self._deadline_killed)))

        # 3. The results are home: every Job's uploader delivered the pod's /out into the
        #    campaign before the Job counted as complete.
        # 4. Record this batch's <config>/<run>/job -> _jobs/<batch>/job-<idx> links, then
        #    materialise them as real symlinks now, so downstream readers resolve
        #    <run>/job/sysinfo.yaml during the driver's own metadata/postprocessing — as in
        #    a local run.
        self._write_job_links(campaign_root)
        create_job_links(campaign_root)

        # 5. Clean up this batch's jobs/pods (sequential batches share the
        #    campaign-id label, so only this batch's resources are present).
        self.cleanup_jobs(campaign=self.campaign)
        self.cleanup_pods(campaign=self.campaign)

    def _write_job_links(self, campaign_root: str):
        """Merge this batch's job-link entries into ``_transient/job_links.yaml``.

        ``<config>/<run>/job`` -> ``../../_jobs/<batch>/job-<idx>``. Accumulated across
        batches (the manifest is shared) and turned into real symlinks right after, and
        again by the archive writer. It accumulates through the same writer the archive
        side uses -- one definition of "merge", so the two cannot drift into disagreeing
        about what the campaign's links are.
        """
        write_job_links_manifest(
            os.path.join(campaign_root, "_transient"), self._build_jobs(), self._batch_tag,
            base=read_job_links(campaign_root))


def registry_dockerconfig(k8s_client, namespace: str, registry) -> str:
    """A registry's pull Secret as ``.dockerconfigjson`` text, or ``""``.

    Module level because two callers need the identical answer -- the batch runner, resolving
    digests before it writes pods, and the backend, reading a build lock out of the registry
    after the campaign has run. A second copy would be a second place for the Secret-name
    fallback to drift, and the symptom of a drift here is an empty read that looks exactly
    like an image with nothing to report.

    Never returned to a client, and never raised from: a credential that cannot be read means
    the registry cannot be asked, which every caller already handles.
    """
    import base64  # noqa: PLC0415
    name = getattr(registry, "pull_secret_name", "") or getattr(
        registry, "push_secret_name", "")
    if not name or k8s_client is None:
        return ""
    try:
        secret = k8s_client.read_namespaced_secret(name, namespace)
    except Exception:  # noqa: BLE001 - the probe is optional, the campaign is not
        return ""
    data = (secret.data or {}).get(".dockerconfigjson")
    if not data:
        return ""
    try:
        return base64.b64decode(data).decode()
    except (ValueError, UnicodeDecodeError):
        return ""


def registry_ca_file(k8s_client, namespace: str, registry) -> str:
    """The registry's CA written to a file for ``requests``' ``verify=``, or ``""``.

    Returns a fresh path each call; a caller that asks more than once caches it, because the
    file lives for the process.
    """
    name = getattr(registry, "ca_configmap_name", "")
    if not name or k8s_client is None:
        return ""
    try:
        cm = k8s_client.read_namespaced_config_map(name, namespace)
        pem = (cm.data or {}).get("ca.pem", "")
    except Exception:  # noqa: BLE001
        pem = ""
    if not pem:
        return ""
    fd = tempfile.NamedTemporaryFile(  # noqa: SIM115 - lives for the process
        mode="w", suffix=".pem", prefix="robovast-registry-ca-", delete=False)
    fd.write(pem)
    fd.close()
    return fd.name


def _planned_images(runner) -> dict:
    """``{role or container name: image ref}`` from the runner's PLAN.

    The plan is where a pinned ref lives: ``_pin_image_refs`` rewrites every container's image
    to the digest it names before a single pod is written, so this is the earliest moment the
    bytes a campaign will run are known -- and, on a batch that has not finished, the only one.

    Keyed by container name **and** by every role it backs, roles first so a name always wins:
    a role is how a reader asks ("which simulator ran?") while the name is what the pod calls
    it, and a stepped simulator makes one container answer to both.
    """
    plan = getattr(runner, "plan", None)
    containers = tuple(getattr(plan, "containers", ()) or ())
    images = {}
    for container in containers:
        for role in getattr(container, "roles", ()) or ():
            if getattr(container, "image", None):
                images[role] = container.image
    for container in containers:
        if getattr(container, "image", None):
            images[container.name] = container.image
    return images


class KubernetesBackend(ExecutionBackend):
    """Run batches as Kubernetes Jobs from inside the service.

    Args:
        cluster_config: Reconstructed cluster config (scheduling, host aliases).
        namespace: Kubernetes namespace for the jobs.
        data_token: The campaign's scoped data-plane token, which its pods carry.
        kube_context: Host context name, used only to resolve per-cluster resource
            lists; the API client itself uses in-cluster config.
        log_tree: Forward ``-t`` (live scenario tree) to the jobs.
    """

    def __init__(self, *, cluster_config, namespace="default", kube_context=None,
                 log_tree=False, state=None, admission=None, data_token=""):
        # Owned by the service, not built here: one queue serves every campaign in the
        # process, and a backend built per campaign would give each its own -- which is
        # exactly the per-caller arbitration the queue exists to replace.
        self._admission = admission
        #: The campaign's scoped data-plane token, which every pod of this campaign carries.
        self.data_token = data_token
        self.cluster_config = cluster_config
        self.namespace = namespace
        self.kube_context = kube_context
        self.log_tree = log_tree
        # Cooperative-stop signal (Ctrl+C / Stop): lets the batch wait loop abort
        # cleanly instead of pressing on into a doomed result download.
        self._state = state
        # image ref -> the digest ref it resolved to, for this backend's lifetime. On the
        # backend rather than the runner because a search builds a fresh runner per batch,
        # and re-asking the registry fifty times answers a question that must not change
        # between batches anyway (see BatchJobRunner._pin_image_refs).
        self._image_digest_cache: dict = {}
        self._image_label_cache: dict = {}
        # image ref -> its build lock, filled by the runners and read by the controller after
        # the batch. See read_build_lock for why the backend cannot fill it itself.
        self._build_lock_cache: dict = {}
        # node label -> that machine's facts, built once and reused. A campaign's runs
        # land on the same handful of machines thousands of times, and what a machine IS
        # cannot change between two runs of one campaign, so this is asked once per
        # campaign rather than once per job -- the same reasoning _discover_gpu_support
        # states for the GPU probe.
        self._node_facts_cache: dict | None = None
        # None until asked, then the path or "" -- one file per backend, not one per image.
        self._registry_ca_file: str | None = None

    def node_facts(self, label: str) -> dict | None:
        """The machine behind *label*, from this cluster's own nodes. See the base.

        Reads every node once, hashes each name the way the pod did, and answers from
        that map. Hashing our own view is what makes the lookup possible at all -- the
        label reaching us cannot be reversed -- and it means a label we do not recognise
        yields ``None`` rather than a guess.
        """
        if self._node_facts_cache is None:
            self._node_facts_cache = self._read_node_facts()
        facts = self._node_facts_cache.get(label)
        # The campaign's calibration of the machine, read now rather than cached: a node is
        # calibrated after this map was first built, and its record is written as its first
        # run is -- by then its figures are frozen.
        campaign_id = getattr(self, "_campaign_id", None)
        calibration = (self._admission.calibration(campaign_id)
                       if self._admission is not None and campaign_id else None)
        provenance = calibration.provenance(label) if calibration is not None else None
        if provenance is None:
            return facts
        return {**(facts or {}), "calibration": provenance}

    def _read_node_facts(self) -> dict:
        """``{node label: facts}`` for every node this cluster has, or ``{}``.

        Never raises: provenance is worth having and not worth failing a campaign for, so
        an unreachable API or a missing permission records the machines with no facts
        rather than ending the run.
        """
        from . import kube_client  # pylint: disable=import-outside-toplevel
        try:
            nodes = (kube_client.core_v1_client(context=self.kube_context).list_node().items
                     or [])
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Could not read the cluster's nodes, so this campaign's runs are "
                           "recorded without their machines' facts: %s", exc)
            return {}
        facts = {}
        for node in nodes:
            name = getattr(getattr(node, "metadata", None), "name", None)
            label = node_label(name)
            if not label:
                continue
            status = getattr(node, "status", None)
            info = getattr(status, "node_info", None)
            facts[label] = {
                "capacity": dict(getattr(status, "capacity", None) or {}),
                "allocatable": dict(getattr(status, "allocatable", None) or {}),
                # machineID and systemUUID are deliberately absent: they identify the
                # hardware, and shipping them beside a label whose whole purpose is that
                # it does not would hand back what hashing the name took away.
                "node_info": {k: v for k, v in vars(info).items()
                              if v is not None and not k.startswith("_")
                              and k not in ("machine_id", "system_uuid", "boot_id")}
                             if info is not None else {},
                # kubernetes.io/hostname restates the node's name, so it would put the
                # hostname back into the record by value.
                "labels": {k: v for k, v in
                           (getattr(getattr(node, "metadata", None), "labels", None)
                            or {}).items() if k != "kubernetes.io/hostname"},
            }
        return facts

    @staticmethod
    def _record_launch_images(campaign_root: str, runner) -> None:
        """Record every planned container's digest, and the sidecar's, in ``launch.yaml``.

        Keyed by container name **and** by every role it backs, roles first so a name always
        wins: a role is how a reader asks ("which simulator ran?") while the name is what the
        pod calls it, and a stepped simulator makes one container answer to both.

        Before any of the batch's pods exists, and not best-effort: the launch record is what
        every replay of the campaign runs from, and a campaign whose record could not take its
        digests would run bytes no replay can name. :meth:`BatchJobRunner._pin_image_refs`
        has already made every ref a digest, so nothing here can be a tag. ``execution.yaml``'s
        ``image_revisions`` is written from the same :func:`_planned_images`, so the two
        records cannot name different bytes.
        """
        from robovast.common.campaign_data import update_launch_images  # noqa: PLC0415
        update_launch_images(Path(campaign_root), containers=_planned_images(runner),
                             sidecar=runner._sidecar_image)  # noqa: SLF001 - same module

    def read_build_lock(self, image: str) -> dict:
        """The build lock inside *image*, from what this campaign's runners read. See the base.

        A lookup, not a read. The lock has to come from the registry, because the
        service has no container runtime to inspect a local image with -- and this class
        holds no Kubernetes client, so it cannot resolve the pull Secret the registry read
        needs. A runner can, and does, into the cache this consults.

        A direct read here would fail on every call for want of that client, and a failure
        swallowed into "this image carries no lock" is indistinguishable from the absence it
        is meant to report.
        """
        return dict(self._build_lock_cache.get(image) or {})

    def run_batch(self, campaign_data: dict, *, campaign_root: str, batch_tag: str,
                  runs: int, options: RunOptions) -> None:
        campaign_id = os.path.basename(os.path.normpath(campaign_root))
        # The campaign this backend runs, for what it answers about it later (node_facts).
        self._campaign_id = campaign_id
        execution_params = campaign_data.get("execution", {}) or {}
        from robovast.execution.backends import _scenario_image
        image = _scenario_image(execution_params, options)
        # The campaign's own sidecar: fixed to a digest by the service before its first pod,
        # or on a replay taken from the launch record. From the campaign's project otherwise,
        # which is what a backend driven without the service is given.
        sidecar = options.sidecar_image or resolve_sidecar_image(
            project=options.image_project, tag=options.image_project_tag)
        runner = BatchJobRunner.for_batch(
            campaign_data=campaign_data,
            campaign_id=campaign_id,
            batch_tag=batch_tag,
            runs=runs,
            cluster_config=self.cluster_config,
            namespace=self.namespace,
            image=image,
            kube_context=self.kube_context,
            log_tree=self.log_tree or options.log_tree,
            state=self._state,
            built_images=options.images,
            image_digest_cache=self._image_digest_cache,
            image_label_cache=self._image_label_cache,
            build_lock_cache=self._build_lock_cache,
            admission=self._admission,
            on_configs_staged=options.on_configs_staged,
            sidecar_image=sidecar,
            images_fixed=options.images_fixed,
        )
        # Every later batch of the campaign runs the sidecar this one fixed.
        options.sidecar_image = runner._sidecar_image  # noqa: SLF001 - same module
        # The sidecar a table-building part stages with: the one the campaign ran with.
        self._sidecar_image = runner._sidecar_image  # noqa: SLF001 - same module
        # Now, and not after the batch: the runner's plan carries the digest every pod will
        # run (``_pin_image_refs``), and this is the earliest moment it is known. A campaign
        # that dies in its first batch still leaves a record naming the exact bytes it was
        # launched against, which is what makes it re-runnable as the same experiment.
        self._record_launch_images(campaign_root, runner)
        self._record_execution_yaml(runner, campaign_root, execution_params, runs,
                                    with_locks=False)
        if not self.data_token:
            raise CampaignConfigError(
                "this backend was built without the campaign's data-plane token, so no "
                "pod of it could fetch its inputs or deliver its outputs")
        batch_error = None
        try:
            runner.run_batch_in_pod(campaign_root, self.data_token)
        except BaseException as exc:  # noqa: BLE001 - recorded, never swallowed
            # Remembered only so the cleanup below can tell a batch that ended from one that
            # is unwinding. Re-raised untouched at the end of the `finally`.
            batch_error = exc
            raise
        finally:
            # Every exit, not just the happy one. A batch that raises on its way out --
            # stopped, a config error, anything unexpected -- would otherwise leave its
            # reservations held for the life of the process, shrinking every other campaign's
            # usable capacity invisibly and cumulatively. Here rather than inside the runner
            # because the backend owns the queue, and a search builds a fresh runner per batch.
            if self._admission is not None:
                dropped = self._admission.cancel(campaign_id)
                # **The probes are a second owner and were cancelled by nothing.** They queue
                # under `<campaign>#probes` so they stay out of the campaign's own progress
                # counts, and `cancel` matches an owner exactly -- so a probe still PLANNED
                # when this batch ended stayed in the GLOBAL queue for the life of the
                # process, at priority 1, to be created later by some other campaign's drain
                # through a partial bound to this dead runner. One that had reached CREATED
                # held its node's capacity just as permanently. And because the runner's
                # calibration still listed it as outstanding, `accepts_work` answered False
                # for that node for every later batch of this campaign -- so the node was
                # excluded from the campaign entirely, which is the opposite of what
                # measuring it was for.
                #
                # The batch loop can reach here with a probe outstanding without anything
                # going wrong: the loop exits on the CAMPAIGN's jobs being done, and a probe
                # pinned to a node another campaign has filled may never have been created at
                # all. A created probe at least dies on its activeDeadlineSeconds; one that
                # was never created has no timer of any kind.
                dropped += self._admission.cancel(
                    f"{campaign_id}{BatchJobRunner._PROBE_OWNER_SUFFIX}")
                # Asked BEFORE abandoning, which is what clears the record of who was still
                # being measured. Only when the batch is ending normally: during a stop or a
                # failure an outstanding probe is expected, and raising here would replace
                # the reason the campaign is unwinding with a consequence of it.
                from .node_calibration import UNMEASURED_BATCH_LIMIT  # noqa: PLC0415

                unmeasured = {} if batch_error else runner.weigh_unmeasured_nodes()
                cancelled = [] if batch_error else runner.cancelled_probe_nodes()
                runner.abandon_outstanding_probes()
                # **Only once it has happened twice running.** A probe that could never be
                # placed on any node is already refused before a single job exists, by the
                # preflight in `_start_probes`; what reaches the end of a batch unmeasured is
                # therefore the other case, a pinned probe that lost a race for FREE
                # capacity, and that drains. Failing on first sight made a busy minute at
                # campaign start terminal -- and because the batch's own runs had finished by
                # then, it discarded work that was complete and correct. See
                # UNMEASURED_BATCH_LIMIT for why two batches is the line.
                persistent = sorted(node_id for node_id, batches in unmeasured.items()
                                    if batches >= UNMEASURED_BATCH_LIMIT)
                if persistent:
                    runner.skip_unmeasured_nodes(
                        persistent,
                        f"its probe did not run in {UNMEASURED_BATCH_LIMIT} consecutive "
                        f"batches")
                    # **A smaller campaign, not a failed one.** Every run still uses its own
                    # node's measurement, so nothing here is sized two ways -- the campaign
                    # loses the machine's capacity and keeps its comparability. What it must
                    # not do is lose the machine SILENTLY, which is why this is said once per
                    # node, on a `robovast.*` logger, and recorded in the calibration outcome.
                    logger.info(
                        "Batch %s: %s left out of this campaign -- held for measuring and "
                        "never measured in %d consecutive batches. The probe is the largest "
                        "pod the campaign asks for and is pinned, so it cannot spread; N "
                        "calibrated campaigns starting together need one per node EACH at "
                        "once, and on unlike machines the smallest node is where that fails. "
                        "Those machines now take no work, so every run is still sized from "
                        "its own node. To use them: stagger the campaigns, or lower the "
                        "declared sizing so a probe fits alongside a neighbour.",
                        batch_tag, ", ".join(persistent), UNMEASURED_BATCH_LIMIT)
                    # Onto the status too, for whoever is watching the campaign RIGHT NOW: the
                    # record in execution.yaml answers the same question after it ends, and a
                    # campaign that quietly shrinks mid-flight is the case that started this.
                    if self._state is not None:
                        self._state.update(nodes_skipped=runner.skipped_nodes())
                    if not runner.has_usable_node():
                        raise CampaignConfigError(
                            f"Every node is now out of this campaign: "
                            f"{', '.join(persistent)} could not be measured in "
                            f"{UNMEASURED_BATCH_LIMIT} consecutive batches, and no node is "
                            f"calibrated, so there is nowhere left to place a run. The probe "
                            f"is the DECLARED sizing summed over the containers (or the "
                            f"bootstrap, ROBOVAST_BOOTSTRAP_CPU / _MEMORY, where nothing is "
                            f"declared) and is pinned, so it cannot spread. The 'calibration "
                            f"probes' line in this log has the queue's own reason. Stagger "
                            f"the campaigns, lower the declared sizing, or set "
                            f"execution.sizing: fixed.")
                if unmeasured:
                    # Loud, and on a `robovast.*` logger so it reaches the CAMPAIGN log: a
                    # machine sitting out a batch is part of what the campaign did, and the
                    # complaint that started all this was that nothing in the results said so.
                    logger.warning(
                        "Batch %s: %s took no work -- held for measuring and never measured. "
                        "Re-probed on the next batch; a node unmeasured in %d batches is left "
                        "out of the campaign.", batch_tag,
                        ", ".join(f"{node_id} ({batches} batch(es) now)"
                                  for node_id, batches in sorted(unmeasured.items())),
                        UNMEASURED_BATCH_LIMIT)
                if cancelled:
                    logger.warning(
                        "Batch %s: %s took no work -- every job of the batch was placed "
                        "before its probe could start, so the probe was cancelled. Not "
                        "counted toward leaving the node out; re-probed on the next batch.",
                        batch_tag, ", ".join(cancelled))
                if dropped:
                    logger.info("Batch %s: released %d job(s) that were never created",
                                batch_tag, dropped)
            if self._state is not None and self._state.stop_requested:
                # The second and final sweep. The service's own teardown ran when the stop
                # landed, but a batch can create Jobs after it -- a drain between that
                # teardown and this loop's next read of the flag -- and those are Jobs
                # nothing is waiting on and nothing else will delete. Label-scoped to this
                # campaign's scenario runs like every other teardown, so a shared image
                # build and another campaign's work are untouched. After the queue is
                # cancelled above, so nothing can be created behind it.
                runner.cleanup_jobs(campaign=campaign_id)
                runner.cleanup_pods(campaign=campaign_id)

        self._record_execution_yaml(runner, campaign_root, execution_params, runs,
                                    with_locks=True)

    def _record_execution_yaml(self, runner, campaign_root: str, execution_params: dict,
                               runs: int, *, with_locks: bool) -> None:
        """Write ``_execution/execution.yaml`` from what the runner has resolved.

        Not at finalize, so the campaign root is complete before the controller chains
        analysis postprocessing -- which reads it. This mirrors the
        local backend, whose run.sh writes execution.yaml during the run. Best-effort cluster
        info; degrades in-pod. Idempotent across a search's repeated batches, which is also
        what lets it be written twice per batch.

        Called **before** the jobs as well as after, because the digests are known as soon as
        the plan is pinned and this file is the only place they are recorded. Written only at
        the end, a campaign that died during its first batch named none of the images it ran
        -- and dying in the first batch is the ordinary shape of a failure here.

        *with_locks* is off for the early write: a lock read fetches a layer, and delaying
        every campaign's start to record something the end of the batch will record anyway
        buys nothing.
        """
        from robovast.common.execution import \
            create_execution_yaml  # pylint: disable=import-outside-toplevel
        # The labels this campaign's images carry, read from the registry when the protocol
        # check asked -- so recording what each image was built from costs nothing more here,
        # and works in a pod that has no docker to inspect them with.
        image_labels = {}
        plan = getattr(runner, "plan", None)
        for container in getattr(plan, "containers", ()) or ():
            if not container.image:
                continue
            found = runner._image_labels(container.image)   # noqa: SLF001 - same package
            if found:
                image_labels[container.name] = found
            if with_locks:
                # Into the cache the controller reads after the batch, when no runner is
                # alive to ask. Only a runner holds the registry credentials for it.
                runner.build_lock(container.image)
        # The digests, from the plan first and from the pods second. `_resolved_image_digests` is
        # read back off a pod, so before the batch it is empty -- and this method now runs before
        # the batch, where the plan is the only source there is. Reading only the pods left the
        # early record naming its images by TAG, with no `image_revisions` at all: enough to say
        # what was asked for and not enough to attribute an artifact to the bytes that produced
        # it, which is refused rather than guessed at. The plan already carries those bytes
        # (`_pin_image_refs`), and the launch record beside this one was already writing them.
        #
        # Every planned ref is a digest by now: `_pin_image_refs` refuses a campaign with one
        # it could not fix, so these are the same digests the launch record holds.
        digests = dict(_planned_images(runner))
        digests.update(getattr(runner, "_resolved_image_digests", None) or {})
        # The scenario container's the same way: the pinned ref before the batch has a pod to
        # read it back from, so `image_revision` names the digest the launch record does
        # rather than "unknown".
        scenario = getattr(runner, "image", None) or ""
        create_execution_yaml(runs, campaign_root,
                              execution_params=execution_params,
                              context=self.kube_context,
                              image_digest=(getattr(runner, "_resolved_image_digest", None)
                                            or (scenario if image_is_pullable(scenario)
                                                else None)),
                              image_digests=digests or None,
                              image_labels=image_labels or None,
                              nodes_skipped=runner.skipped_nodes() or None)

    def table_builder(self, campaign_root: str, should_stop=None):
        """Build the campaign's tables in parts, one Job each (``table_jobs``), with the
        sidecar the campaign ran with: a search's batch's runs, the runs a campaign's end
        still lacks, or every run.

        A part is sized from the campaign's own record of what its system under test was
        given on each node (:func:`~.table_jobs.recorded_sizing`), the record a
        postprocessing started later reads too. ``None`` when that record says nothing about
        the size: a batch's tables are then built by the controller's worker processes, and a
        campaign's end builds them where the campaign is postprocessed.
        """
        from .table_jobs import cluster_pod_builder  # noqa: PLC0415
        return cluster_pod_builder(
            campaign_root, namespace=self.namespace, kube_context=self.kube_context,
            cluster_config=lambda: self.cluster_config, admission=lambda: self._admission,
            sidecar_image=getattr(self, "_sidecar_image", None), should_stop=should_stop)

    def finalize_campaign(self, campaign_root: str) -> None:
        """Release what the cluster held for this campaign: its calibration and its rank.

        The campaign's results need nothing here -- they are on the results volume, which
        is their home.
        """
        campaign_id = os.path.basename(os.path.normpath(campaign_root))
        # The campaign is over, so its per-node figures are too. Deliberately not reused by
        # the next campaign -- they were measured under this one's contention, for this one's
        # containers -- and this is the only campaign-level hook the backend has; the batch's
        # `finally` releases reservations but must NOT touch calibration, or a search re-probes
        # every node every batch.
        if self._admission is not None:
            self._admission.forget_calibration(campaign_id)
            # Its standing with the queue ends with it too, and for a plainer reason: ids carry
            # a timestamp, so nothing would ever ask about this one again -- the entry would
            # simply accumulate for the life of the process.
            self._admission.forget_scheduling(campaign_id)

    def preflight_upload_to_share(self) -> None:
        """Fail fast when ``--upload-to-share`` is set but no share is configured.

        The upload runs in-driver (this same process/env), so the env checked here is
        exactly the one :meth:`share_campaign` would read at the finish tail. Raising
        now — before the campaign runs — turns a silent, end-of-run skip into an
        up-front, actionable error.
        """
        from . import in_pod_upload  # pylint: disable=import-outside-toplevel

        if not in_pod_upload.share_type_configured():
            raise CampaignConfigError(
                "--upload-to-share was requested, but no share provider is configured: "
                "ROBOVAST_SHARE_TYPE is unset in the campaign environment.\n"
                "Set it (and its provider credentials) in the environment / .env that "
                "'vast serve' runs with — e.g.\n"
                "  ROBOVAST_SHARE_TYPE=gcs\n"
                "  ROBOVAST_GCS_BUCKET=my-robovast-results\n"
                "— or drop --upload-to-share.")

    def share_campaign(self, campaign_root: str, options,
                       progress_callback=None) -> None:
        """Stream the campaign straight to the configured share provider.

        The campaign is already on the
        driver's scratch (the batch runner downloaded it back for scoring), so it is
        tarred + gzipped **on the fly** into the provider's request body — no
        compressed copy ever lands on disk, which matters for ~1TB campaigns. At
        campaign end this runs before analysis postprocessing, so what goes up is the
        minimal raw snapshot; the name says which it is either way. A share failure is
        surfaced but never loses the campaign (the controller wraps this call).
        """
        from robovast.execution import campaign_archive  # pylint: disable=import-outside-toplevel
        from robovast.execution.share_providers.naming import (  # pylint: disable=import-outside-toplevel
            archive_name, campaign_variant)

        from . import in_pod_upload  # pylint: disable=import-outside-toplevel


        campaign_id = os.path.basename(os.path.normpath(campaign_root))
        provider = in_pod_upload.load_provider_from_env()
        if provider is None:
            # Unreachable in normal flow: preflight_upload_to_share() already rejected
            # this at campaign start. Kept as a loud backstop rather than a silent skip
            # so a share going unconfigured can never pass unnoticed again.
            raise CampaignConfigError(
                "upload-to-share enabled but no share provider is configured "
                "(ROBOVAST_SHARE_TYPE unset) for %s." % campaign_id)
        in_pod_upload.verify_share_access(provider)
        # Before a byte is read: an archive no deployment could import is refused here,
        # where the source can still be repaired, rather than at the far end.
        refuse_unimportable(campaign_root)
        variant = campaign_variant(campaign_root)
        object_name = archive_name(campaign_id, variant)
        logger.info("Streaming %s campaign %s to %s share as %s...",
                    variant, campaign_id, provider.SHARE_TYPE, object_name)
        # The denominator for the progress bar. Compression means the request body's
        # length stays unknown to the last byte, so what is counted is the payload going
        # *in*; a metadata walk is cheap next to the upload that reads all of it anyway.
        on_member = getattr(progress_callback, "on_member", None)
        if on_member is not None:
            # Before the metadata walk, let alone the transfer: a share already cancelled
            # must not start reading a campaign that can be a terabyte.
            progress_callback.raise_if_stopped()
            progress_callback.set_source_total(
                campaign_archive.campaign_source_bytes(campaign_root))
        try:
            with campaign_archive.campaign_tar_stream(campaign_root,
                                                      on_member=on_member) as stream:
                provider.upload_archive_stream(stream, object_name,
                                               progress_callback=progress_callback)
        except ShareStopped as stopped:
            # Name the object on the way out. This path is chunked with no resume, so what
            # is on the share now is a truncated archive under the real name, and only the
            # caller that catches this can decide to discard it -- but only this scope
            # knows what it was called.
            stopped.object_name = object_name
            raise
        if on_member is not None:
            progress_callback.finish()
        logger.info("Uploaded %s to the %s share.", object_name, provider.SHARE_TYPE)

    def discard_partial_share(self, object_name: str) -> str:
        """Delete the truncated archive a cancelled upload left on the share.

        The streamed path is chunked and cannot resume, so an interrupted upload leaves a
        partial object under the archive's real name -- and that object lists and downloads
        exactly like a complete one, failing only at the far end, on somebody else's
        service, after a full transfer. That is the shape ``share_campaign`` refuses to
        put on a share, and a cancellation must not manufacture it.

        Raises if the delete did not happen, and does **not** soften that into a note: it
        cannot tell a provider that will not delete from an object that was never created
        (``remove_archive`` raises for both), and guessing between them is what would make
        the report wrong. ``controller.share_cancelled_detail`` is the one caller that
        must not raise over a cancellation, and it words the uncertainty there.
        """
        from . import in_pod_upload  # pylint: disable=import-outside-toplevel
        provider = in_pod_upload.load_provider_from_env()
        if provider is None:
            raise CampaignConfigError(
                f"cannot remove the partial '{object_name}': no share is configured "
                "(ROBOVAST_SHARE_TYPE unset).")
        provider.remove_archive(object_name)
        return f"the partial '{object_name}' was removed from the share."
