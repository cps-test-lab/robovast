# Copyright (C) 2025 Frederik Pasch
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

import contextvars
import copy
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import ssl
import subprocess  # nosec B404 - spawns the trusted robovast compose worker
import sys
import tarfile
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from importlib.metadata import entry_points
from pprint import pformat

from robovast.client.status import failure_detail

from .common import convert_dataclasses_to_dict, get_scenario_parameters, load_config
from .config_channels import SCENARIO, SIM, SUT, channel
from .config_identifier import collect_paths_from_config, hash_variation_entrypoints
from .config_location import variation_line
from .config_plugins import ensure_workspace_plugins
from .errors import (ActionableError, AuxContainerUnavailable, CampaignStopped,
                     ExecPathUnavailable, missing_input_error)
from .file_cache2 import CacheKey, FileCache2
from .stop import run_watching_stop
from .input_generation import (collect_output_files, parse_generate_entry, resolve_out_dir,
                               run_input_generators)
from .plugin_ref import file_ref_path, is_file_ref, iter_file_refs, load_ref
from .variation.base_variation import (VariationConfigError, VariationFailed,
                                       VariationInfeasibleError)
from .variation.loader import _validate_variation_class

logger = logging.getLogger(__name__)

_ssl_state = {"configured": False}


def _maybe_disable_ssl_verification():
    """Optionally skip TLS certificate verification for remote fetches.

    Some variations (e.g. ``SemanticGeneration``) parse JSON-LD whose
    ``@context`` URLs are dereferenced over HTTPS. When such a host serves a
    certificate that does not match its hostname, the fetch fails with
    ``CERTIFICATE_VERIFY_FAILED``. Setting ``ROBOVAST_INSECURE_SSL=1`` installs
    an HTTPS opener that skips certificate verification so generation can
    continue despite a broken certificate on the (trusted) data host.
    """
    if _ssl_state["configured"]:
        return
    if os.environ.get("ROBOVAST_INSECURE_SSL", "").strip().lower() not in (
        "1", "true", "yes", "on",
    ):
        return

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    # ``urllib.request.urlopen`` caches a module-global opener on its first
    # no-context call, so a verifying request that already ran cannot be
    # overridden by patching the default context factory. Installing an opener
    # forces the unverified context for all subsequent fetches (rdflib's
    # JSON-LD loader goes through this same ``urlopen``).
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context)
    )
    urllib.request.install_opener(opener)
    _ssl_state["configured"] = True
    logger.warning(
        "ROBOVAST_INSECURE_SSL is set: TLS certificate verification is "
        "DISABLED for remote fetches. Use only with trusted hosts."
    )


def progress_update(msg):
    logger.info(msg)


# Factory that turns a variation's ContainerSpec into a concrete ContainerRunner
# for the active execution backend. The service's per-campaign worker registers a
# cluster (aux-pod + pods/exec) factory via set_container_runner_factory(); when
# unset we fall back to the local (ephemeral ``docker run``) runner. See
# variation/container_runner.py.
#
# It is a **ContextVar, not a module global**, because the service drives many
# campaigns concurrently as threads in one process rather than as an isolated
# per-campaign pod each. A new thread starts with a fresh context, so each
# worker's set() is scoped to that worker's composition — concurrent campaigns
# never clobber each other's aux-pod target. Composition is synchronous within the
# worker thread (no thread pool), so the value is visible where it's read.
_container_runner_factory: "contextvars.ContextVar" = contextvars.ContextVar(
    "robovast_container_runner_factory", default=None)


def set_container_runner_factory(factory):
    """Register the backend's ContainerRunner factory for the current context.

    Scoped to the calling thread/context (see the ContextVar note above); pass
    ``None`` to reset. Returns the ``Token`` so a caller may restore the prior
    value in a ``finally`` if it wants to.
    """
    return _container_runner_factory.set(factory)


# Whether the composition this context is doing is still wanted, for the auxiliary
# containers it runs. A ContextVar beside the factory above and for the same reason: the
# service composes several campaigns as threads in one process, and each one's stop flag
# must reach its own containers and no other's.
#
# Beside the factory rather than inside it because the LOCAL runner is built by the
# fallback below, which is also what resolves a ``family:`` ref and what refuses when
# there is no docker -- a factory installed to carry the flag would have to repeat both.
_aux_stop_predicate: "contextvars.ContextVar" = contextvars.ContextVar(
    "robovast_aux_stop_predicate", default=None)


def set_aux_stop_predicate(should_stop):
    """Register ``should_stop`` for the auxiliary containers of this context.

    Scoped like :func:`set_container_runner_factory`, and returns its ``Token`` the same
    way. A caller with nothing to stop -- a CLI run, a preview -- registers nothing, and
    its containers run to their own end.
    """
    return _aux_stop_predicate.set(should_stop)


# What fixes the image of an auxiliary container a campaign's composition needs, when no
# container is started for it. Scoped like the factory above, and set only for a campaign's
# span (``ClusterService._aux_runner_context``). A step served from a cache -- a composition,
# an up-to-date input generator -- starts no helper, yet its key needs the helper's digest
# and a replay of the campaign recomposes and runs one, so the image is fixed and recorded
# here, exactly as a started one is (:func:`aux_image_digest`).
_aux_image_fixer: "contextvars.ContextVar" = contextvars.ContextVar(
    "robovast_aux_image_fixer", default=None)


def set_aux_image_fixer(fixer):
    """Register ``fixer(spec) -> digest`` for the auxiliary containers of this context.

    Called with a :class:`~.variation.container_runner.ContainerSpec` for every auxiliary
    container a cache needs the digest of (:func:`aux_image_digest`); returns the ``Token`` like
    :func:`set_container_runner_factory`. A caller that does not record images registers
    none.
    """
    return _aux_image_fixer.set(fixer)


def aux_images_fixed() -> bool:
    """Whether :func:`aux_image_digest` answers here without a runner."""
    return _aux_image_fixer.get() is not None


# Which image each container a campaign builds runs here. A simulator query names a container
# that adds packages as a symbolic ``build:<container>`` ref (:func:`~robovast.common.simulators.
# simulator_image`), because a world shipped by the campaign's own package exists in that image
# and nowhere else; the service that composes knows the concrete image and sets it here, scoped
# like the factory above. ``None`` -- nothing registered -- is a composition no service arranged,
# which has no built image to ask.
_built_images: "contextvars.ContextVar" = contextvars.ContextVar(
    "robovast_built_images", default=None)

#: A registered entry saying the simulator is asked in the image the replayed campaign's source
#: asked it in, the base its build starts from, rather than in the built one
#: (:func:`replays_base_image`).
REPLAYED_BASE = {"replayed_base": True}


def set_built_images(images):
    """Register ``{container name: {"ref", "identity"} or None}`` for this context.

    ``ref`` is the concrete image a container is started from; ``identity`` the name a message
    carries: the store's registry-free identity outside a campaign, and in a campaign the ref
    it pinned, which its records already name. ``None`` for a container means
    its image is not built, ``{"building": build_id}`` that it is being built, and
    ``{"unresolved": reason}`` that a campaign's record does not resolve it, and
    ``{"refused": reason, "next_step": step}`` that it cannot be looked up or built here.
    :data:`REPLAYED_BASE` is a replay whose source asked the simulator
    in the base image. Returns the ``Token`` like :func:`set_container_runner_factory`.
    """
    return _built_images.set(None if images is None else dict(images))


def built_images():
    """The mapping :func:`set_built_images` registered here, or ``None``."""
    return _built_images.get()


def replays_base_image(container: str) -> bool:
    """Whether this context replays a campaign whose source asked *container*'s simulator in
    the base image its build starts from, rather than in the built image.

    A replay runs the images its source recorded, and a source composed before the simulator was
    asked in the built image recorded the base image for its queries.
    """
    return (_built_images.get() or {}).get(container) == REPLAYED_BASE


def _resolve_built_spec(spec):
    """``(spec to run, image to name)``: a ``build:<container>`` image swapped for the built one.

    Any other image is returned as it is. A ``build:`` ref with no built image registered here
    raises :class:`~robovast.common.errors.ImageNotBuilt` rather than running the question in
    some other image: the base image has neither the campaign's packages nor its worlds, so its
    answer would be about a different campaign.
    """
    from dataclasses import replace  # pylint: disable=import-outside-toplevel

    from robovast.common.errors import ImageNotBuilt  # pylint: disable=import-outside-toplevel
    from robovast.common.execution import (  # pylint: disable=import-outside-toplevel
        build_image_tag, is_build_image_ref)
    image = getattr(spec, "image", "") or ""
    if not is_build_image_ref(image):
        return spec, image
    name = build_image_tag(image)
    registered = _built_images.get()
    if registered is None:
        raise ImageNotBuilt(
            f"this campaign's simulator checks run in the image it builds for container "
            f"{name!r}, and only a RoboVAST service builds it; composing here has no such "
            "image to ask",
            next_step="preview the campaign through a service -- `vast workspace preview "
                      "<workspace>`, or the MCP tool preview_configurations -- which builds "
                      "the image and asks the simulator in it")
    found = registered.get(name)
    if found and found.get("building"):
        build_id = found["building"]
        raise ImageNotBuilt(
            f"the campaign's image for container {name!r} is being built (build {build_id}), "
            "and the simulator is asked in the image the campaign runs",
            next_step=f"follow it with get_image_build_log(build_id={build_id!r}) or `vast "
                      f"image log {build_id}`, and validate again once it is built")
    if found and found.get("refused"):
        raise ImageNotBuilt(
            f"the campaign's image for container {name!r}, which the simulator is asked in, "
            f"cannot be looked up or built here: {found['refused']}",
            next_step=found.get("next_step") or "")
    if found and found.get("unresolved"):
        raise ValueError(
            f"the image this campaign ran container {name!r} in cannot be resolved from its "
            f"record, and the simulator is asked in that image: {found['unresolved']}")
    if not found or not found.get("ref"):
        raise ImageNotBuilt(
            f"the campaign's image for container {name!r} is not built, and the simulator "
            "is asked in the image the campaign runs",
            next_step="preview_configurations builds it and asks again; validate_project "
                      "starts the build")
    return replace(spec, image=found["ref"]), found["identity"]


def aux_image_digest(spec, runner=None, *, image_project=None, image_project_tag=None,
                     purpose="") -> str:
    """The ``sha256:…`` digest of the image *spec*'s container runs in here; raise if unreadable.

    What a cache of a helper's output is keyed on, since ``spec.image`` is a ref a push moves.
    In a campaign the fixer answers with the digest its pods are pinned to, and no container
    is started. Elsewhere *runner* reports it, or one is built for the purpose: on a
    development machine that is a ``docker image inspect``, pulling an absent image first; in
    a service's held span it is the held pod.
    """
    fixer = _aux_image_fixer.get()
    if fixer is not None:
        digest = fixer(spec)
    elif runner is not None:
        digest = runner.image_digest()
    else:
        runner = _make_container_runner(spec, image_project=image_project,
                                        image_project_tag=image_project_tag, purpose=purpose)
        try:
            digest = runner.image_digest()
        finally:
            runner.close()
    if not digest:
        raise RuntimeError(f"cannot read the digest of auxiliary image {spec.image}")
    # Only the digest: a local inspect, the kubelet and the registry name the repository
    # differently for the same bytes.
    return str(digest).rsplit("@", 1)[-1]


#: Set in the child environment of the isolated compose subprocess. Its presence
#: makes ``generate_scenario_variations`` run the composition in-process (no further
#: fork) — see ``_compose_isolated`` and the dispatch in that function.
_ISOLATED_ENV = "ROBOVAST_ISOLATED_COMPOSE"

#: Composition counts its steps -- one per variation of each configuration block -- on the
#: same progress line as everything else it narrates, because that line is the one channel
#: that also crosses the isolated worker's stdout. :func:`parse_composition_step` is its only
#: reader.
_STEP_LINE = "Composed variation {done} of {total}."
_STEP_RE = re.compile(r"^Composed variation (\d+) of (\d+)\.$")


def parse_composition_step(line):
    """``(done, total)`` when *line* is composition's step counter, else ``None``."""
    m = _STEP_RE.match(line.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None



def _make_container_runner(spec, *, image_project=None, image_project_tag=None, purpose=""):
    """Build a runner for *spec* using the active factory (local fallback).

    A ``family:`` ref is resolved for the LOCAL fallback only, because that is where the ref
    becomes an argument to ``docker run`` -- and ``docker`` cannot pull ``family:<member>``,
    which is a name only RoboVAST understands. It is deliberately not resolved for the
    factory: the cluster factory execs into a container of the campaign's aux Pod, named
    after the spec's image (``ContainerSpec.container_name``), and rewriting the image here
    would name a container that Pod does not have.

    *image_project* / *image_project_tag* are the campaign's, passed rather than read from
    the environment for the reason :func:`resolve_family_image` documents: composition runs
    in a worker thread, and in a subprocess of one, while a service composes campaigns for
    several projects at once. ``None`` means the process environment's, which is what a CLI
    run wants.

    *purpose* names whatever needs the container ("variation FloorplanGeneration"), used only
    in the refusal below -- the caller knows it and this function does not, and a refusal that
    cannot say what wanted the container leaves the reader to guess which of a sweep's
    variations it was.

    The local runner is given this context's stop predicate (:func:`set_aux_stop_predicate`),
    so a campaign stopped while a variation is running a helper image ends that container
    rather than waiting for it.
    """
    if spec is None:
        return None
    factory = _container_runner_factory.get()
    if factory is not None:
        return factory(spec)
    if shutil.which("docker") is None:
        # No backend runner and no local fallback. Refuse here, naming what wanted the
        # container: the alternative is `docker run` in a Popen that raises a bare
        # FileNotFoundError deep in the variation, which reads as a broken .vast. Conditional
        # on docker being genuinely absent, so a local host that has it is untouched.
        who = purpose or "a variation"
        raise AuxContainerUnavailable(
            f"{who} requires the auxiliary container '{spec.container_name()}' "
            f"(image {spec.image}) while it composes. Nothing here can provide one: no "
            "execution-backend container runner was installed for this composition, and "
            "there is no local 'docker' to fall back on. That is a property of where this "
            "ran, not of the .vast -- the same file composes wherever a runner is arranged, "
            "which a campaign, a preview and an exec of a configuration through the "
            "service all do.",
            next_step=("compose it where a runner exists: preview_configurations or "
                       "start_campaign against a service, rather than in a process that has "
                       "neither a backend nor docker. If this IS such a service, it reached "
                       "this point without arranging one -- a bug in the caller, not a defect "
                       "in the file."))
    from dataclasses import replace  # pylint: disable=import-outside-toplevel

    from robovast.common.execution import (  # pylint: disable=import-outside-toplevel
        is_family_image_ref, resolve_family_image)

    from .variation.container_runner import \
        LocalContainerRunner  # pylint: disable=import-outside-toplevel
    if is_family_image_ref(getattr(spec, "image", "")):
        spec = replace(spec, image=resolve_family_image(
            spec.image, project=image_project, tag=image_project_tag,
            role="image for an auxiliary container"))
    return LocalContainerRunner(spec, should_stop=_aux_stop_predicate.get())


def execute_variation(base_dir, configs, variation_class, parameters, progress_update_callback, scenario_file, output_dir=None, container_runner=None):
    logger.debug(f"Executing variation: {variation_class.__name__}")
    # Constructing a plugin validates its parameters, so a refusal happens HERE -- and
    # reported from outside this function it named neither the plugin nor the config block,
    # leaving "Config validation failed" as the whole of what a reader got for a value one
    # plugin among several would not take. Only that one class is intercepted: every other
    # way a construction can fail keeps the exception it already raises, including the ones
    # carrying their own next step.
    try:
        variation = variation_class(base_dir, parameters, progress_update_callback, scenario_file, output_dir, container_runner=container_runner)
    except VariationConfigError as e:
        msg = f"Variation failed. {variation_class.__name__}: {e}"
        logger.error(msg)
        progress_update_callback(msg)
        raise VariationConfigError(msg, config_name=e.config_name) from e

    # Collect input files for campaign self-containment
    input_files = variation.get_input_files()

    try:
        configs = variation.variation(copy.deepcopy(configs))
    except VariationInfeasibleError as e:
        msg = f"Variation failed. {variation_class.__name__}: {e}"
        logger.error(msg)
        progress_update_callback(msg)
        raise VariationInfeasibleError(msg, config_name=e.config_name) from e
    except CampaignStopped:
        # Not the variation's doing: the auxiliary container it was waiting on was removed
        # because the campaign was stopped, and the plugin saw its command die. Dressed as
        # a ``VariationFailed`` this would name the plugin as the cause of an operator's
        # own request -- and a search would read a generation as unscorable.
        raise
    except Exception as e:
        # A bug in the plugin. The progress line names it; the exception carries the frames,
        # rendered here, once: the surfaces it reaches print an exception's message and
        # nothing else, so the file and line it broke at are only ever seen if the message
        # holds them (see VariationFailed).
        msg = f"Variation failed. {variation_class.__name__}: {e}"
        logger.error(msg)
        progress_update_callback(msg)
        raise VariationFailed(
            f"Variation failed. {variation_class.__name__}: {failure_detail(e)}") from e

    # Check if configs is None and return empty list
    if configs is None:
        msg = f"Variation failed. {variation_class.__name__}: No configs returned"
        logger.warning(msg)
        progress_update_callback(msg)
        raise RuntimeError(msg)

    # Collect transient (intermediate) files after variation has run
    campaign_transient_files = variation.get_campaign_transient_files()
    config_transient_files = []

    logger.debug(f"Variation {variation_class.__name__} completed successfully")
    return (configs, input_files, campaign_transient_files, config_transient_files,
            variation.get_read_files())


#: Config sections whose local plugin sources a campaign cannot RUN without. A module named
#: here is loaded while the campaign composes -- by a variation, a search strategy, an
#: extractor, an input generator or the simulator backend -- so a campaign that does not carry
#: it cannot be re-run from its own archive.
RUN_REQUIRED_SECTIONS = ("configuration", "execution", "search")

#: Value positions that name a plugin. Mapping keys are read everywhere (that is where a
#: variation states its class); values only here, because `configuration[].parameters` is
#: arbitrary user data and a parameter that merely looks like a reference must not be archived
#: -- still less folded into the config identity.
REF_VALUE_KEYS = ("strategy", "plugin", "backend", "postprocessing", "generate")


def _config_plugin_refs(parameters, sections=RUN_REQUIRED_SECTIONS):
    """Every run-required local plugin reference a raw config names, in declaration order.

    Split out from :func:`_plugin_run_files` so that "which sections name run-required
    plugins" is stated once, as policy, rather than tangled with resolving the paths.
    """
    refs = []
    for section in sections:
        for ref in iter_file_refs(parameters.get(section), REF_VALUE_KEYS):
            if ref not in refs:
                refs.append(ref)
    return refs


def _plugin_run_files(vast_dir, parameters):
    """The local ``<path>.py`` sources this campaign's own plugin references name.

    Run files rather than input files, for the reason `_backend_run_files` gives below: the
    module has to be archived into ``<campaign>/_config/`` so a retrigger can reconstruct a
    runnable project, AND content-hashed into the config identity, because a variation's source
    decides which configurations exist -- an entry-point variation already hashes its whole
    package, and a file reference that hashed only its name string made an edited plugin
    indistinguishable from the original.

    Filtered to relative paths that exist. A name that resolves to an installed entry point is
    not a file; a reference whose file is absent is composition's failure to report, with the
    plugin resolver's own message naming the path it looked at, rather than this collector's to
    pre-empt with a worse one.
    """
    found = []
    for ref in _config_plugin_refs(parameters):
        rel = file_ref_path(ref)
        if not rel or os.path.isabs(rel) or os.path.normpath(rel).startswith(".."):
            continue
        if rel not in found and os.path.isfile(os.path.join(vast_dir, rel)):
            found.append(rel)
    return found


def _backend_run_files(vast_dir, parameters, *, container_queries: bool = True):
    """Files the simulator backend declares its simulator needs, relative to the ``.vast``.

    Empty when no backend is declared, when the backend declares nothing, or when it
    cannot be resolved -- composition must not fail here on a backend problem that
    validation reports properly elsewhere.

    *container_queries* is the opt-in :func:`~robovast.common.simulators.sim_input_files`
    already states the rule for: a caller that owns a runner answers the query, and one
    that does not asks nothing rather than reporting a partial list. False returns no run
    files for a world only the simulator's image can enumerate, so it is for composing a
    REPORT -- a count of configurations, which these files do not affect -- and never for
    composing a run, whose world would then travel without the parent it extends.
    """
    from robovast.common.simulators import (  # pylint: disable=import-outside-toplevel
        ContainerQuery, backend_name, resolve_backend)

    execution = parameters.get("execution", {}) or {}
    name = backend_name(execution)
    if not name:
        return []
    try:
        backend = resolve_backend(name, vast_dir)
        cfg = _backend_cfg(backend, execution, name)
        declared = backend.input_files(cfg, execution, vast_dir)
    except Exception as exc:  # noqa: BLE001 - reported by validation, not here
        logger.debug("simulator backend declared no input files: %s", exc)
        return []
    # Past here the backend has ANSWERED, and the swallow above no longer applies. What it
    # answered may be a question only the simulator's own image can settle, and every way
    # asking can fail -- nothing arranged a runner, the aux pod never came up, this cluster
    # cannot pull the image, the query printed no JSON -- propagates. Dropping an unanswered
    # question instead stages a world without the parent it extends, so the run pulls its
    # image, schedules its pod and dies on a file that never travelled: the failure the query
    # exists to prevent, and indistinguishable from a world that genuinely is one file.
    if isinstance(declared, ContainerQuery):
        return _run_input_files_query(declared, vast_dir) if container_queries else []
    return [str(p) for p in (declared or [])]


def _stage_query_documents(runner, query, expose):
    """Write the documents a :class:`ContainerQuery` declares, where its command names them.

    A query that needs a document -- an override tree, which argv cannot carry -- states the
    container path itself, so this writes the YAML into the runner's workspace and mounts it
    there. Nothing is inferred about which document goes where: the command and the mount read
    the same string off the query.
    """
    import yaml  # pylint: disable=import-outside-toplevel

    for container_path, document in (getattr(query, "documents", None) or {}).items():
        staged = os.path.join(runner.workspace, os.path.basename(container_path))
        with open(staged, "w", encoding="utf-8") as handle:
            yaml.safe_dump(document, handle, sort_keys=False)
        expose(staged, container_path)


def _run_json_query(query, vast_dir, *, what, image_project=None, image_project_tag=None,
                    digests=None) -> dict:
    """Run a :class:`~robovast.common.simulators.ContainerQuery` and return its JSON reply.

    The campaign's files are exposed at :data:`CONFIG_MOUNT`, where the backend's command names
    them -- the same mount a real run gives the simulator -- and the documents the query
    declares are staged where its command reads them. Every way the question can go unanswered
    raises, naming *what* was being asked: a caller holding no answer must not carry on as if
    it held an empty one.

    The command runs in the environment the simulator has in a run (:func:`_query_spec`). A
    command that fails and prints its report anyway is refused with the report's own
    ``problems`` (:func:`_report_problems`), so a world that does not load stops the caller
    with the reason it does not.

    *digests* collects ``{container name: digest}`` of the image that answered.

    A ``build:`` image runs in the campaign's built image (:func:`_resolve_built_spec`), and is
    named by its identity, never by the registry ref it is started from.
    """
    spec, image = _resolve_built_spec(query.spec)
    runner = _make_container_runner(_query_spec(spec), image_project=image_project,
                                    image_project_tag=image_project_tag,
                                    purpose=what)
    if runner is None:
        raise RuntimeError(f"{what}: no container runner is available here")
    lines = []
    try:
        expose = getattr(runner, "expose", None)
        if expose is not None:
            from robovast.common.simulators import \
                CONFIG_MOUNT  # pylint: disable=import-outside-toplevel
            expose(vast_dir, CONFIG_MOUNT)
            if getattr(query, "documents", None):
                _stage_query_documents(runner, query, expose)
        runner.run(query.command, lines.append)
        if digests is not None:
            digests[spec.container_name()] = aux_image_digest(spec, runner)
    except subprocess.CalledProcessError as exc:
        # The container's own words, not the runner's exit status. ``CalledProcessError``
        # renders as "returned non-zero exit status N" and nothing else, and the failure this
        # meets most -- an image with no simulator in it, so the exec never starts -- states
        # its reason ONLY on the exception, never through the line callback.
        output = lines or str(exc.output or "").splitlines()
        spoke = (_report_problems(_last_json_line(output) or _last_json_block(output))
                 or _command_failure(str(exc.output or "").splitlines())
                 or _command_failure(lines))
        raise RuntimeError(
            f"{what} failed in {image or 'its image'}: "
            f"{spoke or exc}") from exc
    finally:
        runner.close()

    payload = _last_json_line(lines)
    if payload is None:
        payload = _last_json_block(lines)
    if payload is None:
        raise RuntimeError(
            f"{what} printed no JSON; its output was: "
            + " | ".join(str(line) for line in lines[-3:]))
    return payload


def _record_aux_image(aux_images, query) -> None:
    """Record in *aux_images* the image *query*'s container runs, as the composition result
    carries it: the built image for a ``build:`` ref (:func:`_resolve_built_spec`), since that
    is the one a replay has to run again.
    """
    if aux_images is None or getattr(query, "spec", None) is None:
        return
    spec, _image = _resolve_built_spec(query.spec)
    aux_images[spec.container_name()] = spec.image


def _query_spec(spec):
    """*spec*, with its commands run in the environment a run's own processes have.

    A :class:`~robovast.common.simulators.ContainerQuery` asks the image a run uses about the
    world the run loads, and loading it loads the plugins that environment installs: a ROS
    simulator's bridge lives in the overlay the run's entrypoint sources. A runner enters an
    auxiliary container without that entrypoint -- ``docker run --entrypoint``, an exec into a
    kept-alive container -- so the environment is set up by the command itself
    (:func:`~robovast.common.execution.run_env_prefix`).
    """
    from dataclasses import replace  # pylint: disable=import-outside-toplevel

    from robovast.common.execution import \
        run_env_prefix  # pylint: disable=import-outside-toplevel
    return replace(spec, command_prefix=run_env_prefix() + list(spec.command_prefix))


def _report_problems(report) -> str:
    """The problems a failed query's JSON report states, as ``stage: message``; ``""`` if none.

    A query command that fails may still print its report, and the report says why where the
    last line of output is only its closing brace (:class:`~robovast.common.simulators.ContainerQuery`).
    """
    if not isinstance(report, dict):
        return ""
    stated = []
    for problem in report.get("problems") or []:
        if isinstance(problem, dict) and problem.get("message"):
            stage = problem.get("stage")
            stated.append(f"{stage}: {problem['message']}" if stage else str(problem["message"]))
        elif isinstance(problem, str) and problem:
            stated.append(problem)
    return "; ".join(stated)[:2000]


def _run_input_files_query(query, vast_dir, *, image_project=None, image_project_tag=None,
                           digests=None):
    """Ask the simulator's own image which files a world is made of.

    A world is not one file -- it is the YAML, whatever it ``extends``, the MJCF that chain
    settles on, and the meshes that MJCF names -- and enumerating that needs the simulator,
    which a backend must not import. So the backend states the question and the answer comes
    from the image that will run the campaign.

    The answer comes back in the CONTAINER's paths, and is translated: the campaign tree is
    exposed at :data:`CONFIG_MOUNT`, which is also where the command named the world, so
    everything the campaign owns is rooted there and nothing under it exists on this host.
    A path that is neither under the mount nor under the campaign directory arrived with the
    image (a packaged world's meshes) and is dropped rather than staged, because copying it
    would put a second, diverging copy of an installed asset into the campaign.

    *digests* collects ``{container name: digest}`` of the image that answered.
    """
    payload = _run_json_query(query, vast_dir, what="the simulator backend's input-files query",
                              image_project=image_project, image_project_tag=image_project_tag,
                              digests=digests)
    if payload.get("packaged"):
        return []

    from robovast.common.simulators import \
        CONFIG_MOUNT  # pylint: disable=import-outside-toplevel

    root = os.path.abspath(vast_dir)
    # Both roots are accepted because both are true of some runner: one that mirrors the tree
    # into a fixed mount answers in the mount's paths, one that can place it at the identical
    # absolute path answers in the campaign's. Neither is a guess about which ran -- a path
    # can only be under one of them.
    mount = CONFIG_MOUNT.rstrip("/")
    relative = []
    for path in payload.get("inputs") or []:
        text = str(path)
        for base in (mount, root):
            if text.startswith(base + os.sep):
                rel = os.path.relpath(text, base)
                if rel not in relative:
                    relative.append(rel)
                break
    return relative


def _last_json_line(lines):
    """The JSON object a container command printed, or ``None``.

    Scanned from the end because a runner interleaves its own progress lines with the
    command's stdout; the answer is the last thing that parses as a JSON object.
    """
    for line in reversed(lines):
        text = str(line).strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _last_json_block(lines):
    """The last indented JSON object a container command printed, or ``None``.

    A tool printing a report with ``indent`` spreads it over lines, opening with a lone ``{``
    and closing with a lone ``}``; the runner's own lines may surround it, never interleave.
    """
    texts = [str(line).rstrip() for line in lines]
    for end in range(len(texts) - 1, -1, -1):
        if texts[end] != "}":
            continue
        for start in range(end, -1, -1):
            if texts[start] != "{":
                continue
            try:
                payload = json.loads("\n".join(texts[start:end + 1]))
            except ValueError:
                return None
            return payload if isinstance(payload, dict) else None
        return None
    return None


def _validated_variation_config(variation_class, parameters):
    """The plugin's own config object for *parameters*, or *parameters* unchanged.

    A plugin declares its destinations on its ``CONFIG_CLASS``; the composition loop
    carries the raw mapping, because that is what other hooks want. Anything that asks a
    plugin *what it will write* needs the validated form.
    """
    model = getattr(variation_class, "CONFIG_CLASS", None)
    if model is None or not isinstance(parameters, dict):
        return parameters
    return model(**parameters)


def _check_declared_contracts(config, classes_and_parameters, scenario_parameters,
                              parameters, vast_dir):
    """Check what each variation says it will write and read, before any of them runs.

    A variation's outputs were never checked at all: the scenario-file check covers only the
    hand-written ``parameters:`` block, so a plugin writing a parameter the ``.osc`` does not
    declare was discovered by the *run* -- after the image pull and the pod schedule. Any
    plugin implementing :meth:`~robovast.common.variation.base_variation.Variation.declared_outputs`
    is checked here instead, on both channels.

    A plugin that declares nothing is skipped rather than guessed at: ``{}`` means
    "undeclared", which is every third-party plugin and was the state of every plugin before
    this existed.

    Inputs are checked in the SAME walk, because the answer depends on order: the variations run
    in the order the ``.vast`` lists them, so a value one reads must already have been put there
    -- by the campaign's own ``parameters:`` block, or by a variation ahead of it. Carrying that
    set through the one loop is what makes "nothing writes this" answerable at all; separately it
    would have to reconstruct the same ordering.

    The ``sim`` half checks the destination is addressable in the backend's schema. Whether
    the *path inside* an override actually exists in a particular world is a question only
    the simulator can answer, so a typo there is still refused in the container.
    """
    valid_names = [p.get('name') for p in (scenario_parameters or [])
                   if isinstance(p, dict) and 'name' in p]
    execution = parameters.get('execution', {}) or {}
    # What a variation could read at this point in the walk: whatever the campaign stated
    # outright, plus what each variation ahead of it writes, added as the walk passes.
    available = set(channel(config, SCENARIO) or {})
    #: ``{slot: parameter}`` for every slot written so far, so a variation reading a slot
    #: resolves the name the campaign gave it without restating it.
    slot_writers: dict = {}

    backend = backend_key_checker = None
    sut_destinations: list = []
    for variation_class, variation_parameters in classes_and_parameters:
        try:
            # Validated first. `declared_outputs` reads `.outputs()` off the plugin's own
            # config object, and what reaches here is the raw mapping from the `.vast` --
            # on which that attribute does not exist, so every plugin answered "undeclared"
            # and this whole check silently did nothing, for every channel. A config that
            # will not validate is skipped rather than reported here; it is refused a
            # moment later with a message about the config itself.
            validated = _validated_variation_config(variation_class, variation_parameters)
            declared = variation_class.declared_outputs(validated) or {}
            reads = variation_class.declared_inputs(validated) or {}
        except Exception as exc:  # noqa: BLE001 - a plugin that cannot answer is not checked
            logger.debug("%s did not declare its contract: %s",
                         variation_class.__name__, exc)
            continue

        # Reads before writes: a variation cannot read what it writes itself, so checking in
        # that order names the variation that is actually missing an input rather than the one
        # that would have supplied it.
        for slot, stated in reads.items():
            name = stated or slot_writers.get(slot)
            if name is None:
                raise ValueError(
                    f"Scenario '{config['name']}': {variation_class.__name__} reads '{slot}', "
                    f"which no earlier variation writes. Either put a variation that writes "
                    f"'{slot}' ahead of this one, or say which parameter holds it: "
                    f"'reads: {{{slot}: <parameter>}}'.")
            if name not in available:
                raise ValueError(
                    f"Scenario '{config['name']}': {variation_class.__name__} reads '{slot}' "
                    f"from '{name}', which no earlier variation writes and the 'parameters:' "
                    f"block does not set. Available here: {sorted(available)}")

        unknown = [n for n in declared.get('scenario', []) if n not in valid_names]
        if unknown and valid_names:
            raise ValueError(
                f"Scenario '{config['name']}': {variation_class.__name__} writes "
                f"{unknown}, which the scenario file does not declare. "
                f"Valid parameters are: {valid_names}")
        available.update(declared.get('scenario', []))
        # The binding a later variation reading the same slot inherits, recorded here for the
        # same reason `update_slots` records it at run time: the name is the campaign's, so a
        # consumer can only know it from whoever wrote it.
        bound = getattr(validated, 'scenario', None)
        if isinstance(bound, dict):
            slot_writers.update({k: v for k, v in bound.items() if isinstance(v, str)})

        sut_destinations.extend(declared.get('sut', []))

        sim_outputs = declared.get('sim', [])
        if not sim_outputs:
            continue
        if backend_key_checker is None:
            from robovast.common.simulators import (  # pylint: disable=import-outside-toplevel
                backend_name, resolve_backend, resolve_sim_path)
            name = backend_name(execution)
            if not name:
                raise ValueError(
                    f"Scenario '{config['name']}': {variation_class.__name__} writes to the "
                    f"'sim' channel ({sim_outputs}), but this campaign declares no simulator "
                    "backend under execution.containers.simulation")
            backend = resolve_backend(name, vast_dir)
            backend_key_checker = (name, resolve_sim_path)
        name, resolve = backend_key_checker
        for path in sim_outputs:
            resolve(backend, path, name)

    # The sut arm. Checked against the file the campaign declared -- the component that
    # owns the schema is the one that says what is addressable, which is what all three
    # channels have in common.
    if sut_destinations:
        from robovast.common.sut_channel import (  # pylint: disable=import-outside-toplevel
            check_destinations)
        check_destinations(execution, vast_dir, sut_destinations)


#: OSC types whose values carry an ``entity_name``. The scenario file declares them
#: (``static_objects: list of spawn_entity``), so which parameters name entities is a fact
#: RoboVAST reads rather than a convention it invents -- the same source that says whether a
#: goal parameter takes one pose or a list.
_ENTITY_TYPES = ("spawn_entity",)


def entity_bearing_parameters(scenario_parameters) -> list:
    """Names of the scenario parameters whose values carry entity names."""
    return [p.get("name") for p in (scenario_parameters or [])
            if isinstance(p, dict)
            and str(p.get("type", "")).replace("listof", "") in _ENTITY_TYPES]


def _entity_names_in(value) -> set:
    """Every ``entity_name`` in a scenario-parameter value, at any depth."""
    if isinstance(value, dict):
        found = {str(value["entity_name"])} if value.get("entity_name") else set()
        for item in value.values():
            found |= _entity_names_in(item)
        return found
    if isinstance(value, list):
        return set().union(*(_entity_names_in(v) for v in value)) if value else set()
    return set()


#: What settles a world query the simulator itself answered by failing: the image is the
#: only thing that can change the answer.
_IMAGE_STEP = ("the simulator in {image} answered the query itself, so that image is what "
               "decides it: check the world path it names, and repin or rebuild the image "
               "if it does not understand the query.")

#: What settles a world query that nothing ran. Kept apart from _IMAGE_STEP because the two
#: send a caller to opposite places, and the reply is the only thing that can tell them
#: apart -- a cluster that cannot start a container says nothing about the .vast.
_CONTAINER_STEP = ("nothing ran the query, so this says nothing about the .vast: check that the "
                   "cluster can start a container (get_resource_usage, or `vast service "
                   "resources`) and validate again.")


class WorldQueryUnavailable(RuntimeError):
    """The world could not be described, with the reason a caller can act on.

    Not "this campaign is wrong": it is unverifiable from here. Kept distinct from a plain
    ``ValueError`` so a caller pre-*checking* can carry on (and warn) while a caller *asking*
    can report why. Collapsing the two makes a failed lookup indistinguishable from a clean one.

    ``next_step`` is what would settle the question, and it is the whole value of this
    exception to a caller who cannot: a reason with no remedy leaves an agent guessing at
    the ``.vast`` for a failure that was never about the file.
    """

    def __init__(self, message: str, *, next_step: str = ""):
        super().__init__(message)
        self.next_step = next_step


def _description_key(backend, block: dict, values_matter: bool) -> str:
    """What a world description depends on: the block, or the block with its override values
    replaced by the paths they address. See :func:`_check_sim_against_world`."""
    from robovast.common.simulators import sim_override_paths  # pylint: disable=import-outside-toplevel

    if values_matter:
        return json.dumps(block, sort_keys=True, default=str)
    root = getattr(backend, "DOTTED_ROOT", None)
    rest = {k: v for k, v in (block or {}).items() if k != root}
    paths = sorted(".".join(p) for p in sim_override_paths(backend, block))
    return json.dumps([rest, paths], sort_keys=True, default=str)


def describe_world_payload(execution, block, vast_dir, *, entities: bool = False,
                           targets: str = "") -> tuple[dict, str]:
    """Ask the simulator what a world provides. Returns ``(payload, image)``.

    One place where this query is run, because there are two callers with the same needs and
    the same traps: the override pre-check below, and the ``describe_world`` operation a caller
    uses to *write* an override in the first place. Raises
    :class:`WorldQueryUnavailable` when no answer is possible, naming which of the reasons it
    is -- no backend, a backend that cannot describe, no container runner here, or a simulator
    that answered nothing -- and :class:`~robovast.common.errors.ImageNotBuilt` when the world
    is described by the campaign's own built image and that is not built yet
    (:func:`_resolve_built_spec`). The image returned is the one the answer came from, named
    by its identity.

    A **partial** answer is not one of those reasons: a simulator that exits non-zero having still
    printed a payload answered what it could, and that payload is returned with whatever it says in
    its own ``errors``. Every consumer here already treats an absent half as unverifiable rather
    than as wrong, so half an answer is strictly better than none.
    """
    from robovast.common.simulators import backend_name  # pylint: disable=import-outside-toplevel
    from robovast.common.simulators import resolve_backend

    name = backend_name(execution or {})
    if not name:
        raise WorldQueryUnavailable(
            "this campaign declares no simulator backend, so it has no world to describe")
    backend = resolve_backend(name, vast_dir)
    query = backend.describe_query(_validated_block(backend, block, name), execution,
                                   entities=entities, targets=targets)
    if query is None:
        raise WorldQueryUnavailable(f"the {name!r} backend cannot describe a world")
    spec, image = _resolve_built_spec(query.spec)
    runner = _make_container_runner(_query_spec(spec), purpose="the world description")
    if runner is None:
        raise WorldQueryUnavailable("no container runner is available here")
    lines = []
    try:
        expose = getattr(runner, "expose", None)
        if expose is not None:
            # Mirrors what a real run mounts: the campaign's own files, at the same
            # CONFIG_MOUNT path _config_in_container() already assumes when it rewrites
            # the command. Without this the query fails even once the path is right.
            from robovast.common.simulators import \
                CONFIG_MOUNT  # pylint: disable=import-outside-toplevel
            expose(vast_dir, CONFIG_MOUNT)
            _stage_query_documents(runner, query, expose)
        runner.run(query.command, lines.append)
    except ExecPathUnavailable:
        # Passed through, not folded into the verdict below: "could not describe this world
        # in <image>" is a claim about this world and this image, and both are fine -- the
        # deployment simply cannot run a command in a container. Callers tell the two apart
        # by the type, and the world and scenario checks report this one as unchecked.
        raise
    except ActionableError:
        # Passed through for the same reason, and for one more: this refusal already names
        # the single command that would move the caller forward -- an image that has to be
        # built before anything can run in it. Folded into the verdict below it loses that,
        # and the cluster advice that replaces it sends a caller to check a cluster that works.
        raise
    except Exception as exc:  # noqa: BLE001 - a failed container is a reason, not a traceback
        # A non-zero exit that nonetheless PRINTED a payload is a partial answer, not a failure: a
        # simulator that could not build the world can still say which plugin keys it has, and that
        # half needs no build. Taking it costs nothing and is what keeps the pre-check alive for a
        # world whose model does not compile here -- the reason travels in the payload's own
        # ``errors``. Generic on purpose: nothing here knows which half was lost.
        partial = _last_json_line(lines)
        if partial is not None:
            return partial, image
        # The command's own last words, not the runner's: an old image whose simulator does not
        # know a flag says so itself ("unrecognized arguments: --overridable"), and that names
        # the remedy. Without this the CalledProcessError left the service returning a bare 500.
        spoke = _command_failure(lines)
        raise WorldQueryUnavailable(
            f"{name} could not describe this world in {image}: {spoke or exc}",
            next_step=(_IMAGE_STEP.format(image=image) if spoke else _CONTAINER_STEP)) from None
    finally:
        runner.close()
    payload = _last_json_line(lines)
    if payload is None:
        raise WorldQueryUnavailable(
            f"{name} could not describe this world in {image}: "
            f"{_command_failure(lines) or '(no output)'}",
            next_step=_IMAGE_STEP.format(image=image))
    return payload, image


def _command_failure(lines) -> str:
    """The most explanatory line a failed container printed, or ``""``.

    Scanned from the end for the command's own diagnostic, skipping the runner's framing (the
    ``docker run`` echo, an ``Output:`` header) -- what a caller needs is the simulator's
    complaint, not how it was invoked.
    """
    for line in reversed([str(item).strip() for item in lines]):
        if not line or line.startswith(("docker ", "Command failed", "Output:", "usage:")):
            continue
        return line[:400]
    return ""


def _check_sim_against_world(execution, configs, vast_dir, scenario_parameters=None):
    """Check every ``sim`` override addresses a plugin the world actually has.

    The ``sim`` channel is writable without this but not *discoverable*: a campaign writes
    ``components.floorplna.size``, composes cleanly, ships, pulls the image, schedules the pod,
    and only then is refused by ``apply_overrides``. Nothing before the container could tell,
    because resolving a world's ``extends`` chain needs the simulator.

    Checked per **distinct** question, and only when the campaign actually overrides something --
    a container run is not free, and a campaign that only selects worlds has nothing to check.
    What a world offers depends on the world and on WHICH paths are overridden, not on the values
    written to them, so blocks that differ only in their values share one description. The one
    exception is a scenario that names entities: overrides can add those (an obstacle placement),
    so there the values are part of the question and every distinct block is asked. Keyed this
    way because a campaign sweeping a numeric world value has one distinct block per level -- a
    contact draw per seed is hundreds -- and asking a container per level turned composition into
    minutes of model compiles for an answer that never changed.

    Only the *plugin key* is verified. A path a world leaves at its default is legitimately
    absent from what the simulator reports, so flagging it would refuse a correct campaign;
    a plugin key matching nothing is unambiguous.

    A backend that cannot describe a world, or a runner that is not available here, means no
    check -- the campaign behaves exactly as it did before, and is refused in the container if
    it is wrong. A **partial** description means no check for the half it could not answer: the
    entity check needs a compiled model, the plugin-key check does not, so a world that fails to
    build still gets the cheaper one. Each half that goes unchecked says so.
    """
    from robovast.common.simulators import backend_name  # pylint: disable=import-outside-toplevel
    from robovast.common.simulators import (
        resolve_backend,
        sim_override_paths,
        unknown_override_paths,
    )

    name = backend_name(execution or {})
    if not name:
        return
    backend = resolve_backend(name, vast_dir)
    entity_params = entity_bearing_parameters(scenario_parameters)

    # Group by the question, not by the block: one description serves every configuration
    # whose world and override PATHS agree, unless entities are in play (see the docstring).
    values_matter = bool(entity_params)
    by_block = {}
    for config in configs:
        block = config.get("sim") or {}
        by_block.setdefault(_description_key(backend, block, values_matter),
                            (block, []))[1].append(config)

    for block, sharing in by_block.values():
        wanted = sim_override_paths(backend, block)
        named = set()
        for config in sharing:
            params = config.get("config") or {}
            for param in entity_params:
                named |= _entity_names_in(params.get(param))
        if not wanted and not named:
            continue

        try:
            payload, _image = describe_world_payload(
                execution, block, vast_dir, entities=bool(named))
        except (ExecPathUnavailable, ActionableError) as exc:
            # Advisory, like the arm below and for the reason in this function's docstring --
            # but with no second attempt to make: neither a deployment that cannot run a
            # command in a container nor an image that is not built yet is changed by
            # dropping the overrides, so the retry below would be refused identically.
            logger.warning("sim overrides were not pre-checked (%s). They are still refused "
                           "in the container if they are wrong.", exc)
            return
        except WorldQueryUnavailable as exc:
            # A simulator too old to take the overrides on its describe (no ``--override``: it
            # says "unrecognized arguments" and exits) can still answer the half that does not
            # need them. Losing the plugin-key check as well would make an old image the least
            # checked case rather than the second-best one, so it is asked again without them --
            # a second container only in the degraded case, never in the working one.
            base = _block_without_overrides(backend, block)
            payload = None
            if base != block:
                try:
                    payload, _image = describe_world_payload(
                        execution, base, vast_dir, entities=False)
                except WorldQueryUnavailable:
                    payload = None
            if payload is None:
                # Say so. At debug level this silently disarmed the check for exactly the
                # campaigns most in need of it -- one whose world ships in its own built image
                # answers nothing, and a misspelled component address then sailed through to the
                # container.
                logger.warning(
                    "sim overrides were not pre-checked (%s): %s. They are still refused in the "
                    "container if they are wrong.",
                    exc,
                    ", ".join(sorted(".".join(w) for w in wanted))
                    or "the entities this scenario names")
                return
            if named:
                logger.warning(
                    "the entities this scenario names were not pre-checked (%s): %s. The world "
                    "was described without this configuration's overrides, so the entities those "
                    "overrides add are not in the answer. They are still refused in the container "
                    "if they are wrong.",
                    exc, ", ".join(sorted(named)))
                named = set()

        errors = payload.get("errors") or {}
        if errors and named:
            # The plugin-key half below still runs -- what a partial answer costs is the entity
            # check, and which half went is worth a line. Silence here would read as a clean check.
            logger.warning(
                "the entities this scenario names were not pre-checked (%s): %s. They are still "
                "refused in the container if they are wrong.",
                "; ".join(f"{k}: {v}" for k, v in sorted(errors.items())), ", ".join(sorted(named)))

        # `addresses` is the set the simulator says an override may name, and it is exactly what
        # that simulator's own resolution accepts.
        available = payload.get("addresses")
        if not isinstance(available, list):
            # An image that does not publish it cannot be checked against. Deriving the set from
            # something else would be worse than not checking: a describe that names components
            # its own way need not match the paths an override carries, so every comparison would
            # fail and a working campaign would be refused for it.
            logger.warning(
                "sim overrides were not pre-checked: this world's simulator does not report the "
                "addresses an override may name, so there is nothing to check them against. They "
                "are still refused in the container if they are wrong.")
            return
        unknown = unknown_override_paths(wanted, available)
        if unknown:
            raise ValueError(
                f"sim override targets no component in this world: {', '.join(unknown)}. "
                f"The world has: {', '.join(sorted(available)) or '(none)'}")

        compiled = payload.get("entities")
        if named and compiled is not None:
            missing = sorted(named - set(compiled))
            if missing:
                raise ValueError(
                    "the scenario drives entities this world does not compile: "
                    f"{', '.join(missing)}. The world has: "
                    f"{', '.join(sorted(compiled)) or '(none)'}. Nothing can create them at "
                    "run time -- which entities exist is settled when the model compiles.")


def _block_without_overrides(backend, block):
    """*block* with the backend's override tree removed -- what a world's own file declares.

    The fallback question, for a simulator whose describe cannot take overrides: which plugin
    keys does this world have? That half needs no overrides, so it survives an image that cannot
    answer the other one.
    """
    root = getattr(backend, "DOTTED_ROOT", None)
    if not root:
        return block
    return {k: v for k, v in (block or {}).items() if k != root}


def _validated_block(backend, block, name):
    """The backend's validated view of a resolved ``sim`` block."""
    from robovast.common.simulators import _validated_cfg  # pylint: disable=import-outside-toplevel
    return _validated_cfg(backend, dict(block or {}), name)


def _resolve_config_sut_blocks(configs, parameters, vast_dir, output_dir):
    """Resolve every configuration's ``sut`` block and write the files it implies.

    Runs after the variation loop, for the same reason the ``sim`` twin does: a
    configuration's settings do not exist before it. The authored ``sut:`` block is the
    fixed part and a variation's value wins over it, which is the precedence the other two
    channels already have.

    Each cell gets its own rewritten copy of every source it touched, staged through
    ``_config_files`` -- machinery that is already per configuration, which is why this
    half needs nothing from the backend.
    """
    from robovast.common.sut_channel import (  # pylint: disable=import-outside-toplevel
        ENV_SOURCE, SutChannelError, check_destinations, declared_sources, materialize,
        merge_sut_block, split_destination)

    execution = parameters.get("execution", {}) or {}
    authored = {c.get("name"): channel(c, SUT)
                for c in (parameters.get("configuration") or [])}
    # A DECLARED SOURCE IS STAGED EVEN WHEN NOTHING ADDRESSES IT. Declaring one drops the original
    # from run_files for the campaign as a whole, so returning early here leaves a campaign that
    # declares a source and varies nothing with no copy of that file anywhere -- and the stack fails
    # on a missing path, a long way from the declaration.
    if not declared_sources(execution, vast_dir):
        return

    # THE FIXED BLOCK IS CHECKED LIKE A FACTOR IS. A variation's destinations are checked with
    # the rest of its declared outputs; an authored block reaches no plugin, and a mapping
    # format's assignment creates the path it was given -- so a misspelt destination would
    # write a key the stack never reads, in a cell that runs and reports normally. Checked
    # once over the union rather than per configuration: what a source can address depends on
    # the file, and every configuration reads the same one.
    fixed = {destination for block in authored.values() for destination in block}
    if fixed:
        check_destinations(execution, vast_dir, sorted(fixed))

    for config in configs:
        block = merge_sut_block(authored.get(config.get("_config_name")) or {},
                                config.get("sut") or {})
        # No `continue` on an empty block, for the same reason: this configuration still needs its
        # copy of every declared source. `materialize` writes an untouched source out as loaded, so
        # an empty block yields a file equivalent to the campaign's own -- which is exactly what a
        # control cell should run.
        # The environment is the channel's second carrier and no execution backend
        # delivers it per configuration yet. Refused rather than dropped: a destination
        # that quietly does nothing is a campaign whose factor did not vary, reported
        # nowhere.
        env_bound = [d for d in block if split_destination(d)[0] == ENV_SOURCE]
        if env_bound:
            raise SutChannelError(
                f"{', '.join(sorted(env_bound))}: the sut: channel's environment carrier "
                "is not delivered per configuration yet, so these would silently do "
                "nothing. Address a declared config file instead.")
        contribution = materialize(execution, vast_dir, block, output_dir,
                                   config.get("name", ""))
        config["sut"] = block
        config.setdefault("_config_files", []).extend(contribution.files)


def _check_config_file_paths(configs, scenario_file):
    """Refuse a per-configuration file that would land on one the run owns.

    A configuration's copy of a file is staged where the campaign's copy would have been,
    at ``/config/<deploy path>`` -- which is also where the run's own furniture lives: the
    entrypoint, the parameter documents, the scripts every container sources. A deploy path
    equal to one of those would replace it.

    Refused here because the cluster discovers it late and unhelpfully: as a pod whose
    entrypoint is a campaign's YAML file, after the image pull, at the cost of a cell.
    """
    from robovast.common.execution import (  # pylint: disable=import-outside-toplevel
        RESERVED_CONFIG_MOUNT_NAMES, RESERVED_CONFIG_MOUNT_PATTERNS)

    reserved = set(RESERVED_CONFIG_MOUNT_NAMES)
    if scenario_file:
        reserved.add(os.path.basename(scenario_file))
    for config in configs:
        for deploy_rel, _src in (config.get("_config_files") or []):
            name = os.path.basename(deploy_rel)
            if os.path.dirname(deploy_rel):
                # Only the mount root is contested: the run writes nothing into a
                # subdirectory of it, so `nav2/scenario.config` is a campaign's own
                # business.
                continue
            if name in reserved or any(fnmatch.fnmatch(name, p)
                                       for p in RESERVED_CONFIG_MOUNT_PATTERNS):
                raise ValueError(
                    f"Config '{config.get('name')}': the file '{deploy_rel}' would be "
                    f"staged over one the run itself owns at the config mount. RoboVAST "
                    f"puts these there: {', '.join(sorted(reserved))} (and "
                    f"{', '.join(RESERVED_CONFIG_MOUNT_PATTERNS)}). Deploy it under a "
                    f"subdirectory, or rename it.")


def _query_key(query) -> str:
    """What a :class:`~robovast.common.simulators.ContainerQuery` asks, as one string.

    Two queries with the same image, command and documents ask the same question of the same
    simulator and get the same answer; the key is that and nothing more, so a backend whose
    query does carry a block's overrides is still asked once per distinct set of them.
    """
    from dataclasses import asdict  # pylint: disable=import-outside-toplevel
    return json.dumps({"spec": asdict(query.spec), "command": list(query.command),
                       "documents": query.documents}, sort_keys=True, default=str)


def _resolve_config_sim_blocks(configs, parameters, vast_dir, run_files,
                               scenario_parameters=None, *,
                               image_project=None, image_project_tag=None,
                               container_queries: bool = True, aux_images=None,
                               aux_digests=None):
    """Resolve every configuration's ``sim`` block, and stage the worlds they name.

    Runs **after** the variation loop, because that is the first point at which a
    configuration's simulator settings exist: the campaign's ``simulation`` block is only
    the default, and a variation writing ``sim_values`` overlays it per cell.

    Two things come out of it. Each configuration carries its resolved block (recorded in
    ``configurations.yaml``, written to ``sim.config``, and read by the backend at dispatch),
    and the **union** of the worlds those blocks name joins ``run_files``, once per distinct
    block, since a campaign varying its world has several and each has to be mounted for the
    simulator to open it.

    Where the backend answers with a question for the simulator's image, each distinct
    *question* is asked once (:func:`_query_key`), not each distinct block: a query may
    depend on less than the block it is asked for -- one naming only the world, while the
    block also carries an override that swaps a mesh -- so a sweep varying such an override
    is one question however many blocks it has. Each ask is a container round trip, which is
    what makes asking per question rather than per block worth it.

    Errors are raised when the campaign actually uses the channel and swallowed when it does
    not: a ``sim:`` path that no backend accepts is a mistake worth failing composition for,
    while a backend that merely cannot be imported here must not break a campaign that never
    mentions it (validation reports that properly elsewhere).

    *aux_images* collects ``{container name: image}`` of each query's container, which the
    composition result carries, and *aux_digests* the digest each ran, which a cache hit is
    checked against (:func:`_cached_entry_is_current`).
    """
    from robovast.common.simulators import backend_name  # pylint: disable=import-outside-toplevel
    from robovast.common.simulators import flatten_sim_block, merge_sim_block, sim_input_files

    execution = parameters.get("execution", {}) or {}
    if not backend_name(execution):
        return

    authored = {c.get("name"): channel(c, SIM)
                for c in (parameters.get("configuration") or [])}
    uses_channel = any(authored.values()) or any(c.get("sim") for c in configs)

    seen_blocks = {}
    for config in configs:
        # The authored per-configuration block first, then what variations wrote, so a
        # variation's value wins over the fixed one it varies -- the same precedence
        # `parameters:` and a scenario-parameter variation already have.
        sim_values = flatten_sim_block(authored.get(config.get("_config_name")) or {})
        sim_values.update(config.get("sim") or {})
        deploy_paths = {rel for rel, _ in (config.get("_config_files") or [])}
        try:
            resolved = merge_sim_block(
                execution, sim_values, vast_dir, deploy_paths=deploy_paths)
        except Exception as exc:  # noqa: BLE001 - re-raised only where it is the user's
            if uses_channel:
                raise
            logger.debug("simulator backend contributed no sim block: %s", exc)
            return
        config["sim"] = resolved
        seen_blocks.setdefault(json.dumps(resolved, sort_keys=True, default=str), resolved)

    # True when the failure happened *inside* the query rather than while resolving the
    # backend around it -- the same line `_backend_run_files` draws, drawn from in here
    # because `sim_input_files` owns both halves. Nothing between the two catches, so the
    # exception the caller re-raises is the original, with whatever next_step it carries.
    query_failed = []
    answers: dict = {}

    def ask(query):
        key = _query_key(query)
        if key in answers:
            return answers[key]
        try:
            _record_aux_image(aux_images, query)
            answers[key] = _run_input_files_query(
                query, vast_dir, image_project=image_project,
                image_project_tag=image_project_tag, digests=aux_digests)
        except BaseException:
            query_failed.append(True)
            raise
        return answers[key]

    for block in seen_blocks.values():
        query_failed.clear()
        try:
            declared = sim_input_files(execution, block, vast_dir,
                                       run_query=ask if container_queries else None)
        except Exception as exc:  # noqa: BLE001 - as above
            if query_failed:
                # Raised whether or not the campaign writes the channel: what a world is made
                # of is not a matter of taste a campaign can decline, and an incomplete answer
                # reads exactly like a complete one until the run opens a file that never
                # travelled.
                raise
            if uses_channel:
                raise
            logger.debug("simulator backend declared no input files: %s", exc)
            continue
        for rel in declared:
            # An ABSOLUTE path is already staged: it is a configuration's own file, whose
            # `sim` value names the config mount rather than the campaign directory. Adding
            # it to run_files would ask the campaign to stage a path that exists only inside
            # a container -- which is the shape a variation that generates its cell's world
            # produces, and the one case where the world is not a campaign file at all.
            if os.path.isabs(rel):
                continue
            if rel not in run_files:
                run_files.append(rel)

    if container_queries:
        _resolve_recording_left_out(configs, parameters, vast_dir, seen_blocks,
                                    image_project=image_project,
                                    image_project_tag=image_project_tag,
                                    aux_images=aux_images, aux_digests=aux_digests)

    try:
        _check_sim_against_world(execution, configs, vast_dir, scenario_parameters)
    except ValueError:
        # The campaign's own mistake, and the whole point of checking here.
        raise
    except Exception as exc:  # noqa: BLE001 - an unavailable checker is not a bad campaign
        logger.debug("sim overrides were not pre-checked: %s", exc)


def query_on_demand_streams(execution, block, vast_dir, *, image_project=None,
                            image_project_tag=None, aux_images=None, aux_digests=None,
                            answers=None):
    """The streams the simulator computes only on demand, for one resolved ``sim`` block.

    ``None`` when the backend cannot say; otherwise ``[{"topic", "type"}, ...]``, asked of the
    campaign's own image where the backend needs the world loaded to answer. Raises when the
    question cannot be answered: the alternative -- recording every stream -- is exactly what
    the answer exists to prevent, and it would look like a run that went fine.

    *answers* memoizes replies by what a query asks (:func:`_query_key`), so blocks that ask the
    same question share one container round trip.
    """
    from robovast.common.simulators import \
        sim_on_demand_streams  # pylint: disable=import-outside-toplevel

    def ask(query):
        key = _query_key(query)
        if answers is not None and key in answers:
            return answers[key]
        _record_aux_image(aux_images, query)
        reply = _run_json_query(query, vast_dir,
                                what="the simulator backend's on-demand streams query",
                                image_project=image_project, image_project_tag=image_project_tag,
                                digests=aux_digests)
        if answers is not None:
            answers[key] = reply
        return reply

    return sim_on_demand_streams(execution, block, vast_dir, run_query=ask)


def left_out_streams(parameters, streams) -> list:
    """*streams* less those the campaign itself names for its results side.

    A decoder entry or a camera panel naming a topic is the campaign asking for it, as surely
    as listing it under ``execution.recording.ros2.topics`` -- and validation already holds
    every such topic to be recorded -- so it is never left out.
    """
    from robovast.common.config_validation import \
        named_recorded_topics  # pylint: disable=import-outside-toplevel
    named = {topic for topic, _field in named_recorded_topics(parameters or {})}
    return [s for s in (streams or []) if s["topic"] not in named]


def _resolve_recording_left_out(configs, parameters, vast_dir, blocks, **query_kwargs):
    """Freeze into each configuration which of the simulator's streams its ROS bag leaves out.

    Asked per distinct ``sim`` block, because which streams exist and which are rendered on
    demand is a property of the world and of its overrides. The answer is part of the
    configuration (``recording.ros2.left_out``): every run of it records the same topic set, and
    the record of why a topic is absent sits beside the configuration rather than in a log.

    Nothing is asked when the campaign names its topics, nor when the backend cannot say; a
    stream the campaign's results side names is kept (:func:`left_out_streams`).
    """
    from robovast.common.config import \
        records_every_ros2_topic  # pylint: disable=import-outside-toplevel
    execution = parameters.get("execution", {}) or {}
    if not records_every_ros2_topic(execution):
        return
    answers, by_block = {}, {}
    for key, block in blocks.items():
        by_block[key] = query_on_demand_streams(execution, block, vast_dir, answers=answers,
                                                **query_kwargs)
    for config in configs:
        streams = by_block.get(json.dumps(config.get("sim"), sort_keys=True, default=str))
        if streams is not None:
            config["recording"] = {"ros2": {"left_out": left_out_streams(parameters, streams)}}


def _backend_cfg(backend, execution, name):
    """The backend's own validated config block."""
    from robovast.common.config import \
        SIMULATION_CONTAINER  # pylint: disable=import-outside-toplevel
    from robovast.common.simulators import _validated_cfg  # pylint: disable=import-outside-toplevel
    block = (execution.get("containers") or {}).get(SIMULATION_CONTAINER) or {}
    return _validated_cfg(backend, dict(block), name)


def _generated_run_files(vast_dir, parameters, records, container_queries=True):
    """Files produced by ``execution.generate``, as paths relative to the ``.vast``.

    Derived from each entry's declared ``out`` rather than from *records*, so the
    isolated compose subprocess -- which does not re-run the generators -- still picks up
    what the parent produced without importing a single generator class.
    """
    entries = parameters.get("execution", {}).get("generate") or []
    if not entries:
        return []
    if records:
        return [rel for record in records for rel in record.get("outputs", [])]
    found = []
    for index, entry in enumerate(entries):
        name, params = parse_generate_entry(entry, index)
        out_dir = resolve_out_dir(params.get("out"), vast_dir,
                                  f"execution.generate[{index}].{name}")
        if not os.path.isdir(out_dir):
            if not container_queries:
                # Composing a report, where a generator needing a container was skipped: no
                # directory is the expected outcome, not a `.vast` naming a file that is not
                # there. Composing to RUN still passes True and still fails here.
                continue
            raise missing_input_error(
                [(f"execution.generate[{index}].{name}.out", params.get("out"), out_dir)])
        found.extend(collect_output_files(out_dir, vast_dir))
    return found


def collect_filtered_files(filter_pattern, rel_path):
    """Collect files from scenario directory that match the filter patterns"""
    filtered_files = []
    logger.debug(f"Collecting filtered files from: {rel_path}")
    if not filter_pattern:
        return filtered_files
    for root, _, files in os.walk(rel_path):
        for file in files:
            file_path = os.path.join(root, file)
            if matches_patterns(file_path, filter_pattern, rel_path):
                key = os.path.relpath(file_path, rel_path)
                filtered_files.append(key)

    return filtered_files


def matches_patterns(file_path, patterns, base_dir):
    """Check if a file matches any of the gitignore-like patterns with support for ** recursive matching"""
    if not patterns:
        return False

    # Get relative path from base directory
    try:
        rel_path = os.path.relpath(file_path, base_dir)
    except ValueError:
        # Path is not relative to base_dir
        return False

    # Normalize path separators for consistent matching
    rel_path = rel_path.replace(os.sep, '/')

    for pattern in patterns:
        if _match_pattern(rel_path, pattern):
            return True

    return False


def _match_pattern(rel_path, pattern):
    """Match a single pattern against a relative path, supporting ** for recursive matching"""
    # Normalize pattern separators
    pattern = pattern.replace(os.sep, '/')

    # Handle directory patterns (ending with /)
    if pattern.endswith('/'):
        pattern = pattern[:-1]
        # Check if any parent directory matches
        parts = rel_path.split('/')
        for i in range(len(parts)):
            parent_path = '/'.join(parts[:i+1])
            if _glob_match(parent_path, pattern):
                return True
        return _glob_match(os.path.dirname(rel_path), pattern)
    else:
        # Handle file patterns
        if _glob_match(rel_path, pattern):
            return True
        # Also check just the filename
        if _glob_match(os.path.basename(rel_path), pattern):
            return True
        return False


def _glob_match(path, pattern):
    """Enhanced glob matching with support for ** recursive patterns"""
    # Handle ** patterns
    if '**' in pattern:
        return _match_recursive_pattern(path, pattern)
    else:
        # Use standard fnmatch for simple patterns
        return fnmatch.fnmatch(path, pattern)


def _match_recursive_pattern(path, pattern):
    """Match patterns containing ** for recursive directory matching"""

    # Split pattern by ** to handle each part
    pattern_parts = pattern.split('**')

    if len(pattern_parts) == 1:
        # No ** in pattern, use standard matching
        return fnmatch.fnmatch(path, pattern)

    # Convert glob pattern to regex, handling ** specially
    regex_pattern = ''
    for i, part in enumerate(pattern_parts):
        if i > 0:
            # Add regex for ** (match zero or more path segments)
            regex_pattern += '(?:[^/]+/)*'

        # Convert glob to regex for this part
        if part:
            # Remove leading/trailing slashes to avoid double slashes
            part = part.strip('/')
            if part:
                # Convert fnmatch pattern to regex
                part_regex = fnmatch.translate(part).replace('\\Z', '')
                # Remove the (?ms: prefix and ) suffix that fnmatch.translate adds
                if part_regex.startswith('(?ms:'):
                    part_regex = part_regex[5:-1]
                regex_pattern += part_regex
                if i < len(pattern_parts) - 1:
                    regex_pattern += '/'

    # Ensure the pattern matches the entire string
    regex_pattern = '^' + regex_pattern + '$'

    try:
        return bool(re.match(regex_pattern, path))
    except re.error:
        # Fallback to simple fnmatch if regex fails
        return fnmatch.fnmatch(path, pattern)


class UnknownVariationClass(ValueError):
    """A variation name resolved to no entry point and no local file reference.

    A ``ValueError`` subclass so every existing handler is unaffected -- composition still
    aborts on it, which is the point: a name nobody can resolve must never be skipped. It
    carries :attr:`class_name` so a caller can tell *this* failure from the other
    ``ValueError`` this resolution raises (an invalid local plugin) without matching on
    message text, and decide whether it is a failure *for them*. Validation is the one
    caller for which it may not be -- see
    ``config_validation._config_block_problems``.
    """

    def __init__(self, message, class_name=""):
        super().__init__(message)
        self.class_name = class_name


def _get_variation_classes(scenario_config, vast_dir=""):
    """
    Read variation class names scenario

    A variation is named either by an installed ``robovast.variation_types``
    entry point or by a local ``<path>.py:<Class>`` file reference resolved
    relative to ``vast_dir`` (parity with search strategies/extractors and
    results postprocessing).

    Returns ``(variation_class, parameters, ref)`` per entry, *ref* being the name as the
    ``.vast`` wrote it -- what a message quotes to point a reader back into the file.
    """

    # Get the variation list from settings
    variation_list = scenario_config.get('variations', [])

    if not variation_list or not isinstance(variation_list, list):
        return []

    # Dynamically discover available variation classes from entry points
    available_classes = {}

    # Load variation types from robovast.variation_types entry point
    try:
        eps = entry_points()
        variation_eps = eps.select(group='robovast.variation_types')

        ep_list = list(variation_eps)
        if not ep_list:
            logger.warning("No variation types found in entry points. This usually means the package is not properly installed.")
            logger.warning("Try running: poetry install")
            print("WARNING: No variation type plugins found! Run 'poetry install' to register plugins.")

        for ep in ep_list:
            try:
                variation_class = ep.load()
                available_classes[ep.name] = variation_class
                logger.debug(f"Loaded variation type: {ep.name}")
            except Exception as e:
                logger.warning(f"Failed to load variation type '{ep.name}': {e}")
                print(f"Warning: Failed to load variation type '{ep.name}': {e}")
    except Exception as e:
        logger.error(f"Failed to load variation types from entry points: {e}")
        print(f"Warning: Failed to load variation types from entry points: {e}")

    # Extract variation class names from the list
    variation_classes = []
    for item in variation_list:
        if isinstance(item, dict):
            # Each item in the list should be a dict with one key (the class name)
            for class_name in item.keys():
                if class_name in available_classes:
                    variation_classes.append((available_classes[class_name], item[class_name], class_name))
                elif is_file_ref(class_name):
                    # Local '<path>.py:<Class>' reference relative to the .vast dir.
                    variation_class = load_ref(class_name, 'robovast.variation_types', vast_dir)
                    errors = _validate_variation_class(class_name, variation_class)
                    if errors:
                        raise ValueError(
                            f"Invalid variation plugin '{class_name}': {'; '.join(errors)}")
                    variation_classes.append((variation_class, item[class_name], class_name))
                else:
                    error_msg = f"Unknown variation class '{class_name}' found in variation file.\n"
                    if not available_classes:
                        error_msg += "No variation plugins are registered. This usually means the robovast package is not properly installed.\n"
                        error_msg += "To fix this, run: poetry install\n"
                        error_msg += "If you're in a CI environment, ensure 'poetry install' (without --no-root) has been executed."
                    else:
                        error_msg += f"Available variation types: {', '.join(available_classes.keys())}.\n"
                        error_msg += (
                            f"'{class_name}' is not built into robovast/robovast-nav. If it comes from a "
                            "third-party package (e.g. 'scenario_mt'), declare that package in the "
                            "top-level 'plugins:' list of your .vast so it is installed before composing, "
                            "e.g.:\n"
                            "  plugins:\n"
                            "  - 'my_plugin @ git+https://github.com/org/repo@ref'\n"
                            "Then re-run so the variation names resolve via its entry points.\n"
                            "Alternatively, use a '<path>.py:<Class>' file reference for a local module.")
                    raise UnknownVariationClass(error_msg, class_name=class_name)

    return variation_classes


def _validate_relative_path(path, description="path"):
    """Validate that a path is relative and does not escape its base directory."""
    if os.path.isabs(path):
        raise ValueError(f"{description} must be relative, got absolute path: {path}")
    normalized = os.path.normpath(path)
    if normalized.startswith('..'):
        raise ValueError(f"{description} must not escape the base directory: {path}")


def _section(obj, key):
    """``obj[key]`` whether *obj* is a plain dict or a pydantic model, else ``None``.

    The config reaches this module both ways -- raw YAML during composition, validated models
    from the service -- and the nested ``visualization`` tree would otherwise need this pair of
    branches at every level.
    """
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None) if obj is not None else None


def _collect_analysis_input_files(parameters, base_dir=None):
    """Collect file paths referenced in the explorer notebooks and results.postprocessing."""
    analysis_files = []

    # Explorer notebooks: visualization.results.explorer.notebooks
    visualizations = _section(
        _section(_section(_section(parameters, 'visualization'), 'results'), 'explorer'),
        'notebooks') or []

    # Collect postprocessing files from results_processing section.
    # The top-level config key is ``results_processing`` (not ``results``).
    data = parameters.get('results_processing') or parameters.get('results')
    if isinstance(data, dict):
        postprocessing = data.get('postprocessing') or []
    elif data is not None and hasattr(data, 'postprocessing'):
        postprocessing = data.postprocessing or []
    else:
        postprocessing = []

    # The search section also carries postprocessing entries and an extract
    # plugin, all of which may be local file refs that must be bundled.
    search = parameters.get('search')
    search_postprocessing = []
    search_extract_plugin = None
    if isinstance(search, dict):
        search_postprocessing = search.get('postprocessing') or []
        extract = search.get('extract')
        if isinstance(extract, dict):
            search_extract_plugin = extract.get('plugin')

    for viz_entry in visualizations:
        if isinstance(viz_entry, dict):
            for _plugin_name, plugin_config in viz_entry.items():
                if isinstance(plugin_config, dict):
                    for _key, path in plugin_config.items():
                        if isinstance(path, str) and (path.endswith('.ipynb') or path.endswith('.py')):
                            analysis_files.append(path)

    def _collect_ref(value):
        """Collect a local module path from an entry-point/file ref or file value."""
        if not isinstance(value, str) or os.path.isabs(value):
            return
        path_part = file_ref_path(value) or value
        candidate = os.path.join(base_dir, path_part) if base_dir else path_part
        if os.path.isfile(candidate):
            analysis_files.append(path_part)

    # A postprocessing plugin is referenced by its command *name* (an entry-point
    # name or a ``./path.py:Class`` file ref, e.g. ``./search/metrics.py:QuadMetrics``)
    # and may carry file-ref params. Collect local modules from both, across the
    # results_processing and search postprocessing lists.
    for pp_entry in [*postprocessing, *search_postprocessing]:
        if isinstance(pp_entry, str):
            _collect_ref(pp_entry)
        elif isinstance(pp_entry, dict):
            for plugin_name, plugin_params in pp_entry.items():
                _collect_ref(plugin_name)
                if isinstance(plugin_params, dict):
                    for _key, value in plugin_params.items():
                        _collect_ref(value)

    # The search extract plugin itself may be a local file ref.
    _collect_ref(search_extract_plugin)

    # Custom run-view panels ship a built Module-Federation bundle next to the .vast
    # (``visualization.results.run_view.panels: - custom: {remote: <dir-or-remoteEntry.js>}``). Stage every
    # file in each bundle dir so remoteEntry.js + its chunks land in _config/ and are served
    # per campaign at runtime. Package panels (entry-point types) ship their own assets and
    # are not collected here.
    panels = _section(_section(_section(_section(parameters, 'visualization'), 'results'),
                               'run_view'), 'panels')
    if base_dir and panels:
        for entry in panels:
            if isinstance(entry, dict) and 'type' not in entry and len(entry) == 1:
                (ptype, props), = entry.items()
            elif isinstance(entry, dict):
                ptype, props = entry.get('type'), entry
            else:
                continue
            if ptype != 'custom' or not isinstance(props, dict):
                continue
            remote = props.get('remote')
            if not isinstance(remote, str) or os.path.isabs(remote):
                continue
            bundle_dir = os.path.dirname(remote) if remote.endswith('.js') else remote
            abs_bundle = os.path.join(base_dir, bundle_dir) if bundle_dir else base_dir
            if not os.path.isdir(abs_bundle):
                continue
            for root, _dirs, files in os.walk(abs_bundle):
                for fn in files:
                    rel = os.path.relpath(os.path.join(root, fn), base_dir)
                    if rel not in analysis_files:
                        analysis_files.append(rel)

    # Collect files declared by class-based postprocessing plugins via
    # get_files_to_copy().  This is how e.g. the ``command`` plugin ensures
    # that the referenced script ends up in _config/ so it is available at
    # execution time.
    if base_dir and postprocessing:
        # Lazy import to avoid circular dependency at module load time.
        from robovast.results_processing.postprocessing import \
            load_postprocessing_plugins  # pylint: disable=import-outside-toplevel
        plugins = load_postprocessing_plugins()
        for pp_entry in postprocessing:
            if isinstance(pp_entry, str):
                plugin_name, params = pp_entry, {}
            elif isinstance(pp_entry, dict) and len(pp_entry) == 1:
                plugin_name, params = next(iter(pp_entry.items()))
                if not isinstance(params, dict):
                    params = {}
            else:
                continue
            plugin_obj = plugins.get(plugin_name)
            if plugin_obj is not None and hasattr(plugin_obj, 'get_files_to_copy'):
                for f in plugin_obj.get_files_to_copy(base_dir, params):
                    if f not in analysis_files:
                        analysis_files.append(f)

    return analysis_files


#: Keys of ``execution:`` that composition consumes itself, and therefore does not hand to
#: the backend. Each re-surfaces under its own top-level key of the composed campaign data --
#: ``scenario_file`` as ``scenario_file``, ``run_files`` as ``_run_files``, ``generate`` as
#: ``_generated`` -- so passing them on as well would be a second, staler copy.
#:
#: This is the whole exception list. Anything else a campaign states under ``execution:``
#: reaches the backend, including a field added after this comment was written.
COMPOSITION_ONLY_EXECUTION_KEYS = frozenset({"scenario_file", "run_files", "generate"})


# Bump this whenever the cache storage format changes, to auto-invalidate stale entries.
# 7: _run_files now also carries files produced by execution.generate, so a cached entry
# from 6 describes a different input set than the same .vast composes today.
# 8: execution is carried as a copy rather than a hand-listed subset, so a cached entry
# from 7 is missing the keys that list forgot -- a .vast unchanged since then composes
# byte-identically and would otherwise replay the gap.
# 9: _run_files now also carries the local plugin modules the config references, so a cached
# entry from 8 describes both a different input set and a different config identity -- the
# modules are content-hashed, and earlier formats do not carry them.
# 10: a configuration's staged files are addressed at the config mount rather than under a
# per-configuration directory, and an entry carries its RESOLVED sim block -- so one written
# by 9 replays container paths that no longer exist.
# 11: an entry carries the image of each auxiliary container its composition ran
# (``aux_container_images``), which a hit hands to the campaign's image fixer -- one written
# by 10 cannot say which helper images its configurations came from.
# 12: an entry carries the digest of each of those images and the files its composition read
# beyond the key (:func:`_cached_entry_is_current`), without which a hit cannot be checked.
# 13: each configuration carries its ``.vast`` block and the files its variations read
# (``_read_files``), both part of its identity; an entry from 12 carries neither.
# 14: each configuration carries the simulator streams its recording leaves out
# (``recording.ros2.left_out``); an entry from 13 has none, and its jobs would be refused.
# 15: a simulator whose container adds packages is asked in the campaign's built image; an
# entry from 14 asked it in the base image, and composed without a service it answers a
# campaign that is otherwise refused.
_CACHE_FORMAT_VERSION = 15


def _build_generate_cache_key(
    variation_file: str,
    vast_dir: str,
    scenario_file: str,
    run_files: list,
    analysis_files: list,
    configurations: list,
    tolerate_infeasible: bool = False,
    image_project: str | None = None,
    image_project_tag: str | None = None,
    image_pins: dict | None = None,
    built_images: dict | None = None,
) -> CacheKey:
    """Build a FileCache2 CacheKey covering every input that affects generate_scenario_variations.

    All ``add_file`` calls pass *base_dir=vast_dir* so that the key uses
    ``relpath(file, vast_dir)`` rather than basename, preventing collisions
    between different files that share the same name.
    """
    from robovast.common.execution import (  # pylint: disable=import-outside-toplevel
        default_image_project, default_image_tag)

    key = CacheKey()

    # Cache format version — bumped whenever the stored structure changes.
    key.add("cache_format_version", _CACHE_FORMAT_VERSION)

    # A cache entry composed with one tolerance policy must never satisfy a request
    # made with the other -- same file, different composition outcome.
    key.add("tolerate_infeasible", tolerate_infeasible)

    # Same reason: the composed data carries the *resolved* family image refs, so an entry
    # composed against one project must not satisfy a request for another. The key holds
    # the project and tag the refs are resolved with -- the campaign's own when it names
    # one, the environment's otherwise, exactly as resolve_family_image falls back -- so a
    # deployment moved to another project or tag composes afresh too, not only a campaign
    # that overrides them.
    key.add("image_project", image_project or default_image_project())
    key.add("image_project_tag", image_project_tag or default_image_tag())

    # .vast file itself
    key.add_file(variation_file, base_dir=vast_dir)

    # scenario .osc file
    if scenario_file and os.path.exists(scenario_file):
        key.add_file(scenario_file, base_dir=vast_dir)

    # files matched by execution.run_files globs
    for rel in run_files:
        abs_path = os.path.join(vast_dir, rel)
        if os.path.exists(abs_path):
            key.add_file(abs_path, base_dir=vast_dir)

    # analysis notebooks / scripts referenced in evaluation/results_processing
    for rel in analysis_files:
        abs_path = os.path.join(vast_dir, rel)
        if os.path.exists(abs_path):
            key.add_file(abs_path, base_dir=vast_dir)

    # files linked in each configuration block (map files, nav configs, etc.)
    for config_block in configurations:
        for rel in sorted(collect_paths_from_config(config_block, vast_dir)):
            abs_path = os.path.join(vast_dir, rel)
            if os.path.exists(abs_path):
                key.add_file(abs_path, base_dir=vast_dir)

    # Hash the source code of every variation plugin referenced in the .vast file.
    # This ensures a cache miss when plugin implementation changes, even if the
    # .vast file and input data files are untouched.
    all_variation_names = tuple(sorted({
        class_name
        for config_block in configurations
        for item in config_block.get('variations', [])
        if isinstance(item, dict)
        for class_name in item.keys()
    }))
    key.add("variation_entrypoints_hash", hash_variation_entrypoints(all_variation_names))

    # A replay's recorded digests (``image_pins``) replace the project in resolving `family:`
    # refs, so an entry composed from the project's tags must never satisfy a replay, and one
    # composed from one record's digests never another's. Added only for a replay, so a
    # fresh launch's key is what it is without them.
    if image_pins is not None:
        key.add("image_pins", json.dumps(dict(image_pins), sort_keys=True))

    # The simulator's queries run in the campaign's built image (:func:`set_built_images`), so
    # an entry composed against one build must never answer for another. By the ref a
    # container starts from, which changes exactly when the image does and is the same in a
    # preview and in the campaign started after it. Added only where a service registered its
    # images, so a CLI composition's key is what it is without them.
    if built_images is not None:
        key.add("built_images", json.dumps(
            {name: (found or {}).get("ref") or (found or {}).get("replayed_base")
             for name, found in built_images.items()},
            sort_keys=True))

    return key


def _file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _read_file_hashes(paths) -> dict:
    """``{absolute path: sha256}`` of *paths*, for an entry's ``read_files``."""
    return {path: _file_sha256(path) for path in sorted(set(paths))}


def _cached_entry_is_current(entry: dict, *, image_project=None,
                             image_project_tag=None) -> bool:
    """Whether what a cached composition read beyond its key is unchanged.

    The key is built before composing, from the ``.vast`` alone; which helper images run and
    which further files are read (a map's image, a world's parents) is known only after. The
    entry records both, and a hit is served only while each file hashes the same and each
    helper image resolves to the digest it ran.
    """
    from .variation.container_runner import \
        ContainerSpec  # pylint: disable=import-outside-toplevel
    for path, digest in (entry.get("read_files") or {}).items():
        if not os.path.isfile(path) or _file_sha256(path) != digest:
            logger.debug("cached composition read %s, which has changed", path)
            return False
    recorded = entry.get("aux_image_digests") or {}
    for name, image in sorted((entry.get("aux_container_images") or {}).items()):
        current = aux_image_digest(ContainerSpec(image=image), image_project=image_project,
                                   image_project_tag=image_project_tag,
                                   purpose="the composition cache")
        if recorded.get(name) != current:
            logger.debug("cached composition ran %s as %s, which is now %s",
                         image, recorded.get(name), current)
            return False
    return True


def _result_to_transport(result: dict) -> dict:
    """Serialize a composition ``result`` to a JSON-safe transport dict.

    This is the single serialization used by BOTH the on-disk cache and the
    isolated-compose IPC boundary, so a campaign composed in a subprocess is
    byte-for-byte identical to a cached one. Per-config ``_config_files`` /
    ``_config_transient_files`` ``(rel, path)`` tuples become tagged dicts (source
    files keep their absolute path; artifacts store the path relative to
    ``output_dir``); ephemeral fields (``_output_dir``, ``_transient_files``) are dropped.
    """
    transport = copy.deepcopy(result)
    transport["_transient_files"] = []
    transport.pop("_output_dir", None)
    for cfg in transport.get("configs", []):
        storable = []
        for rel, path in cfg.get("_config_files", []):
            if os.path.isabs(rel):
                raise ValueError(
                    f"_config_files entry has an absolute deploy path '{rel}' "
                    f"in config '{cfg.get('name')}'. "
                    "Variation plugins must use relative paths in _config_files.")
            if os.path.isabs(path):  # source file — stable project path
                storable.append({"rel": rel, "abs": path, "kind": "source"})
            else:  # artifact — relative to output_dir
                storable.append({"rel": rel, "rel_from_output": path, "kind": "artifact"})
        cfg["_config_files"] = storable
        cfg["_config_transient_files"] = [
            {"rel": rel, "rel_from_output": path}
            for rel, path in cfg.get("_config_transient_files", [])
        ]
    return convert_dataclasses_to_dict(transport)


def _result_from_transport(data: dict, output_dir) -> dict:
    """Reconstruct a composition result (in place) from a transport dict.

    Inverse of :func:`_result_to_transport`: tagged ``_config_files`` /
    ``_config_transient_files`` dicts become ``(rel, path)`` tuples again, and
    ``_output_dir`` is restored from the caller's *output_dir* so relative artifact
    paths resolve. Plugin-free — safe to run in the parent process.
    """
    for cfg in data.get("configs", []):
        rebuilt = []
        for entry in cfg.get("_config_files", []):
            rel = entry["rel"]
            if entry["kind"] == "source":
                rebuilt.append((rel, entry["abs"]))
            else:  # artifact — keep relative to output_dir
                rebuilt.append((rel, entry["rel_from_output"]))
        cfg["_config_files"] = rebuilt
        cfg["_config_transient_files"] = [
            (entry["rel"], entry["rel_from_output"])
            for entry in cfg.get("_config_transient_files", [])
        ]
    if output_dir is not None:
        data["_output_dir"] = os.path.abspath(output_dir)
    return data


def _compose_isolated(variation_file, output_dir, use_cache, progress_update_callback,
                      tolerate_infeasible=False, image_project=None,
                      image_project_tag=None, container_queries=True, should_stop=None,
                      image_pins=None):
    """Compose a ``plugins:``-declaring .vast in an isolated subprocess.

    The worker leads ``sys.path`` with the project's ``.robovast_plugins`` so the
    plugin's pinned dependencies (which may conflict with the service's — e.g. a
    forked rdflib) win in that fresh process and never touch the long-lived robovast
    process. Only ``campaign_data`` crosses back, as the cache-transport JSON;
    artifacts are written into the shared *output_dir* on disk. The worker's output
    (pip install progress, composition progress, and any plugin traceback) is
    streamed live and, on failure, surfaced in the raised error.

    *should_stop* ends the worker: composing a sweep installs the plugins and may drive
    auxiliary containers per configuration, which is the longest a campaign goes before
    its first run, and the parent is the only side that can reach the worker's group.
    """
    if output_dir is None:
        output_dir = tempfile.mkdtemp(prefix="robovast_isolated_compose_")
    output_dir = os.path.abspath(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    env = dict(os.environ)
    env[_ISOLATED_ENV] = "1"

    with tempfile.TemporaryDirectory(prefix="robovast_compose_job_") as jobdir:
        result_path = os.path.join(jobdir, "result.json")
        job_path = os.path.join(jobdir, "job.json")
        # A backend aux-container factory is a ContextVar and cannot cross into the
        # worker, so the worker borrows this one over a socket rather than rebuilding
        # it: see robovast.common.container_runner_proxy. Only when a factory is
        # actually active -- a local CLI run has none and the worker falls back to its
        # own ``docker``, which is the behaviour that was always there.
        runner_server = None
        if _container_runner_factory.get() is not None:
            from robovast.common.container_runner_proxy import (  # pylint: disable=import-outside-toplevel
                SOCKET_NAME, ContainerRunnerServer)
            runner_server = ContainerRunnerServer(
                _container_runner_factory.get(), os.path.join(jobdir, SOCKET_NAME))
            runner_server.start()
        with open(job_path, "w", encoding="utf-8") as f:
            json.dump({
                # Absent unless a backend runner is being served, so the worker knows
                # to install the proxy factory rather than looking for docker.
                "container_runner_socket": (
                    runner_server.socket_path if runner_server else None),
                "variation_file": os.path.abspath(variation_file),
                "output_dir": output_dir,
                "use_cache": bool(use_cache),
                "tolerate_infeasible": bool(tolerate_infeasible),
                # Crosses the boundary because the worker composes the run files too: a
                # flag that stopped here would be silently ignored for exactly the
                # campaigns that declare plugins.
                "container_queries": bool(container_queries),
                # In the job file, not the env: the worker composes for exactly this
                # campaign, and the parent process may be composing others against other
                # projects at the same time. An inherited env var would be whichever
                # campaign set it last.
                "image_project": image_project,
                "image_project_tag": image_project_tag,
                # A replay's recorded digests, for the same reason as the project above.
                "image_pins": image_pins,
                # The campaign's built images are a ContextVar like the factory, but plain
                # data, so they travel in the job rather than over a socket.
                "built_images": _built_images.get(),
                "result_path": result_path,
            }, f)

        cmd = [sys.executable, "-m", "robovast.common.compose_worker", job_path]
        output_lines: list = []
        try:
            # Merge stderr into stdout so a full pipe on either stream cannot deadlock;
            # the plugin traceback (stderr) is interleaved and captured for the error.
            def _echo(line):
                output_lines.append(line)
                print(line, flush=True)
                progress_update_callback(line)

            returncode = run_watching_stop(  # nosec B603 - fixed module, config-derived job file
                cmd, should_stop=should_stop, on_line=_echo,
                stopped_reason="stopped while composing the campaign's configurations",
                bufsize=1, env=env)
        finally:
            # After the worker is gone, and unconditionally: a worker that raised
            # mid-composition leaves runners open, and the parent is the only side left
            # to close them. Stopping before the process exits would strand a variation
            # mid-command.
            if runner_server is not None:
                runner_server.stop()

        if returncode != 0:
            tail = "\n".join(output_lines[-25:])
            raise RuntimeError(
                f"Isolated plugin composition failed (exit {returncode}):\n{tail}")

        try:
            with open(result_path, encoding="utf-8") as f:
                transport = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            tail = "\n".join(output_lines[-25:])
            raise RuntimeError(
                f"Isolated plugin composition produced no result ({e}):\n{tail}") from e

    return _result_from_transport(transport, output_dir)


def generate_scenario_variations(variation_file, progress_update_callback=None, variation_classes=None, output_dir=None, use_cache=True, isolate_plugins=True, tolerate_infeasible=False, image_project=None, image_project_tag=None, container_queries=True, should_stop=None, image_pins=None):
    """Generate all scenario variation configs from a .vast file.

    ``image_project`` / ``image_project_tag`` select which project the RoboVAST image
    family resolves from for *this* campaign (``None`` = the process environment's).
    They only affect ``family:`` refs; a container image the ``.vast`` states is
    untouched.

    ``image_pins`` is a replay's ``{container or role: digest}`` from the launch record it
    replays. Given, every ``family:`` ref in the containers resolves to its container's
    recorded digest and never to the project (see
    :func:`~robovast.common.execution.resolve_family_images_in_containers`), and the cache
    key includes it, so a replay never reuses a composition resolved from tags.

    ``tolerate_infeasible`` controls what happens when a variation raises
    :class:`~.variation.base_variation.VariationInfeasibleError` (a specific
    parameter draw cannot be realized, as opposed to a plugin bug) or
    :class:`~.variation.base_variation.VariationConfigError` (a plugin refuses the
    parameters it was handed): when ``False`` (the default — batch-mode campaigns and
    direct callers) it propagates and aborts composition, same as any other exception;
    when ``True`` (search-mode composition, via
    :class:`~robovast.search.compose.Compose`) the affected top-level config block is
    dropped and composition continues with the rest. Every other exception always
    propagates regardless of this flag.

    Both classes and nothing wider: they are the two ways a *draw* can turn out
    unrunnable, and a search that ends on one has spent every batch before it for
    nothing. A campaign in which they are the rule rather than the exception is a
    different problem, and the controller stops it — see
    :meth:`~robovast.execution.controller.CampaignController._search_loop`.

    Caching is active for all flows when ``use_cache=True``.  Two cache
    entries are stored under ``<vast_dir>/.cache/``:

    * ``config_generation_{key}.json`` — config metadata.  Per-config
      ``_config_files`` entries are stored with kind ("source" / "artifact").
    * ``config_generation_artifacts_{key}.tar.gz`` — the entire output_dir
      archived as a tarball (created whenever output_dir has contents).

    On a cache hit the metadata JSON is returned immediately and, when an
    ``output_dir`` was provided, the artifact tarball is extracted there so
    that ``_config_files`` absolute paths are valid.

    When the .vast declares external variation-plugin packages (``plugins:``) and
    ``isolate_plugins`` is true (the default), the composition runs in an isolated
    subprocess (:func:`_compose_isolated`) so the plugin and its pinned dependencies
    are imported there — never in this long-lived process — and cannot clash with
    robovast's own. Only ``campaign_data`` crosses back, and it is returned exactly as
    the in-process path returns it: **a bare dict, on every path**. A ``(campaign_data, {})``
    tuple here only is unpacked by no caller — so every ``.vast`` declaring ``plugins:``
    composes fine and then dies on ``campaign_data["vast"] = ...`` in
    :mod:`robovast.search.compose` with "'tuple' object does not support item assignment".
    Pass ``isolate_plugins=False`` to compose in-process when a caller needs
    live variation GUI classes. A warm cache hit returns without forking. Built-in-only
    vasts (no ``plugins:``) always compose in-process.

    ``container_queries`` answers what only the simulator's own image can answer -- which
    files a world made of several actually needs. True (the default) is every caller that
    composes a campaign to RUN it, and the query's failure propagates, because a world
    staged without the parent it extends is a run that dies after the image pull. False is
    for composing a REPORT of what the file expands to: the count of configurations, which
    those files do not affect. It is how a caller keeps the half that needs no container
    when the exec path is unavailable -- and what it costs is that the run files are not
    enumerated, so the result must never be staged and the caller must say the query went
    unanswered rather than let silence read as a pass.
    """
    if not progress_update_callback:
        progress_update_callback = logger.debug
    progress_update_callback("Start generating configs.")

    _maybe_disable_ssl_verification()

    # Every path this function derives (`vast`, `scenario_file`, run/config files) hangs off this one,
    # and they outlive the call: they are cached under a key that is already abspath-normalized, and
    # written into the campaign's configurations.yaml. Left relative, a cache entry written by a
    # caller in one directory is replayed by a caller in another -- so a `vast` CLI run from the
    # repo root hands the service a project-relative `scenario.osc` to resolve again.
    variation_file = os.path.abspath(variation_file)

    parameters = load_config(variation_file)

    # A command the simulator backend starts a container with is the backend's alone: the run
    # takes it from the backend for each job, so a campaign that sets one is refused here, before
    # a generator, a variation or a backend query starts a container for it.
    from robovast.common.simulators import (  # pylint: disable=import-outside-toplevel
        refuse_keys_the_backend_starts_with)
    refuse_keys_the_backend_starts_with(parameters.get('execution', {}) or {},
                                        base_dir=os.path.dirname(variation_file))

    # Get scenario file from configuration section
    configurations = parameters.get('configuration', [])

    vast_dir = os.path.abspath(os.path.dirname(variation_file))

    # Derived campaign inputs, BEFORE run_files are collected (see
    # robovast.common.input_generation). Ordering is the whole point: a glob covering a
    # generator's output dir must not see a half-built tree, and the generated bytes must
    # reach hash_run_files -- so a campaign run against a changed world gets a different
    # config identifier instead of silently reusing the old one. Skipped in the isolated
    # compose subprocess: the parent already produced the files, and expanding them into
    # run_files needs no plugin import.
    generated_records = []
    if os.environ.get(_ISOLATED_ENV) != "1":
        generated_records = run_input_generators(
            vast_dir,
            parameters.get("execution", {}).get("generate") or [],
            progress_update_callback,
            container_runner_factory=_container_runner_factory.get(),
            use_cache=use_cache,
            container_queries=container_queries,
        )

    run_files = []
    # Get run_files patterns from config
    run_files_patterns = parameters.get("execution", {}).get("run_files", [])
    if run_files_patterns:
        additional_run_files = collect_filtered_files(run_files_patterns, os.path.dirname(variation_file))
        progress_update_callback(f"Loaded {len(run_files_patterns)} run_files patterns (found {len(additional_run_files)} files).")
        for pattern in run_files_patterns:
            if not collect_filtered_files([pattern], os.path.dirname(variation_file)):
                logger.warning(
                    "execution.run_files pattern '%s' did not match any files. "
                    "Check the pattern or whether the files exist.",
                    pattern,
                )
        run_files.extend(additional_run_files)

    # A file the `sut:` channel addresses is staged as a REWRITTEN copy, per configuration.
    # Staging the original beside it would put two copies in the container, and the one the
    # stack read would decide whether the campaign varied anything -- silently, since a run
    # against unvaried configuration succeeds and reports normally.
    #
    # Excluded here rather than refused in the `.vast`, because run_files are patterns: a
    # campaign writes `files/*.yaml` to stage its map, and a source caught by that glob is
    # not an author error to correct. Removing it leaves exactly one copy, and an `.osc`
    # still naming the old path fails loudly on a missing file instead of quietly reading
    # the wrong one. The content still reaches the configuration identity -- see
    # `sut_source_paths` in common/execution.py, which hashes it separately for this reason.
    from robovast.common.sut_channel import (  # pylint: disable=import-outside-toplevel
        source_paths as _sut_source_paths)
    owned_by_sut = set(_sut_source_paths(parameters.get("execution", {}) or {}, vast_dir))
    if owned_by_sut:
        dropped = [f for f in run_files if f in owned_by_sut]
        if dropped:
            logger.info("staged as sut: config sources instead of run_files: %s",
                        ", ".join(sorted(dropped)))
        run_files = [f for f in run_files if f not in owned_by_sut]

    # Generated outputs join run_files, so everything downstream -- the config-identity
    # hash, the copy into <campaign>/_config/, the /config/<path> bind mount into the run
    # -- treats them exactly like hand-written inputs, with no second code path. In the
    # isolated subprocess this re-derives them from `out` on disk without loading any
    # generator (generated_records is empty there).
    for rel in _generated_run_files(vast_dir, parameters, generated_records,
                                    container_queries=container_queries):
        if rel not in run_files:
            run_files.append(rel)

    # And what the simulator backend says has to travel -- typically a world declared as a
    # path rather than a package ref. Also run_files, for the same reason generated
    # outputs are: the file has to be MOUNTED at /config/<path> for the simulator to open
    # it, archived into <campaign>/_config/ for the run view to rebuild geometry from, and
    # hashed into the config identity because a changed world is a changed experiment.
    # `_input_files` does only the middle one, so it is the wrong list.
    #
    # Declared by the backend rather than written by the campaign: a `.vast` naming its
    # world under `config:` and then again under `run_files:` states one fact twice, and
    # the failure when the second is forgotten is remote from the cause -- the simulator
    # cannot open a path that was never mounted.
    #
    # This is the CAMPAIGN DEFAULT only. A world belongs to a *configuration*, so the ones
    # configurations actually resolve to are collected after the variation loop, by
    # `_resolve_config_sim_blocks`. The default is still staged here because it is what the
    # `.vast` declares and therefore what the composition cache key must cover; a campaign
    # whose every configuration replaces it simply carries one file it never opens.
    for rel in _backend_run_files(vast_dir, parameters, container_queries=container_queries):
        if rel not in run_files:
            run_files.append(rel)

    # And the campaign's own plugin modules -- a variation's `<path>.py:<Class>`, a search
    # strategy, an extractor, a generator. Run files for the same three reasons as a world
    # file: mounted, archived into <campaign>/_config/ so a retrigger can reconstruct a
    # runnable project, and hashed into the config identity because the source that decides
    # which configurations exist is part of what the experiment IS.
    for rel in _plugin_run_files(vast_dir, parameters):
        if rel not in run_files:
            run_files.append(rel)

    # Get scenario_file from execution section (resolved early for cache key)
    execution_scenario_file_name = parameters.get('execution', {}).get('scenario_file')

    # Validate scenario_file path
    if execution_scenario_file_name:
        _validate_relative_path(execution_scenario_file_name, "execution.scenario_file")

    scenario_file = os.path.join(os.path.dirname(variation_file), execution_scenario_file_name) if execution_scenario_file_name else None

    if scenario_file is None:
        raise ValueError("No scenario_file specified in execution section of the variation file. Please add 'scenario_file' to the execution section.")

    # Checked here, at the first point the path is known, rather than where it is first
    # *read*: the cache key skips a non-existent scenario file, so an unchecked typo
    # surfaced deep in campaign staging as a bare copy error naming only the path.
    if not os.path.isfile(scenario_file):
        raise missing_input_error([
            ("execution.scenario_file", execution_scenario_file_name, scenario_file)])

    # Collect analysis notebook files (resolved early for cache key)
    analysis_files = _collect_analysis_input_files(parameters, base_dir=os.path.dirname(variation_file))
    for af in analysis_files:
        _validate_relative_path(af, "analysis file")

    # Whether this composition must run in an isolated subprocess: the .vast declares
    # external variation-plugin packages (``plugins:``), the caller allows isolation
    # (the interactive GUI editor opts out to keep live GUI classes), variation
    # classes were not pre-supplied, and we are not already inside the isolated
    # worker. When true, the plugin is imported only in that subprocess — never in
    # this (long-lived) process — so its pinned dependencies cannot clash with ours.
    # The flag also gates the cache-hit GUI rebuild below, which would import the
    # plugin in-process.
    should_isolate = (
        bool(parameters.get("plugins"))
        and isolate_plugins
        and variation_classes is None
        and os.environ.get(_ISOLATED_ENV) != "1"
    )

    # --- Cache check ---
    # Cache is active for all flows when use_cache=True and variation_classes is None.
    # Two cache entries share the same key:
    #   config_generation_{key}.json      – config metadata
    #   config_generation_artifacts_{key}.tar.gz – artifact files written to output_dir
    #     by variation plugins (only created/restored when non-empty _config_files exist)
    _cache_enabled = use_cache and variation_classes is None
    if _cache_enabled:
        _cache_meta = FileCache2(vast_dir, "config_generation_", suffix=".json")
        _cache_artifacts = FileCache2(vast_dir, "config_generation_artifacts_", suffix=".tar.gz")
        _cache_key = _build_generate_cache_key(
            variation_file=os.path.abspath(variation_file),
            vast_dir=vast_dir,
            scenario_file=scenario_file,
            run_files=run_files,
            analysis_files=analysis_files,
            configurations=configurations,
            tolerate_infeasible=tolerate_infeasible,
            image_project=image_project,
            image_project_tag=image_project_tag,
            image_pins=image_pins,
            built_images=_built_images.get(),
        )
        _cached = _cache_meta.get_json(_cache_key)
        # Checking a hit fixes the helper images it names, as a started helper's would be.
        if _cached is not None and _cached_entry_is_current(
                _cached, image_project=image_project, image_project_tag=image_project_tag):
            logger.debug("Cache HIT for generate_scenario_variations (%s)", variation_file)
            # Restore the whole output_dir from the tarball when the caller wants it.
            if output_dir is not None:
                _tar_path = _cache_artifacts.get(_cache_key, content=False)
                if _tar_path is not None:
                    os.makedirs(output_dir, exist_ok=True)
                    with tarfile.open(_tar_path, "r:gz") as tar:
                        tar.extractall(output_dir)  # nosec – trusted local cache
                    logger.debug("Restored output_dir from cache tar to %s", output_dir)
            # Reconstruct _config_files/_config_transient_files as (rel, path) tuples
            # and expose _output_dir — the same transform the isolated boundary uses,
            # so cached and freshly-composed results are structurally identical.
            _cached = _result_from_transport(_cached, output_dir)
            progress_update_callback("Loaded configurations from cache (no changes detected).")
            return _cached
        logger.debug("Cache MISS for generate_scenario_variations (%s)", variation_file)
    else:
        _cache_meta = None
        _cache_artifacts = None
        _cache_key = None

    # Cache miss for a plugin campaign: compose in an isolated subprocess so the
    # plugin (and its pinned deps) are imported there, never in this process. The
    # worker writes artifacts into the shared output_dir and returns campaign_data;
    # GUI classes are skipped (headless callers discard them). The worker itself
    # writes the cache, so the next build hits the fast path above without forking.
    if should_isolate:
        isolated = _compose_isolated(variation_file, output_dir, use_cache,
                                     progress_update_callback, tolerate_infeasible,
                                     image_project=image_project,
                                     image_project_tag=image_project_tag,
                                     container_queries=container_queries,
                                     should_stop=should_stop, image_pins=image_pins)
        # The worker's helpers were started, or its hit checked, through this process's
        # factory, which fixes their images.
        return isolated

    # About to compose (cache miss, or caching disabled). Ensure any variation-plugin
    # packages the .vast declares in ``plugins:`` are installed into the workspace's
    # ``.robovast_plugins/`` dir and on ``sys.path`` before resolving variation types
    # from entry points. Idempotent: where the dir was staged with the project this
    # only adjusts ``sys.path``. Skipped when the caller supplies
    # precomputed ``variation_classes``. In the isolated worker this is where the
    # plugin actually gets installed/imported (``_ISOLATED_ENV`` is set, so we reach
    # here rather than re-forking).
    if variation_classes is None:
        ensure_workspace_plugins(vast_dir, parameters.get("plugins"))

    configs = []
    campaign_input_files = []
    campaign_transient_files = []
    config_transient_files = []
    #: Auxiliary containers a variation needed while composing, by container name.
    aux_containers = set()
    #: The image of every auxiliary container this composition started -- a variation's and a
    #: configuration's world query -- by container name. See ``aux_container_images`` below.
    aux_images = {}
    #: The digest each of those ran, by container name.
    aux_digests = {}
    #: Source files variations read that the cache key did not cover.
    read_files = []
    key_run_files = set(run_files)

    if output_dir is None:
        temp_path = tempfile.TemporaryDirectory(prefix="robovast_variation_")
        output_dir = temp_path.name

    # Get scenario parameters once (same for all configurations)
    scenario_param_dict = get_scenario_parameters(scenario_file)
    existing_scenario_parameters = next(iter(scenario_param_dict.values())) if scenario_param_dict else []

    campaign_input_files.extend(analysis_files)

    def _steps(block):
        # The same reading of `variations` as _get_variation_classes: anything but a list is none.
        listed = block.get('variations')
        return len(listed) if isinstance(listed, list) else 0

    steps_total = sum(_steps(c) for c in configurations)
    steps_done = 0
    if steps_total:
        progress_update_callback(_STEP_LINE.format(done=0, total=steps_total))

    for config in configurations:
        block_end = steps_done + _steps(config)
        block_read_files = []
        if variation_classes is None:
            # Read variation classes from the variation file
            variation_classes_and_parameters = _get_variation_classes(config, vast_dir)
        else:
            raise NotImplementedError("Passing variation_classes is not implemented yet")

        # Initialize config dict with scenario parameters if they exist
        config_dict = {}

        scenario_parameters = channel(config, SCENARIO)
        if scenario_parameters:
            config_dict.update(scenario_parameters)

            # Validate that all specified parameters exist in the scenario
            if existing_scenario_parameters:
                # Extract parameter names from the scenario (each entry has a 'name' field)
                valid_param_names = [p.get('name') for p in existing_scenario_parameters if isinstance(p, dict) and 'name' in p]

                # Check each parameter in config_dict
                invalid_params = [p for p in config_dict if p not in valid_param_names]
                if invalid_params:
                    raise ValueError(
                        f"Invalid parameters in scenario '{config['name']}': {invalid_params}. "
                        f"Valid parameters are: {valid_param_names}"
                    )

        _check_declared_contracts(
            config, [(cls, params) for cls, params, _ref in variation_classes_and_parameters],
            existing_scenario_parameters, parameters, vast_dir)

        current_configs = [{
            'name': config['name'],
            'config': config_dict}]

        for variation_class, variation_parameters, variation_ref in variation_classes_and_parameters:
            started_at = datetime.now(timezone.utc).isoformat()
            t0 = time.monotonic()
            # Auxiliary container: if the plugin declares one, the active backend (an aux
            # pod in a campaign, ``docker run`` on a development machine) provides a runner.
            container_spec = variation_class.get_required_container(variation_parameters)
            container_runner = _make_container_runner(
                container_spec, purpose=f"variation {variation_class.__name__}")
            if container_spec is not None:
                # Recorded where a runner was actually built, so what is reported is what
                # ran rather than what a caller predicted it would need. A composition that
                # cost a helper image should be able to say so.
                aux_containers.add(container_spec.container_name())
                aux_images[container_spec.container_name()] = container_spec.image
            try:
                (result, var_input_files, var_campaign_transient, var_config_transient,
                 var_read_files) = execute_variation(os.path.dirname(variation_file), current_configs, variation_class,
                                                                                                          variation_parameters, progress_update_callback, scenario_file, output_dir,
                                                                                                          container_runner=container_runner)
            except (VariationInfeasibleError, VariationConfigError, VariationFailed) as exc:
                # Name the config block and the .vast line here -- neither execute_variation
                # nor the plugin knows either, and they are exactly what a reader needs to
                # act on the message (which config, which line, not just which plugin/why),
                # whether this propagates (batch mode) or is only logged before the config
                # is dropped (search).
                #
                # All three classes, and the type is preserved: a draw a plugin refuses and
                # a draw no arrangement realizes are equally unrunnable, so a search skips
                # both -- while a batch, which tolerates neither, still gets the message
                # that fits its case. A plugin that broke is never skipped.
                line = variation_line(variation_file, config['name'], variation_ref)
                where = f"{os.path.basename(variation_file)}:{line}: " if line else ""
                named = f"{where}config '{config['name']}': {exc}"
                if isinstance(exc, VariationFailed):
                    raise VariationFailed(named) from exc
                named_exc = type(exc)(named, config_name=config['name'])
                if not tolerate_infeasible:
                    raise named_exc from exc
                # This parameter draw cannot be realized (e.g. ObstacleVariation lost its
                # placement budget) -- drop just this one config rather than aborting every
                # other config in the batch. Only opted into by search composition
                # (Compose.compose), where a bad draw is an expected, probabilistic outcome
                # rather than a sweep-design error.
                progress_update_callback(f"Variation pipeline stopped at {variation_class.__name__} - {named_exc}")
                current_configs = []
                break
            else:
                if container_spec is not None:
                    aux_digests[container_spec.container_name()] = aux_image_digest(
                        container_spec, container_runner)
            finally:
                if container_runner is not None:
                    container_runner.close()
            duration = round(time.monotonic() - t0, 3)

            read_files.extend(var_read_files)
            block_read_files.extend(var_read_files)

            # Validate and collect variation input files
            for vf in var_input_files:
                _validate_relative_path(vf, f"variation {variation_class.__name__} input file")
            campaign_input_files.extend(var_input_files)

            # Collect transient files from this variation step
            campaign_transient_files.extend(var_campaign_transient)
            config_transient_files.extend(var_config_transient)

            if result is None or len(result) == 0:
                # If a variation step fails or produces no results, stop the pipeline
                progress_update_callback(f"Variation pipeline stopped at {variation_class.__name__} - no configs to process")
                current_configs = []
                break
            else:
                logger.debug(f"Variation result after {variation_class.__name__}: \n{pformat(result)}")

            # Record variation execution data on each resulting config
            variation_entry = {
                "name": variation_class.__name__,
                "started_at": started_at,
                "duration": duration,
            }
            for c in result:
                if "_variations" not in c:
                    c["_variations"] = []
                entry = dict(variation_entry)
                # Let variation plugins add extra fields to the _variations entry
                extras = c.pop("_variation_entry_extras", None)
                if extras and isinstance(extras, dict):
                    entry.update(extras)
                c["_variations"].append(entry)

            current_configs = result
            steps_done += 1
            progress_update_callback(_STEP_LINE.format(done=steps_done, total=steps_total))

        if steps_done < block_end:
            # The pipeline stopped early, so this block's remaining variations will not run.
            steps_done = block_end
            progress_update_callback(_STEP_LINE.format(done=steps_done, total=steps_total))

        # A file under output_dir was generated, and what generated it is keyed already.
        block_read_files = sorted({
            p for p in block_read_files
            if not os.path.abspath(p).startswith(os.path.abspath(output_dir) + os.sep)})
        for c in current_configs:
            c["_config_name"] = config.get("name")
            c["_config_block"] = config
            # Hashed into the configuration's identity (compute_config_identifier).
            c["_read_files"] = block_read_files

        configs.extend(current_configs)

    # Resolve how the system under test is configured in each cell, and write the files
    # that implies. Before the normalisation below, so those files are treated exactly like
    # any other artifact a variation produced.
    _resolve_config_sut_blocks(configs, parameters, vast_dir, output_dir)

    # Every per-configuration file now exists, from both producers, and none has been
    # normalised yet -- the one point where the whole set can be checked against the names
    # the run owns.
    _check_config_file_paths(configs, scenario_file)

    # Normalize _config_files and _config_transient_files: convert artifact absolute
    # paths (those inside output_dir) to paths relative to output_dir.  This makes
    # cached and non-cached results structurally identical, and lets execution.py
    # resolve paths via campaign_data["_output_dir"] instead of relying on
    # whichever absolute path happened to be used during generation.
    _abs_output = os.path.abspath(output_dir)
    _norm_prefix = _abs_output + os.sep
    for cfg in configs:
        for field in ("_config_files", "_config_transient_files"):
            entries = cfg.get(field)
            if not entries:
                continue
            normalized = []
            for rel, path in entries:
                abs_path = os.path.abspath(path)
                if abs_path.startswith(_norm_prefix):
                    path = os.path.relpath(abs_path, _abs_output)
                else:
                    # Source file – keep absolute for portability
                    path = abs_path
                normalized.append((rel, path))
            cfg[field] = normalized

    # Resolve each configuration's simulator settings, now that the configurations exist,
    # and stage the union of the worlds they name. `run_files` is still being built at this
    # point, so the additions travel with the campaign and are hashed into every
    # configuration's identity exactly as the campaign-level world already was.
    _resolve_config_sim_blocks(configs, parameters, vast_dir, run_files,
                               existing_scenario_parameters,
                               image_project=image_project,
                               image_project_tag=image_project_tag,
                               container_queries=container_queries,
                               aux_images=aux_images, aux_digests=aux_digests)

    # Extract execution parameters from execution section
    #
    # A simulator backend's contributions are merged in *here*, once, so everything
    # downstream -- the container plan, the image builds, the run environment -- reads
    # one already-complete picture instead of each re-asking the backend and risking a
    # different answer. The campaign wins; a backend fills in what was left out, except the
    # command it starts a container with (refused at the top of this function).
    from robovast.common.simulators import apply_backend  # pylint: disable=import-outside-toplevel
    execution_section = apply_backend(parameters.get('execution', {}) or {},
                                      base_dir=os.path.dirname(variation_file))
    # And immediately resolve the ``family:`` refs a backend (or the default) contributed,
    # so the campaign data carries concrete images from here on. The project/tag arrive as
    # arguments rather than being read from the environment here: this runs in the
    # service's campaign worker thread, and for a ``plugins:``-declaring config in a
    # subprocess of it, while the service composes campaigns for several projects at once.
    from robovast.common.execution import \
        resolve_family_images_in_containers  # pylint: disable=import-outside-toplevel
    from robovast.common.config import DEFAULT_SHM_SIZE  # pylint: disable=import-outside-toplevel
    resolve_family_images_in_containers(execution_section.get('containers'),
                                        project=image_project, tag=image_project_tag,
                                        pins=image_pins)
    execution_params = {
        # A COPY minus what composition consumes itself -- deliberately not a whitelist.
        # The backend reads this dict and nothing else, so a key missing here is a key the
        # run behaves as if nobody had declared: silently, and indistinguishably from a
        # typo. Listing what to carry made that the default failure, and four fields lived
        # outside the list for their whole lives -- declared, documented, validated, and
        # never delivered. Copying inverts the mistake into a harmless one: an extra key
        # nobody reads, instead of a missing key nobody notices.
        **{key: value for key, value in execution_section.items()
           if key not in COMPOSITION_ONLY_EXECUTION_KEYS},
        # `runs` is what the campaign's size is reported in (validate, `config info`,
        # preview_configurations all read it here). Without it every campaign reports one run per
        # configuration -- a 25-trial sweep looks like 5 -- right where an agent decides whether
        # it can afford to start.
        "runs": execution_section.get('runs', 1),
        # Defaulted here as well as on the model, because the two are reached by different
        # routes: `load_config` validates against the model and then hands composition the
        # RAW yaml, so a model default cannot arrive here on its own. Same constant, so the
        # size a campaign is recorded with is the size its pods are given.
        "shm_size": execution_section.get('shm_size') or DEFAULT_SHM_SIZE,
    }

    # Build result dictionary
    result = {
        "vast": variation_file,
        "scenario_file": scenario_file,
        "configs": configs,
        "_run_files": run_files,
        # How the derived inputs were made: generator, params, the files it read with
        # their hashes, what it wrote. Dumped into <campaign>/_transient/configurations.yaml,
        # so a campaign records the provenance of inputs it did not author.
        "_generated": generated_records,
        # Deduplicated, and minus anything already carried as a run file. One file is
        # legitimately named twice -- a metrics plugin under `search.postprocessing` and
        # again under `results_processing.postprocessing`, a BT xml as a param of both --
        # and staging copies each entry in turn, so a duplicate is a repeated copy and a
        # repeated line in the campaign's own record of what it carried.
        "_input_files": list(dict.fromkeys(
            f for f in campaign_input_files if f not in run_files)),
        "_transient_files": campaign_transient_files,
        # Not underscore-prefixed, so it crosses the isolated-compose boundary and the
        # on-disk cache untouched -- and a cache hit reports it just as truly, since which
        # helper images a sweep needs is a property of the .vast and not of this run.
        "aux_containers": sorted(aux_containers),
        # Every helper this composition started, with the image it named and the digest it
        # ran, for the same two crossings. A hit is served only while each still resolves to
        # that digest (:func:`_cached_entry_is_current`).
        "aux_container_images": dict(sorted(aux_images.items())),
        "aux_image_digests": dict(sorted(aux_digests.items())),
        # What the cache key could not name before composing: files a variation read (a map's
        # image) and the worlds configurations resolved to, both checked on a hit. A file
        # under output_dir was generated, and what generated it is keyed already.
        "read_files": _read_file_hashes(
            [p for p in read_files
             if not os.path.abspath(p).startswith(os.path.abspath(output_dir) + os.sep)]
            + [os.path.join(vast_dir, rel) for rel in run_files
               if rel not in key_run_files and os.path.isfile(os.path.join(vast_dir, rel))]),
        "_output_dir": os.path.abspath(output_dir),
        "execution": execution_params,
        "created_at": datetime.now().isoformat()
    }

    # Add metadata if it exists
    metadata = parameters.get('metadata')
    if metadata:
        result["metadata"] = metadata

    # --- Store result in cache ---
    if _cache_meta is not None and _cache_key is not None:
        try:
            # Same JSON-safe transform the isolated-compose boundary uses (tuples →
            # tagged dicts, ephemeral fields stripped), so a cached campaign matches a
            # subprocess-composed one byte-for-byte.
            _cache_meta.set_json(_cache_key, _result_to_transport(result))
            logger.debug("Stored generate_scenario_variations metadata in cache")

            # Archive the entire output_dir as a single tarball.
            # On cache hit the whole folder is extracted, no per-file bookkeeping needed.
            if output_dir and os.path.isdir(output_dir):
                tar_path = _cache_artifacts.get_path(_cache_key)
                with tarfile.open(tar_path, "w:gz") as tar:
                    tar.add(output_dir, arcname="")
                _cache_artifacts.set_from_path(_cache_key)
                logger.debug("Stored output_dir tarball in cache: %s", tar_path)

        except Exception as e:  # pylint: disable=broad-except
            logger.warning("Failed to cache generate_scenario_variations result: %s", e)

    return result
