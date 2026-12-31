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

"""The unified campaign controller.

One controller drives **both** batch and search through one
:class:`~robovast.execution.backends.ExecutionBackend`, producing a single
uniform layout (``<results>/<CAMPAIGN_ID>/<config>/<run>/``) plus a live
``campaign.db`` for every run:

* **batch mode** (no ``search:`` block) — a strategy-less campaign with exactly
  one *batch* of the enumerated configurations.
* **search mode** — the strategy proposes batches; each batch is composed,
  executed, scored (Extractor) and fed back via ``tell``.

A campaign runs one or more *batches*; the batch is a logical grouping recorded
in the store, not a directory level, so batch and search share the flat layout.

**Where this runs:** always *in the driving process*, against the backend for
that deployment — the ``robovast-service`` with a ``KubernetesBackend`` (one
worker thread per campaign). This module is a **library**, not an entrypoint:
there is no per-campaign controller pod, in-pod ``main()`` or control server, so
cluster and local share the same driver-hosting shape.
"""

import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from robovast.client.logging_config import add_campaign_log_handler, remove_campaign_log_handler
from robovast.common.campaign_data import (aggregate_run_status, invalid_runs,
                                           list_run_dirs, read_config_channels,
                                           read_container_failures,
                                           read_execution_metadata, read_run_outcomes)
from robovast.common.config import declared_job_seconds
from robovast.common.store import STORE_FILENAME, CampaignStore
from robovast.execution.jobs import declared_runs_per_job
from robovast.search.extractor import NoSampleError

from .backends import (CampaignConfigError, CampaignStopped, ExecutionBackend, RunOptions,
                       ShareStopped)
from .control_server import STOP_RUNS, Phase, failure_detail, is_terminal, stop_checker
from .notify import Notifier

# Use the qualified name rather than __name__ so this module's records always
# propagate to the "robovast" logger that add_campaign_log_handler attaches
# controller.log to — otherwise the controller's own lines (banners, progress)
# would be dropped from the file while still reaching stderr.
logger = logging.getLogger("robovast.execution.controller")

# Composition progress is routed here (a child of "robovast", so it propagates to
# the variation.log handler) instead of the module logger's DEBUG default, so the
# variation phase's narrative — and the isolated-plugin subprocess output it
# forwards — is captured into _execution/variation.log at INFO.
variation_logger = logging.getLogger("robovast.variation")

_BAR = "=" * 60

#: Serialises id minting and remembers the last id handed out, so back-to-back
#: launches of the *same* campaign name never collide (see ``campaign_id_for``).
_campaign_id_lock = threading.Lock()
_LAST_CAMPAIGN_ID: str | None = None

#: A Kubernetes label value is capped at 63 characters, and a campaign's id is carried
#: as one on every Job, pod and Secret it owns (``_label_safe_campaign``). Refused HERE,
#: at mint time -- before any pod or Job exists -- rather than left to surface as an API
#: rejection once a campaign has already been accepted and started.
_MAX_CAMPAIGN_ID_LEN = 63


def _sanitise_campaign_name(name: str) -> str:
    """Bucket/dir-safe slug for a user-supplied campaign name.

    Storage bucket names disallow underscores and other punctuation, so an
    override coming from a human (UI field, ``--campaign-name``, MCP arg) is
    normalised to ``[A-Za-z0-9-]`` and collapsed — keeping local and cluster ids
    identical. Falls back to ``campaign`` if nothing usable remains.
    """
    slug = re.sub(r"[^A-Za-z0-9-]+", "-", name).strip("-")
    return slug or "campaign"


def campaign_id_for(campaign_config, name_override: str | None = None) -> str:
    """``<name>-<timestamp>`` — the campaign directory id (both modes).

    ``name`` is ``name_override`` when a caller supplies one (the UI/CLI/MCP
    "campaign name" knob), otherwise ``metadata.name``. Underscores in the
    latter are normalised to hyphens so a local campaign id matches the
    cluster's: storage bucket names disallow underscores, so the cluster
    sanitises the name to hyphens — doing it here keeps both identical. A
    human-supplied override goes through the stricter ``_sanitise_campaign_name``.
    """
    global _LAST_CAMPAIGN_ID  # pylint: disable=global-statement  (one counter per process)
    if name_override and name_override.strip():
        name = _sanitise_campaign_name(name_override)
    else:
        name = (campaign_config.metadata or {}).get("name", "campaign").replace("_", "-")
    # Hundredths of a second so two launches within the same second get distinct
    # ids (``is_campaign_dir`` accepts 6-8 trailing digits, and HHMMSS + 2 fills
    # them). That resolution alone is still only 10 ms, so a control plane firing
    # campaigns back-to-back can land two in the same tick; hold a lock and, on an
    # exact repeat, wait out the tick — guaranteeing distinct ids (hence distinct
    # campaign directories) without ever exceeding the 8-digit suffix.
    with _campaign_id_lock:
        while True:
            now = datetime.now()
            cid = f"{name}-{now.strftime('%Y-%m-%d-%H%M%S')}{now.microsecond // 10000:02d}"
            if len(cid) > _MAX_CAMPAIGN_ID_LEN:
                # The timestamp suffix's length is fixed, so this is deterministic in
                # `name` alone -- refused on the first iteration, not discovered by
                # spinning the collision loop.
                budget = _MAX_CAMPAIGN_ID_LEN - (len(cid) - len(name))
                raise CampaignConfigError(
                    f"Campaign id {cid!r} is {len(cid)} characters, past the "
                    f"{_MAX_CAMPAIGN_ID_LEN}-character limit the cluster's storage "
                    f"backend puts on a bucket name. The timestamp suffix is fixed, so "
                    f"the campaign name/slug {name!r} ({len(name)} chars) is what has to "
                    f"shorten -- to {budget} characters or fewer.")
            if cid != _LAST_CAMPAIGN_ID:
                _LAST_CAMPAIGN_ID = cid
                return cid
            time.sleep(0.005)


#: Batches in a row that may measure nothing before a search is stopped. Two, not one:
#: a search space that is mostly (but not entirely) unrealizable produces a batch where
#: every draw fails by chance -- at eight draws a batch and two thirds of the space
#: infeasible that is one batch in twenty-five -- and ending such a campaign on the first
#: one would stop a search that was working. Two running is not luck; it is a campaign
#: that cannot produce, and every batch after it costs composition and yields nothing.
EMPTY_BATCH_LIMIT = 2


def _stage_summary(stage, outcome, answer, region, rule=None, reason=None) -> dict:
    """What a search's report says of one of its stages."""
    out = {"name": stage.name, "over": list(stage.over), "outcome": outcome}
    if answer and "values" in answer:
        out["answer"] = answer
    if region and "box" in region:
        out["region"] = region
    if rule:
        out.update({"rule": rule, "reason": reason})
    return out


def _empty_batch_reason(unrunnable: dict) -> str:
    """Why a batch scored nothing, phrased for whoever has to fix it.

    The two counts answer different questions, so a stop that lumped them together would
    send a reader to the wrong file: nothing COMPOSED means the draws cannot be turned
    into configs (the search space against what the variation plugins accept), while
    nothing MEASURED means they ran and produced no result (the scenario, the stack, the
    extractor).
    """
    composition_failed = unrunnable.get("composition_failed", 0)
    no_sample = unrunnable.get("no_sample", 0)
    if composition_failed and not no_sample:
        return ("no parameter set could be composed -- check the search_space bounds "
                "against what the variation plugins accept")
    if no_sample and not composition_failed:
        return ("every parameter set ran and produced no measurable sample -- check the "
                "scenario and the extractor")
    return ("no parameter set produced a result: "
            f"{composition_failed} could not be composed, {no_sample} produced no sample")


class CampaignController:
    """Drives a campaign (batch or search) to completion over one backend."""

    def __init__(self, *, campaign_id, results_dir, runs, backend: ExecutionBackend,
                 options: RunOptions, store: CampaignStore, campaign_config_dump: dict,
                 vast_dir: str, strategy=None, evaluator=None, compose=None,
                 per_batch: int = 1, postprocessing=None, batch_campaign_data=None,
                 stop_conditions=None, repetition_policy=None, state=None,
                 notifier=None, description="", created_by="", origin=None,
                 stages=None, stage_factory=None, initial_point=None):
        self.campaign_id = campaign_id
        self.campaign_root = os.path.join(results_dir, campaign_id)
        self.runs = runs
        self.backend = backend
        self.options = options
        self.store = store
        # The store learns which MACHINE a run used from the run's own sysinfo, but what
        # that machine IS lives in the cluster API. This is the one place holding both, so
        # it is where they are introduced; a backend that cannot answer says so and the
        # machines are recorded without their hardware.
        if store is not None and backend is not None:
            store.set_node_facts_resolver(backend.node_facts)
        self.campaign_config_dump = campaign_config_dump
        self.vast_dir = vast_dir
        # Free text describing this launch; recorded on the campaign row so it stays
        # with the results (empty when the launcher gave none).
        self.description = description
        #: Who says they launched this. Self-declared; see CampaignStore.create_campaign.
        self.created_by = created_by
        #: Where the configuration came from (a ``CampaignOrigin``), or None when unknown.
        #: Recorded on the campaign row and never read back by anything here -- the
        #: controller runs what it was handed, not what the origin names.
        self.origin = origin
        self.strategy = strategy
        self.evaluator = evaluator
        self.compose = compose
        self.per_batch = per_batch
        self.batch_campaign_data = batch_campaign_data
        self.mode = "search" if (strategy is not None or stages) else "batch"
        self.postprocessing = postprocessing or []
        # Combined budget + stopping evaluator (search mode); drives loop end and
        # the per-batch progress line. None in batch mode.
        self.stop_conditions = stop_conditions
        # Optional repetition allocation policy, applied between ask() and compose.
        # None means the .vast declared no `repetitions:` block, and every cell runs
        # `execution.runs` times exactly as before -- absence of a policy, not a
        # policy of uniformity.
        self.repetition_policy = repetition_policy
        #: Every evaluation the current stage scored so far, in order. The repetition policy
        #: reads it to judge where the stage's landscape is contested.
        self._history: list = []
        #: Every evaluation the campaign scored, across its stages: what a re-proposed cell
        #: is recalled from (see :meth:`_split_already_evaluated`).
        self._measured: list = []
        # The line of stages a search runs (robovast.search.stages.Stage), and how each
        # stage's strategy, stop conditions and repetition policy are built from its
        # SearchConfig. Given a strategy and no stages, the search is the one stage that
        # strategy, those stop conditions and that policy make.
        if strategy is not None and stages is None:
            from robovast.search.stages import \
                implicit_stage  # pylint: disable=import-outside-toplevel
            stages = [implicit_stage(strategy)]
            # The one stage runs what this controller holds when it starts.
            def the_strategy_held(_cfg):
                return self.strategy, self.stop_conditions, self.repetition_policy
            stage_factory = the_strategy_held
        self.stages = stages or []
        self.stage_factory = stage_factory
        self.initial_point = dict(initial_point or {})
        #: The stage running now: its plan, its row, the values it stands on.
        self._stage = None
        self._stage_row_id = None
        self._carried: dict = {}
        self._objective_name = None
        #: The campaign-wide index of the current stage's first batch.
        self._stage_first_batch = 0
        self._unfinished = None
        # Optional control-channel state (cluster mode). When set, the controller
        # publishes loop phase/progress and honours the cooperative `stop` command.
        self.state = state
        # ntfy push notifications (no-op when no topic is configured). Built bound
        # to this campaign id so concurrent campaigns report independently.
        self.notifier = notifier or Notifier.from_env(campaign_id)
        # Run-level progress poller plumbing (set up only when `state` is present
        # and the backend can introspect storage).
        self._poller = None
        self._poller_stop = threading.Event()
        self._batch_active = threading.Event()
        self._batch_baseline = 0
        self._batch_total = 0
        #: Whether the project this campaign was launched from is free to change. Held
        #: here as well as published on ``state`` so a controller driven without one (the
        #: offline callers, the tests) still does this exactly once.
        self._released_project = False
        # Set on the options this controller drives rather than asked of the caller: a
        # backend stages inside its own run_batch, and the controller is what it is
        # staging for. A value a caller supplied is refused rather than replaced:
        # it would be dropped here and never called.
        if self.options.on_configs_staged is not None:
            raise ValueError(
                "RunOptions.on_configs_staged is the controller's: it is set when a "
                "campaign is driven, and a value supplied here would be replaced")
        self.options.on_configs_staged = self._on_configs_staged

    # -- the project this campaign reads ------------------------------------

    def _on_configs_staged(self) -> None:
        """Stop reading the project this campaign was launched from.

        Called once a batch's configurations are staged -- the last thing a **batch**
        campaign does with its project, and it happens before any of them runs. It
        composed once and staged once; everything it reads afterwards is its own campaign
        directory. So the project it came from can change without changing it, which is
        what lets an author push to that workspace while the runs are still going.

        A **search** campaign is deliberately not released here. It composes again for
        every generation, so it goes on reading the project for its whole life, and
        saying otherwise would let a push change an experiment already under way. Giving
        a search the same freedom means giving it its own copy of the project to compose
        from, which is a change of its own.
        """
        if self._released_project or self.mode == "search":
            return
        self._released_project = True
        if self.state is not None:
            self.state.release_project()

    # -- lifecycle ----------------------------------------------------------

    def run(self):
        os.makedirs(self.campaign_root, exist_ok=True)
        # Tee the controller's own log into the campaign artifact. Attached before
        # the loop starts and closed in the finally below, so the file is complete
        # and flushed before the builders' finally calls finalize_campaign (which,
        # for cluster runs, uploads the whole campaign_root — including this file —
        # to storage). Best-effort: a logging failure must never abort a campaign.
        try:
            log_handler = add_campaign_log_handler(
                os.path.join(self.campaign_root, "_execution", "controller.log"))
        except Exception:  # pylint: disable=broad-except
            logger.warning("Could not open controller.log; continuing without it.",
                           exc_info=True)
            log_handler = None
        # Paths are stored relative to the campaign root (the dir holding
        # campaign.db) so the store survives the campaign being moved or
        # downloaded from the container that produced it. config_dir is the
        # in-campaign "_config" copy of the .vast: the base against which this
        # campaign's evaluation.visualization notebooks resolve in the GUI.
        campaign_id = self.store.create_campaign(
            self.campaign_id, self.campaign_config_dump, mode=self.mode,
            config_dir="_config", description=self.description,
            created_by=self.created_by, origin=self.origin)
        if self.state is not None:
            self.state.update(mode=self.mode, campaign_id=self.campaign_id,
                              progress_deadline_s=self._progress_deadline())
            self.state.set_phase(Phase.RUNNING)
        self._start_progress_poller()
        self.notifier.start_heartbeat(status_fn=self._notify_status)
        self.notifier.started(self.mode)
        run_started = time.monotonic()
        try:
            if self.mode == "batch":
                result = self._run_batch_mode(campaign_id)
            else:
                result = self._run_search(campaign_id)
            # Not FINISHED: share and postprocessing still have to run in the builders'
            # finally, and a campaign that reports terminal before its metrics exist
            # sends every reader — the waiter, the webui, the phone — away with an
            # answer that is wrong for as long as those steps take. `end_campaign`
            # publishes the terminal phase once, from whichever scope is outermost.
            if self.state is not None:
                self.state.set_phase(Phase.FINISHING)
            return result
        except CampaignStopped:
            # A clean cooperative stop (Ctrl+C / Stop button / MCP stop).
            if self.state is not None:
                self.state.set_phase(Phase.STOPPED)
            logger.info("Campaign %s stopped by request.", self.campaign_id)
            raise
        except BaseException as exc:
            # A stop can also surface as an arbitrary error — e.g. the storage tunnel
            # dies on Ctrl+C mid-operation. If a stop was requested, that is the clean
            # reason: report "stopped", not a failure with a misleading traceback.
            if self.state is not None and self.state.stop_requested:
                self.state.set_phase(Phase.STOPPED)
                logger.info("Campaign %s stopped by request.", self.campaign_id)
                raise CampaignStopped(str(exc)) from None
            if self.state is not None:
                self.state.set_phase(Phase.FAILED)
            # Not notified here: `end_campaign` sends the campaign's one notification,
            # so a failure *before* the controller ever ran (an image build that could
            # not resolve) is announced by the same path as one inside it. Notifying
            # from both left build failures silent and run failures double-reported.
            raise
        finally:
            self._record_execution_provenance(campaign_id, time.monotonic() - run_started)
            self._record_container_failures(campaign_id)
            self._stop_progress_poller()
            # The heartbeat deliberately outlives run(): share and postprocessing are
            # the longest stretch of a campaign in which nothing else reports, and
            # stopping it here left exactly that window silent. `end_campaign` stops it.
            remove_campaign_log_handler(log_handler)

    def _progress_deadline(self) -> int | None:
        """How long this campaign's progress may legitimately stand still, in seconds.

        The **declared** budget of the campaign's largest job: one run's budget times the
        runs a job holds (``execution.runs_per_job``, at most ``runs``). A job's results
        arrive when it ends, so progress stands still for a whole job, not for one of its
        runs. Published on the status because only the controller can see the ``.vast``;
        readers just compare against it.

        This is the same number the cluster puts on the largest Job's
        ``activeDeadlineSeconds``, which is the point -- were the two to diverge, a Job
        could be force-killed while the status still called the run healthy.

        ``None`` when the ``.vast`` declares no ``execution.timeout`` — the cluster's
        force-kill backstop is deliberately *not* substituted here. It exists so a run
        cannot hang forever, which is a fine reason to kill at one hour and a terrible
        reason to call a two-minute pilot healthy for the first fifty-nine.
        """
        execution = (self.campaign_config_dump or {}).get("execution") or {}
        declared = declared_job_seconds(execution)
        if declared is None:
            return None
        runs = int(execution.get("runs") or 1)
        return declared * max(1, min(declared_runs_per_job(execution), runs))

    def _record_container_failures(self, campaign_id: int) -> None:
        """Lift ``_execution/container_failures.json`` into the ``container_failure`` table.

        In the ``finally`` of :meth:`run` for the same reasons as
        :meth:`_record_execution_provenance`, and one sharper one: the campaign this exists
        for is the one that DIED. A campaign that fails mid-batch records no ``run`` rows
        at all and never postprocesses, and the query engine reads the campaign record from
        ``campaign.db``. Writing here is what makes the evidence reachable by SQL for exactly
        the campaigns that need it.

        The JSON file stays the record; this is an index into it. Best-effort throughout:
        bookkeeping about a failure must never become a second failure.
        """
        try:
            records = read_container_failures(Path(self.campaign_root))
            if records:
                self.store.record_container_failures(campaign_id, records)
        except Exception:  # pylint: disable=broad-except
            logger.debug("Could not record container failures.", exc_info=True)

    def _record_execution_provenance(self, campaign_id: int, elapsed_s: float) -> None:
        """Lift ``_execution/execution.yaml`` onto the campaign row, and stamp elapsed.

        In the ``finally`` of :meth:`run` deliberately, for two reasons. It is the one
        place **both** modes converge — batch mode has no ``record_outcome``, so before
        this its campaign row was never written again after creation, leaving
        ``elapsed_s`` NULL and the provenance unqueryable for every batch campaign. And a
        campaign that was stopped or crashed still ran on some image for some time; that
        is more worth recording than less.

        The file is produced by the backend during execution, so it cannot exist at
        campaign creation
        and may legitimately be absent here — a campaign that died before execution
        started. Best-effort throughout: this is bookkeeping and must never convert a
        finished campaign into a failed one.
        """
        try:
            self.store.record_elapsed(campaign_id, elapsed_s)
        except Exception:  # pylint: disable=broad-except
            logger.debug("Could not record elapsed time.", exc_info=True)
        try:
            execution = read_execution_metadata(Path(self.campaign_root))
            self.store.record_execution(campaign_id, execution)
        except FileNotFoundError:
            logger.debug("No execution.yaml yet; provenance not recorded.")
            execution = {}
        except Exception:  # pylint: disable=broad-except
            logger.debug("Could not record execution provenance.", exc_info=True)
            execution = {}
        self._persist_build_manifests(execution)

    def _persist_build_manifests(self, execution: dict) -> None:
        """Copy each image's build lock into the campaign, while the images are still here.

        Done here because this is the one point that runs in Python with the campaign root
        and the resolved images both in hand.

        And it has to happen at all because the lock is baked *into* the image: leave it there and
        it disappears with the image, which is precisely when a rebuild would need it.

        Best-effort like everything else in this method: bookkeeping must never turn a finished
        campaign into a failed one.
        """
        images = execution.get("images") or {}
        if not images:
            return
        # Every role that OUGHT to have a lock, which is not the same as every role in
        # ``images``: that map holds only the containers whose image the campaign names, so a
        # container robovast supplies is absent from it and was never even asked. It is the
        # same set the report below measures against, so what is asked for and what is
        # reported missing cannot drift apart -- they did, and the gap read as a failed read
        # rather than as a question never put.
        ours = {role for role, refs in (execution.get("image_build_refs") or {}).items()
                if isinstance(refs, dict) and not refs.get("declared")}
        roles = sorted(ours | set(images))
        # The roles are the campaign's containers, but the REF has to be what actually ran.
        # ``images`` records what the .vast declared, and for a container
        # robovast builds that is its *base* -- whose lock describes different software than
        # the image the campaign ran. ``image_revisions`` is the digest of the built image.
        revisions = execution.get("image_revisions") or {}
        try:
            from robovast.common.campaign_data import write_build_manifests

            manifests = {}
            for role in roles:
                image = revisions.get(role) or images.get(role)
                if not image:
                    continue
                # Per role, so one role's failure cannot discard the locks already read for
                # the others.
                try:
                    lock = self.backend.read_build_lock(image)
                except Exception:  # pylint: disable=broad-except
                    logger.debug("Could not read the build lock of %s.", image,
                                 exc_info=True)
                    continue
                if lock:
                    manifests[role] = lock
            write_build_manifests(self.campaign_root, manifests)
            # Say so when a lock is missing for an image ROBOVAST BUILT. Those are the ones
            # that must have one, and a silent absence is what let this go unnoticed: the
            # campaign looks complete either way, and the cost only appears much later, when
            # the image is gone and the rebuild installs current versions instead of the
            # recorded ones. A container whose `provenance:` the author declared is skipped --
            # robovast did not build it, so there was never a lock of ours to find.
            missing = sorted(ours - set(manifests))
            if missing:
                logger.warning(
                    "No build lock recorded for %s. This campaign can be re-run while its "
                    "images exist, but not rebuilt from its own record: a rebuild would "
                    "re-resolve the declared packages and install whatever is current, "
                    "which is a different experiment under the same name.",
                    ", ".join(missing))
        except Exception:  # pylint: disable=broad-except
            logger.debug("Could not persist build manifests.", exc_info=True)

    # -- run-level progress poller ------------------------------------------

    _POLL_INTERVAL = 3.0

    def _start_progress_poller(self) -> None:
        """Start a daemon thread that publishes current-batch run progress.

        Skipped when there is no control channel, or the backend cannot count finished
        runs. ``backend.run_batch`` blocks for a whole batch, so this runs the count
        concurrently.

        A backend that cannot count is **logged**, not passed over silently: without
        the poller the campaign publishes a ``progress`` that never advances, which is
        exactly what a hung run looks like, so the reason has to be on the record.
        """
        if self.state is None:
            return
        try:
            probe = self.backend.count_run_artifacts(self.campaign_id, self.campaign_root)
        except Exception:  # pylint: disable=broad-except
            logger.warning("Backend %s could not count run artifacts; run-level "
                           "progress is disabled for this campaign.",
                           type(self.backend).__name__, exc_info=True)
            return
        if probe is None:
            logger.warning("Backend %s does not report finished runs; this campaign's "
                           "progress will stay at 0 until each batch completes.",
                           type(self.backend).__name__)
            return

        def _poll() -> None:
            while not self._poller_stop.is_set():
                if self._batch_active.is_set() and not self.state.progress_suspended:
                    try:
                        done = self.backend.count_run_artifacts(
                            self.campaign_id, self.campaign_root)
                        if done is not None:
                            completed = min(max(0, done - self._batch_baseline), self._batch_total)
                            self.state.update_runs(
                                completed=completed, total=self._batch_total)
                    except Exception:  # pylint: disable=broad-except
                        pass
                self._poller_stop.wait(self._POLL_INTERVAL)

        self._poller = threading.Thread(target=_poll, name="robovast-progress-poller",
                                        daemon=True)
        self._poller.start()

    def _stop_progress_poller(self) -> None:
        if self._poller is not None:
            self._poller_stop.set()

    def _notify_status(self):
        """Heartbeat source: current batch + run progress within it.

        Returns ``(batch, completed, total, batches_done)`` or ``None`` when no
        control channel is available (then the heartbeat skips this tick).
        """
        if self.state is None:
            return None
        s = self.state.snapshot()
        return (s.batch, s.runs.completed, s.runs.total, s.batches_done)

    def _begin_batch_progress(self, total: int) -> None:
        """Capture the cumulative-run baseline before a batch's jobs upload."""
        if self.state is None or self._poller is None:
            return
        try:
            self._batch_baseline = self.backend.count_run_artifacts(
                self.campaign_id, self.campaign_root) or 0
        except Exception:  # pylint: disable=broad-except
            self._batch_baseline = 0
        self._batch_total = total
        # A new batch resets every counter, so this one replaces the sub-model rather
        # than merging: a previous batch's failures must not carry into this one.
        # ``batch_since`` is stamped with them, and for the same reason: the counters
        # are only readable as a rate against the clock they reset with.
        #
        # ``outcomes_counted`` goes back to False with them, which is the whole of what it
        # is for: from here until this batch's verdicts are tallied, a 0 in ``failed`` is
        # "not counted yet" and not "nothing failed".
        self.state.update(runs={"completed": 0, "total": total, "no_result": 0,
                                "failed": 0, "outcomes_counted": False},
                          batch_since=time.time())
        self._batch_active.set()

    def _end_batch_progress(self) -> None:
        if self.state is None or self._poller is None:
            return
        self._batch_active.clear()
        # The batch's jobs have all reached a terminal state. Any expected run that
        # never produced a result artifact by now has failed, so report the real
        # completed count and the failed remainder — rather than optimistically
        # claiming completed == total, which would hide partial-batch failures.
        try:
            done = self.backend.count_run_artifacts(
                self.campaign_id, self.campaign_root)
        except Exception:  # pylint: disable=broad-except
            done = None
        if done is None:
            completed = self._batch_total
        else:
            completed = min(max(0, done - self._batch_baseline), self._batch_total)
        no_result = max(0, self._batch_total - completed)
        if no_result:
            logger.warning("Batch complete: %d/%d run(s) produced results; %d produced "
                           "none.", completed, self._batch_total, no_result)
        self.state.update_runs(completed=completed, total=self._batch_total,
                               no_result=no_result)

    # -- batch mode ---------------------------------------------------------

    def _run_batch_mode(self, campaign_id: int) -> dict:
        configs = self.batch_campaign_data["configs"]
        logger.info("\n%s\n📦  Batch run  —  %d configuration(s) × %d run(s)\n%s",
                    _BAR, len(configs), self.runs, _BAR)
        batch_id = self.store.open_batch(campaign_id, 0, ".")
        if self.state is not None:
            self.state.update(batch=0)
        self._begin_batch_progress(len(configs) * self.runs)
        try:
            self.backend.run_batch(
                self.batch_campaign_data, campaign_root=self.campaign_root,
                batch_tag="batch-0", runs=self.runs, options=self.options)
        finally:
            self._end_batch_progress()

        failed_runs = 0
        killed_runs = 0
        invalid_runs_count = 0
        # Resolved once for the whole batch: the ledger is a single ``is_file`` miss for
        # every campaign nobody intervened in, which is nearly all of them.
        invalidated = set(invalid_runs(Path(self.campaign_root)))
        for cfg in configs:
            name = cfg["name"]
            cdir = os.path.join(self.campaign_root, name)
            run_dirs = list_run_dirs(cdir)
            unit_id = self.store.record_unit(
                batch_id=batch_id, paramset_id=name, config_name=name,
                params=cfg.get("config", {}) or {}, objectives={}, measures={},
                n_samples=len(run_dirs),
                status=aggregate_run_status(run_dirs, invalid=invalidated),
                result_dir=os.path.relpath(cdir, self.campaign_root),
                channels=read_config_channels(Path(cdir)))
            outcomes = read_run_outcomes(Path(cdir), Path(self.campaign_root))
            self.store.record_runs(unit_id, outcomes)
            # The verdicts are parsed here anyway for the store; tallying them into the
            # live state is what makes a failing trial visible to a status poll. Without
            # it the only failure count was "produced no result", which a scenario that
            # ran and failed does not trip — so the campaign reported itself clean.
            cfg_failed, cfg_killed, cfg_invalid = _tally_outcomes(outcomes)
            failed_runs += cfg_failed
            killed_runs += cfg_killed
            invalid_runs_count += cfg_invalid
        self.store.complete_batch(batch_id)
        if self.state is not None:
            if failed_runs:
                logger.warning("Batch complete: %d run(s) did not pass.", failed_runs)
            if killed_runs:
                logger.warning("Batch complete: %d run(s) stopped manually.", killed_runs)
            if invalid_runs_count:
                logger.warning("Batch complete: %d trial(s) invalidated by the runner.",
                               invalid_runs_count)
            self.state.update_runs(failed=failed_runs, killed=killed_runs,
                                   invalid=invalid_runs_count, outcomes_counted=True)
            self.state.update(batches_done=1)
        self.notifier.batch_finished(0, len(configs))
        logger.info("\n%s\n✅  Batch run complete  —  %d configuration(s) in %s\n%s",
                    _BAR, len(configs), self.campaign_root, _BAR)
        return {"mode": "batch", "configs": len(configs), "campaign_root": self.campaign_root}

    # -- search mode --------------------------------------------------------

    def _run_search(self, campaign_id: int):
        """Run the search's stages in the file's order, and report the last one's deliverable.

        Every stage has its row from the start (``not_run``), so a campaign that ends before
        its last stage records which stages never ran. A stage already closed -- on a
        campaign re-entered after a restart -- is not run again: the record gives the answer
        and region it left, and the stages after it stand on those. A stage that ends on its
        condition, an external stop or an unproductive stage ends the campaign there.
        """
        from robovast.search.chain import \
            ChainError  # pylint: disable=import-outside-toplevel
        from robovast.search.stages import (StageCondition,  # pylint: disable=import-outside-toplevel
                                            carried, declared_space)
        row_ids = self.store.declare_stages(campaign_id, [st.described() for st in self.stages])
        rows = {row["id"]: row for row in self.store.stages(campaign_id)}
        point = dict(self.initial_point)
        regions: dict = {}
        summaries: list = []
        self._batches_done = 0
        # The origin of the campaign row's elapsed_s: this run's start for a campaign starting
        # now, and the campaign's start for one re-entered with batches on record -- the meaning
        # elapsed_s has for every search.
        recorded = bool(self.store.batches(campaign_id))
        self._search_started = time.monotonic() - (
            self._campaign_age(campaign_id) if recorded else 0.0)
        report, result = None, None
        # The stage a previous life of this campaign reached is re-entered, the ones before it
        # taken over from the record.
        begun = [i for i, row_id in enumerate(row_ids) if rows[row_id]["outcome"] != "not_run"]
        reached = begun[-1] if begun else 0
        if (begun and rows[row_ids[reached]]["outcome"] == "done"
                and reached + 1 < len(row_ids)):
            # A restart between one stage's close and the next's open: the closed stage is
            # taken over, not re-entered, and the line goes on with the next.
            reached += 1
        for stage, row_id in zip(self.stages, row_ids):
            row = rows[row_id]
            if stage.idx < reached and row["outcome"] == "done":
                answer = json.loads(row["answer_json"]) if row["answer_json"] else None
                region = json.loads(row["region_json"]) if row["region_json"] else None
                self._take_over_stage(campaign_id, row)
                if answer:
                    point.update(answer["values"])
                if region:
                    regions[stage.name] = region["box"]
                summaries.append(_stage_summary(stage, row["outcome"], answer, region))
                continue
            if stage.idx == reached and not stage.implicit and row["outcome"] in (
                    "done", "condition"):
                # A stage of the line that closed before the restart is never run again: the
                # last stage goes on to record the campaign's outcome, a stage that ended on its
                # condition ends the campaign as it did.
                return self._end_after_closed_stage(campaign_id, stage, row, summaries)
            if stage.idx < reached:
                raise ValueError(
                    f"stage {stage.name!r} of {self.campaign_id} ended {row['outcome']}, yet "
                    f"stage {self.stages[reached].name!r} after it began; the record "
                    "contradicts itself")
            if stage.config is None:      # the one stage of an already-built strategy
                space, stage_cfg = {}, None
            else:
                space = (regions[stage.within] if stage.within is not None
                         else declared_space(stage.config, stage))
                stage_cfg = stage.config_over(space)
            self._begin_stage(campaign_id, stage, row, stage_cfg, carried(point, stage), space,
                              regions.get(stage.within) and {"stage": stage.within,
                                                             "box": regions[stage.within]})
            report, result, ended = self._run_stage(campaign_id)
            if ended:
                summaries.append(_stage_summary(stage, ended, None, None))
                not_run = [st.name for st in self.stages[stage.idx + 1:]]
                # Said where it ended and what it left, so no reader takes a campaign that
                # stopped in its second stage for one that ran them all.
                where = {"stage": stage.name, "idx": stage.idx, "of": len(self.stages),
                         "rule": ended, "not_run": not_run} if not_run else None
                return self._finish_search(campaign_id, report, result, summaries, where)
            answer = region = None
            try:
                if stage.answer is not None or stage.region is not None:
                    from robovast.search.chain import \
                        load_record  # pylint: disable=import-outside-toplevel
                    record = load_record(self.store.db_path, objective=self._objective_name,
                                         stage=stage.name)
                    if stage.answer is not None:
                        from robovast.search.stages import \
                            answer_of  # pylint: disable=import-outside-toplevel
                        answer = answer_of(stage, record)
                    if stage.region is not None:
                        from robovast.search.stages import \
                            region_of  # pylint: disable=import-outside-toplevel
                        region = region_of(stage, record, declared_space(stage.config, stage))
            except ChainError as exc:
                # A rule that could not be applied at all -- a feasible measure no cell
                # carries -- is not the stage's condition: the campaign fails, and the stage
                # says so rather than staying "running".
                from robovast.search.stopping import \
                    StopResult  # pylint: disable=import-outside-toplevel
                failed = StopResult(kind="error", reason=f"stage {stage.name!r}: {exc}")
                self._close_stage(failed, outcome="error")
                self.store.record_outcome(campaign_id, stop_kind=failed.kind,
                                          stop_reason=failed.reason, batches=self._batches_done,
                                          elapsed_s=time.monotonic() - self._search_started)
                raise
            except StageCondition as cond:
                self._close_stage(result, outcome="condition", answer=answer, region=region,
                                  condition=cond)
                summaries.append(_stage_summary(stage, "condition", answer, region,
                                                cond.rule, str(cond)))
                return self._end_on_condition(campaign_id, report, stage, cond, summaries)
            self._close_stage(result, outcome="done", answer=answer, region=region)
            if answer:
                point.update(answer["values"])
                logger.info("Stage %r selected unit %s (%s): %s", stage.name,
                            answer["unit_id"], answer["rule"]["select"], answer["values"])
            if region:
                regions[stage.name] = region["box"]
                logger.info("Stage %r left a region of %d cell(s): %s", stage.name,
                            region["cells"], region["box"])
            summaries.append(_stage_summary(stage, "done", answer, region))
        return self._finish_search(campaign_id, report, result, summaries)

    def _run_stage(self, campaign_id: int):
        """Run the current stage's ask/evaluate/tell loop.

        Returns ``(report, result, ended)``: the strategy's report, the stop that ended the
        stage, and the outcome that ends the campaign with it (``stopped`` or
        ``unproductive``), ``None`` when the line goes on.
        """
        from robovast.search.stopping import StopSnapshot
        stop = self.stop_conditions
        # A scalar best exists only when there is one objective. With several, "best" is not
        # merely unknown but undefined -- nothing ranks "close but fast" against "slow but
        # safe" without a weighting nobody has -- so the loop folds no best and the
        # deliverable is the non-dominated front instead. Asking the strategy for
        # `single_objective` here kills a two-objective campaign before its first batch, on
        # behalf of a strategy that has not been consulted.
        objectives = self.strategy.objectives
        obj_name = objectives[0].name if len(objectives) == 1 else None
        if not stop.has_budget and not getattr(self.strategy, "ENDS_ITSELF", False):
            logger.warning("No 'budget' cap configured — this search is bounded "
                           "only by its 'stopping' criteria; it may run a long time.")
        start = time.monotonic()
        result = None
        # Where this campaign already stands: the zero position for one starting now, and
        # everything its record holds for one being re-entered after a service restart. One
        # value rather than a counter assigned per line, because two of the fields below
        # decide when the search STOPS rather than merely what it displays, and a counter
        # left at zero is indistinguishable from one that is legitimately zero.
        position = self._rehydrate_search(
            campaign_id, lambda best, evs: self._update_best(best, evs, obj_name),
            stage_row_id=self._stage_row_id)
        # On `self`, not locals, and that is the whole point: the loop below runs in a
        # callee, so locals here would still read 0 after the callee raised -- which is
        # how the first campaign to exercise this path recorded `batches: 0` for 22
        # batches of completed work. Counts that survive the raise are the one fact this
        # record exists to carry.
        self._batches_done = self._stage_first_batch + position.batches
        self._evaluations_done = position.evaluations
        self._runs_done = position.runs
        # How many batches in a row measured nothing, and why the last of them did. Reset to
        # zero by any batch that scores a cell -- a resumed campaign therefore starts the
        # count again, which is right: what it is watching for is a campaign that cannot
        # produce, and the batches it did produce are on record.
        self._empty_batches = 0
        self._empty_batch_reason = ""
        self._history = list(position.history)
        self._measured.extend(position.history)
        best_objective = position.best_objective   # best-so-far, in raw objective units
        # `_search_loop` already begins at `self._batches_done` -- it was written that way
        # so an abort mid-loop still counted the batches behind it -- so seeding these IS
        # the resume.
        stop.seed_history(position.best_per_batch)
        start -= position.age_s
        # The search's time ORIGIN, published once, so every reader can derive elapsed itself
        # instead of waiting for the next batch to republish it.
        #
        # `start` is a time.monotonic() reading and cannot cross a process boundary, so it is
        # converted to the time.time() epoch the other `*_since` fields use. The subtraction
        # above is carried across with it, which is what makes a resumed search report the
        # wall-clock age its `time` budget is actually capped against rather than a fresh clock.
        #
        # Published here and never again. Refreshing a `time` budget's `current` on a timer was
        # the obvious alternative and would have broken stall detection outright:
        # `_progress_signal` includes each budget row's `current`, so a row rewritten from
        # wall-clock advances the progress signal on every poll forever and no time-budgeted
        # search could be called stalled again. An origin cannot do that.
        #
        # `batches_done` and `best_objective` go with it, for the same reason and in the same
        # breath: they are what the readers show beside the budget, so publishing them only
        # at the first batch boundary leaves a resumed search unreportable for exactly as
        # long as a batch takes.
        if self.state is not None:
            self.state.update(search_since=time.time() - (time.monotonic() - start),
                              batches_done=self._batches_done,
                              best_objective=best_objective)
        # Publish the budget BEFORE the first batch, not only after it.
        #
        # Every criterion is reported from the end of the loop below, so until the first
        # round closed a search published no budget at all -- no batches counter, no time
        # cap, nothing -- and a reader saw the runs bar alone for however long that round
        # took. On a batch of forty runs that is the entire window in which somebody is
        # asking whether the search is going anywhere, and it is also the window in which
        # the campaign card has no batches row to offer (or, since the objective chart
        # hangs off that row, to open).
        #
        # From the campaign's POSITION, which is zero only for a campaign that has none.
        # Built from the same counters the loop publishes from, never from literals: this
        # runs after the position is restored, so a literal zero here reports a resumed
        # search as having done nothing until its next batch closes -- a whole batch, on a
        # reading whose only job is to answer that question before one completes.
        #
        # Honest rather than optimistic either way: a `target_objective` with nothing to
        # report yet comes through as NaN, which `_budget_item` renders as `None` and the
        # readers show as `—`. A `metric` criterion reports nothing at all until the strategy
        # has measured it, and `_progress` already omits that row rather than inventing a
        # value for it.
        self._publish_budget(stop, StopSnapshot(
            batch=self._batches_done - self._stage_first_batch,
            elapsed=time.monotonic() - start,
            best_objective=best_objective, evaluations=self._evaluations_done,
            runs=self._runs_done))
        try:
            result, best_objective = self._search_loop(
                campaign_id, stop, obj_name, start, best_objective)
        except BaseException as exc:
            # A search that dies mid-loop never reached `record_outcome` below, so its
            # campaign row said NOTHING about why it stopped -- stop_kind, stop_reason and
            # batches all NULL, indistinguishable from a campaign that never ran a batch.
            # The one that motivated this had two batches of real data behind that silence.
            outcome = self._abort_outcome(exc)
            from robovast.search.stopping import \
                StopResult  # pylint: disable=import-outside-toplevel
            self._close_stage(StopResult(kind=outcome["stop_kind"], reason=outcome["stop_reason"]),
                              outcome="stopped" if outcome["stop_kind"] == "stopped" else "error")
            self.store.record_outcome(
                campaign_id, batches=self._batches_done,
                elapsed_s=time.monotonic() - self._search_started, **outcome)
            raise
        report = self.strategy.report()
        ended = {"external": "stopped", "unproductive": "unproductive"}.get(result.kind)
        if ended:
            self._close_stage(result, outcome=ended)
        return report, result, ended

    def _rehydrate_search(self, campaign_id: int, fold_best, stage_row_id=None):
        """Re-drive the strategy from what this campaign already recorded, and return the
        :class:`~robovast.search.history.SearchPosition` that record folds to.

        The caller assigns every counter from that one value, so a field added to the
        position is filled in one place instead of being remembered at each of them.

        The age it carries is wall-clock rather than time actually spent computing, because
        that is what a ``time`` budget caps: a search that got a fresh clock on every restart
        would have no wall-clock bound at all.

        For a campaign starting now the record is empty and folds to the zero position, so
        the fold has no resume branch. What is conditional here is only what would be a lie
        for a fresh campaign: re-driving a strategy through nothing, and announcing a resume
        that is not one.

        The strategy is re-driven through :meth:`~robovast.search.strategy.SearchStrategy.resume`
        rather than restored from a serialized state, because nothing serializes one; see
        that method for why the replay is by batch and asks before it tells.
        """
        from robovast.search.history import (position_from, recorded_batches,
                                             unfinished_batch)

        batches = recorded_batches(self.store, campaign_id, stage_id=stage_row_id)
        # Finished by the first round of `_search_loop`, which re-asks it.
        self._unfinished = unfinished_batch(self.store, campaign_id, stage_id=stage_row_id)
        position = position_from(
            batches, default_runs=self.runs, fold_best=fold_best,
            age_s=self._stage_age(campaign_id)
            if batches or self._unfinished else 0.0)
        if batches:
            # The strategy is told the cells as it proposed them: over the stage's own
            # dimensions, without the values the stage stood on.
            self.strategy.resume([self._local_batch(b) for b in batches])
            logger.info("Resuming search after %d recorded batch(es): %d evaluation(s), "
                        "%d run(s) already spent.",
                        position.batches, position.evaluations, position.runs)
        if self._unfinished is not None:
            logger.info("Batch %d was interrupted with %d of its cell(s) recorded; it is "
                        "re-asked and only the missing cells are run.",
                        self._unfinished.idx, len(self._unfinished.units))
        return position

    def _campaign_age(self, campaign_id: int) -> float:
        """How long this campaign has been alive, in wall-clock seconds."""
        return max(0.0, time.time() - (self._campaign_started_at(campaign_id) or time.time()))

    def _campaign_started_at(self, campaign_id: int):
        """The campaign row's ``created_at``, or ``None`` when it cannot be read.

        ``None`` means the elapsed budget restarts from zero, which is the wrong answer but
        the only honest one available -- and it is reported by the caller's own log line
        rather than silently assumed.
        """
        try:
            row = self.store._conn.execute(  # noqa: SLF001 - no narrower reader exists
                "SELECT created_at FROM campaign WHERE id = ?", (campaign_id,)).fetchone()
            return row[0] if row else None
        except Exception as e:  # noqa: BLE001 - a clock is not worth ending a campaign
            logger.warning("Could not read the start time of campaign %s: %s",
                           self.campaign_id, e)
            return None

    def _abort_outcome(self, exc) -> dict:
        """``stop_kind``/``stop_reason`` for a search that ended by raising.

        A cooperative stop is classified as one even when it arrives as an exception, the
        same way :meth:`run` reclassifies it: the operator asked, and recording that as an
        error would file a deliberate act under faults.
        """
        stopped = isinstance(exc, CampaignStopped) or (
            self.state is not None and self.state.stop_requested)
        if stopped:
            return {"stop_kind": "stopped", "stop_reason": str(exc) or "stop requested"}
        return {"stop_kind": "error", "stop_reason": f"{type(exc).__name__}: {exc}"}

    def _finish_search(self, campaign_id, report, result, summaries, where=None):
        """Record the outcome of a search that ended the way it meant to, and report.

        The campaign's end, and so the one place its finishing phase and its stop are
        published; *where* adds the stage it ended in and the stages it left not run.
        """
        if self.state is not None:
            self.state.set_phase(Phase.FINISHING)
            self.state.update(stop={"kind": result.kind, "reason": result.reason,
                                    **(where or {})})
        elapsed_s = time.monotonic() - self._search_started
        self.store.record_outcome(
            campaign_id, stop_kind=result.kind, stop_reason=result.reason,
            batches=self._batches_done, elapsed_s=elapsed_s)
        # Computed here rather than in each strategy: a front is the shape of the answer, not a
        # way of searching, so every strategy that reports its evaluations gets one without
        # knowing the concept. A strategy that fills `front` itself (one whose optimiser tracks
        # it natively) is left alone.
        if len(self.strategy.objectives) > 1 and not report.front:
            from robovast.search.pareto import pareto_front
            report.front = pareto_front(report.evaluations, self.strategy.objectives)
        report.extra['stop'] = {"kind": result.kind, "reason": result.reason,
                                "batches": self._batches_done, "elapsed_s": elapsed_s}
        report.extra['stages'] = summaries
        logger.info("\n%s\n✅  Search complete  —  %d batch(es), %d evaluation(s) "
                    "(%s)\n%s", _BAR, self._batches_done, len(report.evaluations),
                    result.reason, _BAR)
        return report

    def _end_on_condition(self, campaign_id, report, stage, cond, summaries):
        """End the campaign at *stage*, whose answer or region found nothing to stand on.

        The campaign ran as written and its answer is that no cell satisfies the condition, so
        it ends ``finished``; its stop names the stage, the rule and the stages that did not
        run, so no reader can take it for a campaign that ran every stage.
        """
        not_run = [st.name for st in self.stages[stage.idx + 1:]]
        reason = str(cond) + (f"; not run: {', '.join(not_run)}" if not_run else "")
        from robovast.search.stopping import StopResult  # pylint: disable=import-outside-toplevel
        stop = StopResult(kind="stage_condition", reason=reason)
        report = self._finish_search(campaign_id, report, stop, summaries, {
            "stage": stage.name, "idx": stage.idx, "of": len(self.stages), "rule": cond.rule,
            "not_run": not_run})
        report.extra['stop'].update({"stage": stage.name, "rule": cond.rule,
                                     "not_run": not_run})
        return report

    # -- the stages ------------------------------------------------------------

    def _begin_stage(self, campaign_id, stage, row, stage_cfg, point, space, region_from):
        """Make *stage* the one the loop runs: its strategy, stops, policy and row."""
        self._stage = stage
        self._stage_row_id = row["id"]
        self._carried = point
        self._stage_first_batch = self._batches_done
        if stage_cfg is not None:
            self.strategy, self.stop_conditions, self.repetition_policy = \
                self.stage_factory(stage_cfg)
            self.per_batch = stage_cfg.per_batch
        else:
            self.strategy, self.stop_conditions, self.repetition_policy = \
                self.stage_factory(None)
        objectives = self.strategy.objectives
        self._objective_name = objectives[0].name if len(objectives) == 1 else None
        if row["outcome"] == "not_run":
            self.store.open_stage(row["id"], space=space, point=point, within=stage.within,
                                  region_from=region_from,
                                  definition_digest=stage.digest(space, point))
        else:
            self.store.resume_stage(row["id"])
        if self.state is not None:
            self.state.update(search_stage={"idx": stage.idx, "name": stage.name,
                                            "of": len(self.stages)})
        if len(self.stages) > 1:
            logger.info("\n%s\n🧭  Stage %d/%d  —  %s over %s, standing on %s\n%s", _BAR,
                        stage.idx + 1, len(self.stages), stage.name, ", ".join(stage.over),
                        point or "nothing", _BAR)

    def _close_stage(self, result, *, outcome, answer=None, region=None, condition=None):
        """Record how the current stage ended."""
        if self._stage_row_id is None:
            return
        if condition is not None:
            answer = condition.record if condition.rule == "answer" else answer
            region = condition.record if condition.rule == "region" else region
        self.store.close_stage(
            self._stage_row_id, outcome=outcome,
            stop_kind="stage_condition" if condition is not None else result.kind,
            stop_reason=str(condition) if condition is not None else result.reason,
            batches=self._batches_done - self._stage_first_batch,
            evaluations=getattr(self, "_evaluations_done", 0),
            runs=getattr(self, "_runs_done", 0), answer=answer, region=region)

    def _end_after_closed_stage(self, campaign_id, stage, row, summaries):
        """End a campaign re-entered after *stage*, which it had reached, closed.

        The stage's strategy is rebuilt over the space it searched and replayed through its record,
        for the report; nothing runs.
        """
        from robovast.search.history import \
            recorded_batches  # pylint: disable=import-outside-toplevel
        from robovast.search.stages import \
            StageCondition  # pylint: disable=import-outside-toplevel
        from robovast.search.stopping import \
            StopResult  # pylint: disable=import-outside-toplevel
        self._take_over_stage(campaign_id, row)
        self._stage, self._stage_row_id = stage, row["id"]
        self._carried = json.loads(row["point_json"] or "{}")
        stage_cfg = stage.config_over(json.loads(row["space_json"] or "{}"))
        self.strategy, self.stop_conditions, self.repetition_policy = \
            self.stage_factory(stage_cfg)
        self.strategy.resume([self._local_batch(b) for b in recorded_batches(
            self.store, campaign_id, stage_id=row["id"])])
        report = self.strategy.report()
        answer = json.loads(row["answer_json"]) if row["answer_json"] else None
        region = json.loads(row["region_json"]) if row["region_json"] else None
        if row["outcome"] == "condition":
            rule = "region" if region and "failed" in region else "answer"
            cond = StageCondition(row["stop_reason"], rule,
                                  region if rule == "region" else answer)
            summaries.append(_stage_summary(stage, "condition", answer, region, rule,
                                            row["stop_reason"]))
            return self._end_on_condition(campaign_id, report, stage, cond, summaries)
        summaries.append(_stage_summary(stage, "done", answer, region))
        return self._finish_search(
            campaign_id, report, StopResult(kind=row["stop_kind"], reason=row["stop_reason"]),
            summaries)

    def _take_over_stage(self, campaign_id, row):
        """Account for a stage a previous life of this campaign closed: its batches and cells."""
        from robovast.search.history import \
            recorded_batches  # pylint: disable=import-outside-toplevel
        batches = recorded_batches(self.store, campaign_id, stage_id=row["id"])
        self._batches_done += len(batches)
        for batch in batches:
            self._measured.extend(batch.evaluations)

    def _stage_age(self, campaign_id: int) -> float:
        """How long the current stage has been running, in wall-clock seconds."""
        if self._stage_row_id is None:
            return self._campaign_age(campaign_id)
        row = self.store._conn.execute(  # noqa: SLF001 - no narrower reader exists
            "SELECT started_at FROM stage WHERE id = ?", (self._stage_row_id,)).fetchone()
        started = row[0] if row and row[0] is not None else None
        if started is None:
            return self._campaign_age(campaign_id)
        return max(0.0, time.time() - started)

    def _local(self, ev):
        """*ev* as the current stage's strategy proposed it: without the values it stood on,
        and with only the stage's own objectives."""
        from robovast.search.types import (  # pylint: disable=import-outside-toplevel
            Evaluation, ParamSet)
        if not self._carried and len(ev.objectives) == len(self.strategy.objectives):
            return ev
        values = {k: v for k, v in ev.params.values.items() if k not in self._carried}
        names = [o.name for o in self.strategy.objectives]
        return Evaluation(params=ParamSet(values=values, n_reps=ev.params.n_reps),
                          objectives={n: ev.objectives[n] for n in names if n in ev.objectives},
                          measures=ev.measures, n_samples=ev.n_samples, raw=ev.raw)

    def _local_batch(self, batch):
        """A recorded batch as the current stage's strategy was told it."""
        from dataclasses import replace  # pylint: disable=import-outside-toplevel
        return replace(batch, evaluations=[self._local(e) for e in batch.evaluations],
                       recalled=[self._local(e) for e in batch.recalled])

    def _full(self, param_sets):
        """The stage's proposals as cells over every dimension: the point it stands on, overridden
        by what was proposed."""
        if not self._carried:
            return param_sets
        from robovast.search.types import ParamSet  # pylint: disable=import-outside-toplevel
        return [ParamSet(values={**self._carried, **ps.values}, n_reps=ps.n_reps)
                for ps in param_sets]

    def _search_loop(self, campaign_id, stop, obj_name, start, best_objective):
        """The ask/evaluate/tell loop; returns ``(result, best_objective)``.

        The batch count lives on ``self._batches_done`` rather than being returned,
        because :meth:`_run_search` needs it on the path where this does NOT return.
        """
        from robovast.search.compose import distinct_draws
        from robovast.search.history import RecordedBatch
        from robovast.search.stopping import StopResult, StopSnapshot
        batch_idx = self._batches_done
        result = None
        while True:
            unfinished, self._unfinished = self._unfinished, None
            proposed = self.strategy.ask(self.per_batch)
            # A repeated draw is one cell, not two: collapsed before composition, which
            # can only give it one config name and one result directory. Then each cell is
            # completed with the values the stage stands on.
            param_sets = self._full(distinct_draws(proposed, f"Batch {batch_idx}"))
            if self.repetition_policy is not None:
                param_sets = self.repetition_policy.assign(param_sets, self._history)
            if unfinished is None:
                # `asked` is what the STRATEGY proposed, not what survived the line above:
                # a resume re-drives the strategy through the sequence it saw, and asking
                # it for the collapsed count would rewind its stream by every repeat.
                batch_id = self.store.open_batch(campaign_id, batch_idx, ".",
                                                 asked=len(proposed),
                                                 stage_id=self._stage_row_id)
                recorded, recalls_recorded = {}, frozenset()
            else:
                batch_id = unfinished.batch_id
                recorded, recalls_recorded = unfinished.units, unfinished.recalled
                _check_reasked(unfinished, batch_idx, proposed, param_sets)
            if self.state is not None:
                self.state.update(batch=batch_idx)
            logger.info("\n%s\n🔁  Batch %d  —  %d parameter set(s)\n%s",
                        _BAR, batch_idx, len(param_sets), _BAR)
            # Counted BEFORE the batch runs, from what was asked for: this is the
            # wall-clock cap, so it must count executions attempted, not the subset
            # that produced a sample. A draw that composes to nothing costs no run and
            # contributes none, which is why it is summed over param_sets here rather
            # than taken from self.runs * per_batch.
            fresh, recalled = self._split_already_evaluated(param_sets, batch_idx)
            self._runs_done += sum((ps.n_reps or self.runs) for ps in fresh)
            scored = self._run_search_batch(fresh, batch_idx, batch_id, recorded)
            # A batch that measured nothing, counted. Only when there was something to
            # measure: a batch of cells an earlier one already scored is short by design and
            # says nothing about whether this campaign can produce.
            if fresh and not scored:
                self._empty_batches += 1
                logger.warning("Batch %d produced no evaluation (%d in a row): %s",
                               batch_idx, self._empty_batches, self._empty_batch_reason)
            elif scored:
                self._empty_batches = 0
            # The strategy is told about every cell it proposed, whether this batch
            # measured it or an earlier one did. A recalled cell is a real answer to a
            # real proposal -- it is what that cell measured -- so withholding it would
            # hand back a short generation carrying less than the campaign knows.
            # Recorded as rows, which is what a resume replays, and told in the order the
            # replay tells them (`RecordedBatch.told`).
            for ev in recalled:
                if ev.params.id not in recalls_recorded:
                    self.store.record_recall(batch_id, ev.params.id, ev.params.values)
            self.store.complete_batch(batch_id)
            self.strategy.tell(RecordedBatch(evaluations=[self._local(e) for e in scored],
                                             recalled=[self._local(e) for e in recalled]).told)
            batch_idx += 1
            # Published immediately, so an abort anywhere after this counts this batch.
            self._batches_done = batch_idx
            # Parameter sets newly SCORED -- a composition_failed or no_sample draw never
            # reaches tell(), so it is not an evaluation, and neither is a recalled cell:
            # it was counted by the batch that measured it, and counting it again would
            # let a search exhaust an `evaluations` budget without measuring anything.
            self._evaluations_done += len(scored)
            self._history.extend(scored)
            self._measured.extend(scored)
            best_objective = self._update_best(best_objective, scored, obj_name)

            snap = StopSnapshot(batch=batch_idx - self._stage_first_batch,
                                elapsed=time.monotonic() - start,
                                best_objective=best_objective,
                                evaluations=self._evaluations_done,
                                runs=self._runs_done,
                                metrics=self.strategy.report().extra if stop.needs_metrics else {})
            progress = stop.progress(snap)
            # Live progress toward every budget/stopping criterion.
            logger.info("📊  %s", " | ".join(
                f"{p.label} {self._fmt(p.current)}/{self._fmt(p.limit)}" for p in progress))
            if self.state is not None:
                self.state.update(batches_done=batch_idx, best_objective=best_objective,
                                  budget=[self._budget_item(p) for p in progress])
            # What this batch MEASURED. A recalled cell was counted by the batch that
            # measured it, and counting it again would report work that did not happen.
            self.notifier.batch_finished(batch_idx - 1, len(scored))
            result = stop.should_stop(snap)
            if not result and getattr(self.strategy, "exhausted", False):
                result = StopResult(kind="exhausted",
                                    reason=f"the strategy proposed every cell it has, in "
                                           f"{batch_idx - self._stage_first_batch} batch(es)")
            if not result and self._empty_batches >= EMPTY_BATCH_LIMIT:
                # Not a criterion the campaign declared, and it does not need to be: a
                # search that cannot produce an evaluation will not start producing one by
                # being given more budget, and every batch it is given costs a composition
                # -- and, where the cells run, a batch of trials -- to learn the same thing
                # again. Reported as its own kind so the record says the campaign was
                # stopped rather than that it finished its budget.
                result = StopResult(
                    kind="unproductive",
                    reason=(f"{self._empty_batches} batches in a row produced no "
                            f"evaluation: {self._empty_batch_reason}"))
            if not result and self.state is not None and self.state.stop_requested:
                result = StopResult(kind="external",
                                    reason="stop requested via control API")
            if result:
                # The stage's end, not the campaign's: it goes into the stage's record, and only
                # `_finish_search` publishes the campaign's finishing phase and its stop.
                logger.info("\n%s\n⏹  Stopping — %s\n%s", _BAR, result.reason, _BAR)
                break
        return result, best_objective

    def _split_already_evaluated(self, param_sets, batch_idx):
        """Split a batch into the cells to measure and the ones already on record.

        A strategy revisits: TPE re-proposes a category it likes, and on a discrete space
        every strategy here eventually lands twice on the same cell. Across batches that is
        not merely wasteful but unrecordable -- the result directory is addressed by
        ``ParamSet.id``, so a second evaluation of one cell writes into the first's
        directory, over its runs, and the campaign dies on the conflicting job link that
        guards exactly that ("one run's artifacts cannot live in two jobs"). On a small space
        that happens as early as the second batch.

        So a cell is measured once per campaign. The recalled evaluation is the one that
        cell produced -- not a substitute for it -- and re-running would spend a batch's
        compute to answer a question the campaign has already answered.

        The history this reads spans the whole campaign, including what a resumed one
        replayed, so a restart does not make the campaign forget what it has measured.
        """
        by_id = {}
        for ev in self._measured:
            by_id.setdefault(ev.params.id, ev)
        fresh, recalled = [], []
        for ps in param_sets:
            previous = by_id.get(ps.id)
            if previous is None:
                fresh.append(ps)
            else:
                recalled.append(previous)
        if recalled:
            logger.info(
                "Batch %d: %d of %d cell(s) were measured by an earlier batch (%s). They "
                "are not run again -- their results are addressed per parameter set, so "
                "there is one place to put them and it already holds the answer -- and the "
                "strategy is told what they scored.",
                batch_idx, len(recalled), len(param_sets),
                ", ".join(ev.params.id for ev in recalled))
        return fresh, recalled

    @staticmethod
    def _fmt(v):
        return f"{v:.4g}" if isinstance(v, float) else str(v)

    def _publish_budget(self, stop, snap) -> None:
        """Publish every criterion's progress for *snap*, when there is a state to publish to.

        A separate step from the loop's own combined update because it is also called once
        before the loop, where there is no batch count or best objective to report yet.
        """
        if self.state is None:
            return
        self.state.update(budget=[self._budget_item(p) for p in stop.progress(snap)])

    @staticmethod
    def _budget_item(p) -> dict:
        """Convert a CriterionProgress to a JSON-safe /status budget item.

        ``current`` may be NaN (e.g. target_objective before any result); NaN is
        not valid JSON, so it is reported as ``None``.
        """
        import math
        cur = float(p.current)
        return {"label": p.label,
                "current": None if math.isnan(cur) else cur,
                "limit": float(p.limit), "done": bool(p.done), "kind": p.kind,
                "op": p.op}

    def _update_best(self, best, evaluations, obj_name):
        """Fold this batch's objective values into the best-so-far (raw units,
        direction-aware via the strategy's objective spec).

        ``obj_name`` is ``None`` for a multi-objective search, where there is no scalar to
        fold; the front computed at report time is that search's answer.
        """
        if obj_name is None:
            return None
        spec = self.strategy.objectives[0]
        for ev in evaluations:
            v = ev.objectives.get(obj_name)
            if v is None:
                continue
            v = float(v)
            if best is None:
                best = v
            elif (v < best if spec.direction == 'minimize' else v > best):
                best = v
        return best

    @contextmanager
    def _variation_log(self):
        """Route composition output to the campaign's ``variation.log`` phase file.

        Appends, so every batch's composition accumulates into the one VARIATION
        phase. Never fails the campaign over its own logging: a handler that cannot
        be opened is warned about and the composition proceeds unlogged.
        """
        handler = None
        try:
            handler = add_campaign_log_handler(
                os.path.join(self.campaign_root, "_execution", "variation.log"))
        except Exception:  # pylint: disable=broad-except
            logger.warning("Could not open variation.log; continuing without it.",
                           exc_info=True)
        try:
            yield
        finally:
            if handler is not None:
                remove_campaign_log_handler(handler)

    def _run_search_batch(self, param_sets, batch_idx, batch_id, recorded=None):
        """Compose, execute and score one batch.

        Parameter sets are grouped by effective repetition count (``ps.n_reps``
        or the campaign default ``runs``); each group runs with that many reps.
        With the default strategy every set uses the default, so this is a single
        group.

        *recorded* holds the cells an interrupted run of this batch already recorded
        (:attr:`~robovast.search.history.UnfinishedBatch.units`). They are not evaluated or
        recorded again, and a group they fill entirely is not run. A group with a cell
        missing is run whole, as the uninterrupted batch ran it: the backend keeps its job
        plan and adopts the runs that already have a verdict. The evaluations come back in
        the order the uninterrupted batch scored them.
        """
        recorded = recorded or {}
        if not param_sets:
            # Every cell this batch proposed was measured by an earlier one. There is
            # nothing to compose, nothing to run and nothing to postprocess, and going
            # through the motions would publish a batch's worth of run progress for a
            # batch that executes no runs.
            logger.info("Batch %d: nothing new to measure.", batch_idx)
            return []
        groups: dict[int, list] = {}
        for ps in param_sets:
            groups.setdefault(ps.n_reps or self.runs, []).append(ps)
        multi = len(groups) > 1

        # Expected runs across the groups that run, for run progress.
        self._begin_batch_progress(sum(
            reps * len(group) for reps, group in groups.items()
            if any(ps.id not in recorded for ps in group)))
        evaluations = []
        failed_runs = 0
        killed_runs = 0
        invalid_runs_count = 0
        # Why the cells that produced nothing produced nothing, for the run-of-empty-batches
        # check below. Counted per cell rather than inferred afterwards from the store,
        # because the reason is what makes the stop message actionable.
        unrunnable = {"composition_failed": 0, "no_sample": 0}

        def take_recorded(ps):
            status, ev = recorded[ps.id]
            if ev is not None:
                evaluations.append(ev)
            elif status in unrunnable:
                unrunnable[status] += 1

        try:
            for reps, group in sorted(groups.items()):
                if all(ps.id in recorded for ps in group):
                    for ps in group:
                        take_recorded(ps)
                    continue
                tag = f"batch-{batch_idx}" + (f"/reps-{reps}" if multi else "")
                # Compose into a temp dir (intermediate config artifacts); the backend
                # stages from it and only results land under the campaign root.
                with tempfile.TemporaryDirectory(prefix="robovast_compose_") as artifacts:
                    # Composition happens once per batch here, rather than once up front
                    # as in batch mode -- but it is the same phase, and it is where an
                    # unrealizable draw is reported. Without this handler that narrative
                    # lands in controller.log among the run output, and get_campaign_log's
                    # VARIATION phase (documented as where a campaign that failed before
                    # it ever ran explains itself) never appears for a search at all.
                    with self._variation_log():
                        campaign_data, name_by_id = self.compose.compose(group, artifacts)
                    # Before the batch is submitted, for the reason batch mode checks after
                    # its own composition: a sweep composed in-process ends here rather than
                    # raising, and submitting it would spend a generation's compute on a
                    # campaign that was stopped before it had any.
                    if self.state is not None:
                        self.state.raise_if_stopped(
                            f"stopped while composing batch {tag}")
                    self.backend.run_batch(
                        campaign_data, campaign_root=self.campaign_root, batch_tag=tag,
                        runs=reps, options=self.options)
                runs = self._batch_runs(sorted(set(name_by_id.values())))
                self._build_batch_tables(tag, runs)
                derived = self._run_postprocessing(tag, batch_id, runs)
                frames = {table: rows.to_pandas() for table, rows in derived.items()}

                for ps in group:
                    if ps.id in recorded:
                        take_recorded(ps)
                        continue
                    config_name = name_by_id.get(ps.id)
                    if config_name is None:
                        # Composition itself failed for this param set (see
                        # Compose._resolve_names) -- no config_dir was ever produced, so
                        # there is nothing to evaluate or run. Record it for visibility
                        # and leave it out of `evaluations`: every strategy this campaign
                        # can use tolerates a shorter list than it asked for.
                        self.store.record_unit(
                            batch_id=batch_id, paramset_id=ps.id, config_name="",
                            params=ps.values, objectives={}, measures={},
                            n_samples=0, status="composition_failed", result_dir="",
                            n_reps=reps)
                        unrunnable["composition_failed"] += 1
                        continue
                    config_dir = Path(self.campaign_root) / config_name
                    result_dir = os.path.relpath(config_dir, self.campaign_root)
                    try:
                        ev = self.evaluator.evaluate(config_dir, ps,
                                                     _rows_of(frames, config_name))
                    except NoSampleError as exc:
                        # The cell ran but produced nothing measurable -- every run lost to
                        # infrastructure (container bringup, a crash before recording started)
                        # rather than to the system under test. Treated exactly like an
                        # unrealizable draw above: recorded and left out of `evaluations`,
                        # which every strategy tolerates. Aborting instead discarded up to 49
                        # completed batches over one cell, and scoring a fallback 0.0 instead
                        # would be a fabricated observation -- the extractor is right to refuse
                        # both, so the framework has to be the one that carries on.
                        #
                        # Only this type is caught. Any other exception is an extractor defect
                        # and must still abort, or a broken objective goes unnoticed -- the
                        # exact failure NoSampleError's docstring records.
                        logger.warning("Batch %d: %s produced no measurable sample, "
                                       "recorded and skipped: %s", batch_idx, config_name, exc)
                        unit_id = self.store.record_unit(
                            batch_id=batch_id, paramset_id=ps.id, config_name=config_name,
                            params=ps.values, objectives={}, measures={},
                            n_samples=0, status="no_sample", result_dir=result_dir,
                            n_reps=reps,
                            channels=read_config_channels(config_dir))
                        # Unlike composition_failed, these runs HAPPENED: record them so the
                        # cell's failures are visible and counted rather than vanishing with
                        # the evaluation that could not use them.
                        outcomes = read_run_outcomes(config_dir, Path(self.campaign_root))
                        self.store.record_runs(unit_id, outcomes)
                        cfg_failed, cfg_killed, cfg_invalid = _tally_outcomes(outcomes)
                        failed_runs += cfg_failed
                        killed_runs += cfg_killed
                        invalid_runs_count += cfg_invalid
                        unrunnable["no_sample"] += 1
                        continue
                    evaluations.append(ev)
                    unit_id = self.store.record_unit(
                        batch_id=batch_id, paramset_id=ps.id, config_name=config_name,
                        params=ps.values, objectives=ev.objectives, measures=ev.measures,
                        objective_name=self._objective_name,
                        n_samples=ev.n_samples, status="evaluated",
                        result_dir=result_dir, n_reps=reps,
                        channels=read_config_channels(config_dir))
                    outcomes = read_run_outcomes(config_dir, Path(self.campaign_root))
                    self.store.record_runs(unit_id, outcomes)
                    cfg_failed, cfg_killed, cfg_invalid = _tally_outcomes(outcomes)
                    failed_runs += cfg_failed
                    killed_runs += cfg_killed
                    invalid_runs_count += cfg_invalid
        finally:
            # Same tally as batch mode: a trial that ran and failed is invisible in the
            # resultless count, so surface it before the batch's progress is closed out.
            if self.state is not None:
                if failed_runs:
                    logger.warning("Batch %d: %d run(s) did not pass.",
                                   batch_idx, failed_runs)
                if killed_runs:
                    logger.warning("Batch %d: %d run(s) stopped manually.",
                                   batch_idx, killed_runs)
                if invalid_runs_count:
                    logger.warning("Batch %d: %d trial(s) invalidated by the runner.",
                                   batch_idx, invalid_runs_count)
                # Written even when every count is zero, which it was not before: a batch
                # that lost nothing must be distinguishable from one whose verdicts have
                # not been read yet, and both read 0. ``outcomes_counted`` carries that
                # difference, and it can only become true if this runs.
                self.state.update_runs(failed=failed_runs, killed=killed_runs,
                                       invalid=invalid_runs_count,
                                       outcomes_counted=True)
            self._end_batch_progress()
        # What the loop needs if this batch scored nothing: not that it was empty, which it
        # can see, but which of the two ways every cell came back with nothing.
        self._empty_batch_reason = _empty_batch_reason(unrunnable)
        return evaluations

    def _batch_runs(self, config_names) -> list:
        """The ``config/run`` keys of the runs of the configurations a batch ran."""
        from robovast_decode.build import find_runs
        return [run.key for name in config_names
                for run in find_runs(self.campaign_root, config_name=name)]

    def _build_batch_tables(self, tag: str, runs) -> None:
        """Build the tables the search's steps read for the batch's runs, before they run.

        Where the runs ran -- the backend's ``table_builder``, Jobs on a cluster -- or by
        worker processes, never in this thread: a step then reads built tables, and what it
        costs per run is the same in the first batch and the last. Only the runs that lack a
        table are built, so a batch resumed mid-way builds what is missing. A stop during the
        build stops the batch, as one during its postprocessing does.
        """
        if not self.postprocessing:
            return
        from robovast.common.config_plugins import ensure_plugins_importable
        from robovast.results_processing.campaign_tables import build_batch_tables
        from robovast.results_processing.postprocessing import tables_read
        ensure_plugins_importable(self.vast_dir)
        tables, undeclared = tables_read(self.postprocessing, self.vast_dir)
        if undeclared:
            logger.info("Batch %s: %s do(es) not say which tables it reads, so every table "
                        "the batch's runs' records give is built", tag, ", ".join(undeclared))
        should_stop = stop_checker(self.state, scope=STOP_RUNS)
        build_batch_tables(
            self.campaign_root, runs, tables,
            table_builder=self.backend.table_builder(self.campaign_root,
                                                     should_stop=should_stop),
            should_stop=should_stop,
            output=lambda line: logger.info("Batch %s: %s", tag, line))
        if self.state is not None:
            self.state.raise_if_stopped(f"stopped during the table build of batch {tag}")

    def _run_postprocessing(self, tag: str, batch_id: int, runs) -> dict:
        """Run search.postprocessing over the batch's *runs*; ``{table: rows}`` it derived.

        Each step hands its rows over (``derive``) and reads the batch's tables, built
        before it (:meth:`_build_batch_tables`); what they handed is kept as the batch's
        trace (:mod:`robovast.search.trace`) and is what the extractor scores. A step's
        ``rosbags_*`` entries are the decoder's configuration, recorded when the campaign's
        config was frozen. *tag* names the batch in the log and in the trace.
        """
        if not self.postprocessing:
            return {}
        # Make the workspace's `plugins:` importable here: compose staged them into
        # <vast_dir>/.robovast_plugins/ but only led sys.path in its *subprocess*.
        from robovast.common.config_plugins import ensure_plugins_importable
        ensure_plugins_importable(self.vast_dir)
        # Imported lazily to avoid importing the results_processing stack unless a search
        # actually configures postprocessing.
        from robovast.results_processing.postprocessing import derive_batch
        from robovast.search.trace import write_trace
        ok, rows, steps = derive_batch(
            self.postprocessing, self.campaign_root, self.vast_dir, runs,
            output=logger.info,
            # The RUNS scope: this is part of a batch of the search, so the stop that ends
            # the runs ends it too.
            should_stop=stop_checker(self.state, scope=STOP_RUNS))
        if not ok:
            logger.warning("Batch postprocessing (%s) failed; this batch's metrics will be "
                           "missing and the extractor will say so", tag)
        # A batch whose scoring was cut is a batch cut mid-way: the same verdict as a run cut
        # mid-batch, and it keeps the loop from scoring a generation whose metrics were never
        # derived.
        if self.state is not None:
            self.state.raise_if_stopped(f"stopped during the postprocessing of batch {tag}")
        # The rows an interrupted run of the batch scored its recorded cells on stay theirs.
        scored = {row["config_name"] for row in self.store.units(batch_id)
                  if row["status"] != "recalled" and row["config_name"]}
        write_trace(self.campaign_root, tag, batch_id, rows, steps, scored=scored)
        return rows



# -- builders ---------------------------------------------------------------

def _check_reasked(unfinished, batch_idx, proposed, param_sets) -> None:
    """Raise unless re-asking the interrupted batch *unfinished* proposed what it recorded.

    A seeded strategy replayed through the complete batches proposes the same cells again.
    One that does not would finish the batch with another batch's cells.
    """
    ids = {ps.id for ps in param_sets}
    problems = []
    if unfinished.idx != batch_idx:
        problems.append(f"it is batch {unfinished.idx}, but {batch_idx} batch(es) precede it")
    if unfinished.asked is not None and unfinished.asked != len(proposed):
        problems.append(f"it proposed {unfinished.asked} parameter set(s), the re-ask "
                        f"{len(proposed)}")
    stray = sorted((set(unfinished.units) | unfinished.recalled) - ids)
    if stray:
        problems.append(f"it recorded cell(s) the re-ask did not propose: {', '.join(stray)}")
    if problems:
        raise RuntimeError(f"Cannot finish interrupted batch {unfinished.idx}: "
                           + "; ".join(problems))


def _chain_postprocessing(backend: ExecutionBackend, campaign_root: str,
                          campaign_id: str, state=None,
                          options: "RunOptions | None" = None) -> None:
    """Run analysis postprocessing for a cluster campaign, when the caller asked for it.

    Called from the builders' ``finally`` **after the store is closed** (so
    ``campaign.db`` is flushed — the ``runs`` table reads it) and **before**
    :func:`_finalize`. It runs in this process, beside the campaign on the results volume.

    Opt-in via ``RunOptions.postprocess`` (set by ``create_campaign(postprocess=True)``)
    and a no-op otherwise. This is an **option, not an env var**, because the service
    drives many campaigns concurrently in one process — a process-global env could not
    tell them apart. Best-effort: a failure is surfaced on the status channel but never
    loses the campaign's results.
    """
    options = options or RunOptions()
    if not options.postprocess:
        return
    if state is not None:
        state.set_phase(Phase.POSTPROCESSING)
    try:
        from robovast.execution.control_server import stage_output_callback
        from robovast.results_processing.postprocessing import run_postprocessing
        ok, message = run_postprocessing(
            results_dir=os.path.dirname(os.path.normpath(campaign_root)),
            campaign=os.path.basename(os.path.normpath(campaign_root)),
            # Publishes each step's line as the live ``stage`` marker: this phase has no run
            # counter, so its narration is all a reader has to tell a long step from a stuck
            # one.
            output_callback=stage_output_callback(state, logger.info),
            # A stop reaches this phase through the same flag the run loop reads.
            should_stop=stop_checker(state),
            # Where the runs ran builds the tables, while the campaign still holds its
            # calibration: a cluster in parts, one Job each.
            table_builder=backend.table_builder(campaign_root, stop_checker(state)),
        )
        logger.info("Analysis postprocessing: %s", message)
        if state is not None:
            if ok:
                # Success must transition off "postprocessing"; otherwise the
                # phase (and the webui monitor) stays stuck there — run() set
                # "finished" before this finally-block chained postprocessing,
                # and only the failure branch below moved it since. Mirrors the
                # local path in ClusterService._postprocess.
                from robovast.results_processing.postprocessing import \
                    campaign_defines_postprocessing
                if campaign_defines_postprocessing(campaign_root):
                    state.update(postprocessed=True)
                state.update(postprocessing_error=None)
                state.set_phase(Phase.FINISHED)
            else:
                # The runs finished — postprocessing is a separate step, so a
                # postprocessing failure keeps ``phase == finished`` (the runs are
                # the deliverable) and records the reason on its own field, distinct
                # from a run failure (``phase == failed``). Re-run corrects it.
                #
                # A cancellation lands here too, and is worded as one: the campaign's runs
                # all finished and their results are complete, so it is not ``stopped``
                # either -- what is missing is the derived data, which is exactly what
                # ``postprocessing_error`` says and a re-run supplies. Told apart by the
                # flag rather than by the message, so both stages' wordings are covered
                # without either of them becoming a contract.
                cancelled = state.postprocessing_stop_requested
                state.update(postprocessing_error=message, postprocessed=False)
                state.set_phase(Phase.FINISHED, stage=(
                    message if cancelled else f"postprocessing failed: {message}"))
            # The durable outcome record is written once by _finish_campaign after
            # both share and postprocessing have run, so a single outcome.json carries
            # phase=finished + share_error + postprocessing_error (and covers the
            # postproc-off / share-only cases too).
    except Exception as e:  # pylint: disable=broad-except
        # A clean failure (an unreachable cluster, a bad config) states its cause and
        # its remedy in the message; the traceback would only bury it. Genuine bugs
        # still carry one — that is what ``include_traceback`` distinguishes.
        logger.warning("Analysis postprocessing failed: %s", e,
                       exc_info=getattr(e, "include_traceback", True))
        if state is not None:
            state.update(postprocessing_error=failure_detail(e), postprocessed=False)
            state.set_phase(Phase.FINISHED, stage="postprocessing failed")


def _finalize(backend: ExecutionBackend, campaign_root: str) -> None:
    """Run the backend's campaign finalize hook, best-effort.

    Called from the builders' ``finally`` after the store is closed (so
    ``campaign.db`` is fully flushed). Never masks an in-flight exception.
    """
    try:
        backend.finalize_campaign(campaign_root)
    except Exception:  # pylint: disable=broad-except
        logger.warning("Campaign finalize hook failed", exc_info=True)


#: Statuses that are not a verdict about the system under test, and so are counted apart
#: from ``failed`` everywhere. ``killed``: an operator stopped the job by hand.
#: ``invalid``: the runner threw the trial away because a container it depended on crashed
#: under it. Folding either into ``failed`` would report an intervention or an
#: infrastructure fault as evidence against the thing being measured.
NOT_A_VERDICT = ("killed", "invalid")


def _rows_of(frames: dict, config_name: str) -> dict:
    """``{table: DataFrame}`` of the batch's *frames* for one configuration's runs: what the
    extractor scores that configuration from."""
    return {table: frame[frame["config_name"] == config_name].reset_index(drop=True)
            for table, frame in frames.items()}


def _tally_outcomes(outcomes) -> tuple[int, int, int]:
    """``(failed, killed, invalid)`` over one config's run outcomes.

    One definition, shared by batch and search mode, so the two cannot come to disagree
    about what counts as a failure. ``killed`` and ``invalid`` are counted apart and
    deliberately kept **out** of ``failed`` (see :data:`NOT_A_VERDICT`): neither is a
    verdict about the system under test, so folding them in would report a human
    intervention or a crashed sidecar as a trial failure in the live status, the
    notification, and every reader downstream of them.
    """
    killed = sum(1 for o in outcomes if o.get("status") == "killed")
    invalid = sum(1 for o in outcomes if o.get("status") == "invalid")
    failed = sum(1 for o in outcomes
                 if o.get("status") not in ("passed",) + NOT_A_VERDICT)
    return failed, killed, invalid


def outcome_summary(snap) -> tuple[str, bool]:
    """One line describing what a finished campaign actually produced, and whether it
    is degraded.

    Built here rather than at each reader because "did this campaign succeed?" cannot
    be answered from ``phase`` alone — a campaign whose trials all passed but whose
    postprocessing failed stays ``finished`` with no CSVs and nothing queryable. A channel
    answering from ``phase`` alone reports that as a clean success.
    """
    runs = snap.runs
    parts = [f"{runs.completed}/{runs.total} runs"]
    if runs.failed:
        parts.append(f"{runs.failed} failed trial(s)")
    # A killed run delivered nothing, so it is already inside ``no_result``. Naming both
    # in full would report the same run twice, in two different vocabularies — so the
    # resultless count is the ones nobody chose to end, and the kills are named as such.
    if runs.killed:
        parts.append(f"{runs.killed} stopped manually")
    unexplained = max(0, runs.no_result - runs.killed)
    if unexplained:
        parts.append(f"{unexplained} without result")
    # A manual kill still degrades the campaign: it delivered fewer usable runs than it
    # was asked for, and whoever reads this later is not necessarily whoever killed it.
    degraded = bool(runs.failed or runs.no_result)
    if snap.postprocessing_error:
        parts.append(f"POSTPROCESSING FAILED ({snap.postprocessing_error}) — "
                     "no CSVs, nothing queryable")
        degraded = True
    elif snap.postprocessed:
        parts.append("postprocessed")
    if snap.share_error:
        parts.append(f"upload-to-share failed ({snap.share_error})")
        degraded = True
    return ", ".join(parts), degraded


def publish_terminal_phase(state) -> None:
    """Mark the campaign over — once.

    Idempotent by the terminal test, because the stop and failure paths and
    ``_chain_postprocessing``'s failure branches already published one, each carrying a
    ``stage`` string that a blanket re-set would wipe.
    """
    if state is not None and not is_terminal(state.snapshot().phase):
        state.set_phase(Phase.FINISHED)


def end_campaign(campaign_id: str, state, notifier=None) -> None:
    """End a campaign exactly once: terminal phase, heartbeat off, one notification.

    Called by whichever scope is **outermost** for the campaign, and only by it — see
    ``RunOptions.finalize_phase``. ``run()`` does not publish ``finished`` when it
    returns, because share and postprocessing still have to happen; the campaign is over
    when this runs and not before.

    Callers run it from a ``finally``: a campaign left non-terminal would block every
    waiter until its timeout, which is a worse failure than an early ``finished``.
    """
    publish_terminal_phase(state)
    if notifier is None:
        return
    notifier.stop_heartbeat()
    if state is None:
        return
    snap = state.snapshot()
    if snap.phase == Phase.STOPPED:
        notifier.stopped(outcome_summary(snap)[0])
    elif snap.phase in (Phase.FAILED, Phase.CRASHED):
        # The recorded error, not an exception in scope here: this path also carries
        # failures that happened *before* the controller ran at all — an image build
        # that could not resolve — which would otherwise go unannounced entirely.
        notifier.failed(snap.error or snap.stage or "no reason recorded")
    else:
        summary, degraded = outcome_summary(snap)
        notifier.finished(summary, degraded=degraded)


def _finish_campaign(backend: ExecutionBackend, campaign_root: str, campaign_id: str,
                     state, options: "RunOptions | None", notifier=None) -> None:
    """The builders' ``finally`` tail: chain postprocessing, finalize-upload, then end.

    Postprocessing and the finalize upload are skipped when a cooperative **stop** was
    requested: on Ctrl+C the cluster storage tunnel is torn down with the process
    group, so a download/postprocess/upload here would only fail noisily against a dead
    endpoint. A stopped campaign's per-run results were already uploaded by its jobs, so
    there is nothing to salvage. The campaign is still *ended* — a stop that reported
    nothing was indistinguishable from a campaign still running.

    ``end_campaign`` runs from a ``finally`` and only when this tail is the campaign's
    outermost scope (``RunOptions.finalize_phase``). A caller that sets it false
    ends the campaign itself, after the postprocessing it runs once this returns.
    """
    options = options or RunOptions()
    # Read the verdict *before* any step of this tail can move the phase: the share step
    # below advances it to `sharing`, so a check made after it found a failed campaign no
    # longer saying so — and postprocessing then ran on the incomplete campaign root and
    # raised "no .vast under _config" over the real failure. The verdict is a fact about
    # the run that reached this finally; it must not depend on what the tail does next.
    before = state.snapshot() if state is not None else None
    failed = before is not None and before.phase == Phase.FAILED
    try:
        if state is not None and state.stop_requested:
            logger.info(
                "Campaign %s stopped — skipping postprocessing and finalize upload.",
                campaign_id)
            return
        if options.upload_to_share:
            _share_campaign(backend, campaign_root, options, state, notifier)
            # Hand the phase back: the share step borrows `sharing`, and a failed
            # campaign has to keep saying so. `end_campaign` reads the phase to pick the
            # campaign's one notification, and `publish_terminal_phase` treats a
            # non-terminal `sharing` as "not over yet" — so a failure that also uploaded
            # was announced as finished, with a summary of the runs it never produced.
            if failed and state is not None:
                # With the stage it had: a phase change clears the stage, and here that
                # stage is the failure's own reason line.
                state.set_phase(Phase.FAILED, stage=before.stage)
        # A failed campaign (run() set Phase.FAILED before re-raising into this finally)
        # never finished projecting its results, so campaign_root is missing pieces
        # postprocessing needs — e.g. _config/*.vast. Running it anyway only raises a
        # second, misleading error ("no .vast under _config") that masks the real failure.
        # Skip only the derived-data step; _finalize still runs below so the failure
        # outcome is published (as does _record_campaign_failure).
        if failed:
            logger.info("Campaign %s failed — skipping analysis postprocessing.",
                        campaign_id)
        else:
            _chain_postprocessing(backend, campaign_root, campaign_id, state, options)
            # End the campaign *before* recording, so the record carries its final
            # phase — but only when this tail owns the ending. When it does not (the
            # local service runs postprocessing after this returns), the record is
            # deliberately written non-terminal: a campaign that is not over must not
            # leave behind a record saying it is, and whoever does end it rewrites this.
            if options.finalize_phase:
                publish_terminal_phase(state)
            # Persist the terminal outcome once, after both share and postprocessing, so
            # a single _execution/outcome.json carries phase=finished + share_error +
            # postprocessing_error. Without this a cleanly-finished (or finished-but-a-
            # post-step-failed) cluster campaign has no durable record and a stateless
            # service reconstructs it as unknown after the driver is gone. A run failure
            # (Phase.FAILED, handled above) is recorded by _record_campaign_failure.
            if state is not None:
                _record_controller_outcome(campaign_root, campaign_id, state, backend)
        _finalize(backend, campaign_root)
        # After the finalize upload, not before: where the durable home is a store,
        # the data postprocessing derived reaches that home in the upload above, so a total
        # taken earlier would under-report exactly the artifacts the campaign was
        # postprocessed to produce. Skipped for a failed campaign, which never finished
        # projecting its results -- a partial tree's size is a number that invites the wrong
        # conclusion, and `None` already says "not recorded".
        if not failed:
            _record_results_size(backend, campaign_root, campaign_id, state)
    finally:
        if options.finalize_phase:
            end_campaign(campaign_id, state, notifier)


def _record_results_size(backend: ExecutionBackend, campaign_root: str, campaign_id: str,
                         state) -> None:
    """Measure the campaign's results once and make the figure durable.

    Here rather than on every read: a campaign is displayed far more often than it ends, and
    the alternative -- enumerating the results whenever someone opens the campaign -- pays a
    walk that grows with the campaign in order to tell each viewer the same number.

    Re-writes ``outcome.json`` (a second, kilobyte-sized write of a record already produced
    above) because the measurement can only run once the finalize upload has happened, and
    the record is what carries the figure to a service that no longer has this driver.

    Best-effort throughout: a size is a convenience, and no part of it may cost a campaign
    that has otherwise finished.
    """
    if state is None:
        return
    try:
        total = backend.campaign_results_bytes(campaign_root)
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not measure the results size of %s", campaign_id,
                       exc_info=True)
        return
    if total is None:
        return
    state.update(results_bytes=total)
    _record_controller_outcome(campaign_root, campaign_id, state, backend)


def _share_campaign(backend: ExecutionBackend, campaign_root: str,
                    options: "RunOptions", state, notifier=None) -> None:
    """Produce the upload-to-share artifact, **before** postprocessing.

    Runs the backend's ``share_campaign`` hook (local: tar.gz on disk; cluster:
    streamed to the share provider). Called here, the shared archive is the minimal,
    untouched campaign — postprocessing only *adds* derived data, which stays out of
    the share — and the backend names it ``raw`` because that is what it finds on
    disk. Best-effort: a share failure is logged but never loses the campaign nor
    blocks postprocessing/finalize.

    The ``sharing`` phase is **borrowed**: this step publishes it for the length of the
    upload and the caller hands the campaign's own phase back (see
    :func:`_finish_campaign`). A failed campaign that also uploads must not stop saying
    it failed while it does.
    """
    try:
        if state is not None:
            state.set_phase(Phase.SHARING)
        backend.share_campaign(campaign_root, options,
                               progress_callback=make_upload_progress_cb(state))
    except ShareStopped as e:
        # The operator's own doing, so it is recorded as a cancellation and announced as
        # one: filing a deliberate act under faults sends whoever reads it looking for a
        # fault that is not there. Same field as a failure, because what a reader does
        # next is the same -- re-trigger the share -- and same best-effort contract: the
        # campaign and its results are untouched.
        detail = share_cancelled_detail(backend, e)
        logger.info("Upload-to-share cancelled; continuing with the campaign. %s", detail)
        if state is not None:
            state.update(share_error=detail)
        if notifier is not None:
            notifier.upload_cancelled(detail)
        return
    except Exception as e:  # pylint: disable=broad-except
        # A provider's own refusal (bad credentials, a URL that is not the share, a
        # remote that said no) is self-contained and opts out of the tail via
        # ``include_traceback = False`` — the frames through ``requests`` name nothing
        # its sentence does not, and a stack here reads as a crash rather than as the
        # configuration answer it is. Anything else is a bug and keeps its traceback.
        detail = failure_detail(e)
        logger.warning("Upload-to-share failed; continuing with the campaign.\n%s",
                       detail, exc_info=getattr(e, "include_traceback", True))
        # Record the reason on its own field (not swallowed) so it survives to the
        # durable outcome _finish_campaign writes and can be re-triggered from disk
        # (service run_share). The phase is left for postprocessing/finalize to set —
        # a share failure keeps the campaign finished, it is not a run failure.
        if state is not None:
            state.update(share_error=detail)
        return
    if state is not None:
        state.update(share_error=None)
    if notifier is not None:
        # The resolved provider isn't in scope here; the configured share type is what
        # the service was handed via env (ROBOVAST_SHARE_TYPE), the same name as the
        # provider's ``SHARE_TYPE``.
        notifier.uploaded(os.environ.get("ROBOVAST_SHARE_TYPE") or "share")


def _required_backend(backend) -> ExecutionBackend:
    """The backend a campaign runs on, which every caller names.

    There is no default: a campaign's runs happen wherever its backend puts them, and
    a driver that silently picked one would launch onto a backend nobody chose.
    """
    if backend is None:
        raise ValueError("a campaign needs an execution backend; none was given")
    return backend


def share_cancelled_detail(backend, stopped: ShareStopped) -> str:
    """Discard a cancelled upload's partial artifact; return what to record.

    The cleanup is the reason this is not just a message. A cancelled upload leaves a
    truncated archive behind, and a truncated archive "uploads, lists and downloads
    exactly like a good one, and only fails at the far end" -- the very shape
    ``ExecutionBackend.share_campaign`` refuses to put on a share. So the partial is
    removed, and where the provider cannot remove it the sentence **names the object it
    left** rather than reporting a clean cancellation over a share that now holds a
    half-written campaign.
    """
    detail = str(stopped)
    if not stopped.object_name:
        return detail
    try:
        note = backend.discard_partial_share(stopped.object_name)
    except Exception as e:  # noqa: BLE001 - the cancellation is the news, not this
        # Reported, never raised: a cleanup that failed must not turn a cancellation into
        # an error. Worded as uncertainty because that is what it is -- the delete may
        # have been refused, or the object may never have been created -- and asserting
        # either would be the kind of wrong answer that looks right.
        logger.warning("Could not discard the partial upload %s: %s",
                       stopped.object_name, e)
        return (f"{detail} — a partial '{stopped.object_name}' may be left on the "
                f"share: {e}")
    return f"{detail} {note}".strip() if note else detail


class UploadProgress:
    """Publishes an upload's progress into ``Status.extra['upload']``.

    Callable as the providers’ ``(bytes_sent, total_bytes)`` ``progress_callback``,
    so it drops into every existing call site unchanged.

    **Two counters, because one cannot answer the question.** A campaign is tarred and
    gzipped straight into the request body, so the compressed length is unknown until
    the last byte — the provider can only ever report bytes *sent* against a total of
    ``0``. What a reader wants is "how far through the campaign am I?", and that is
    knowable: :func:`~robovast.execution.campaign_archive.campaign_source_bytes` gives
    the payload total up front and :meth:`on_member` counts it off as the archiver
    consumes it. So the bar tracks the **source** side and ``sent`` reports the wire
    side beside it — they differ by the compression ratio, which is why both are
    published rather than one being derived from the other.

    Either counter alone still works: with no source total the record carries ``sent``
    and a rate and a reader shows an indeterminate bar.
    """

    def __init__(self, state):
        self._state = state
        # The archiver's writer thread calls `on_member` while the sending thread calls
        # `__call__` -- the whole point of the streamed path is that the two run at once.
        self._lock = threading.Lock()
        self._sent = 0
        self._source_done = 0
        self._source_total = 0
        self._last_t = None
        self._last_sent = 0
        self._last_pct = -1.0
        self._rate = None
        # True when the denominator came from the provider rather than the archiver:
        # then `sent` IS the source counter (the body is a finished file, not a stream
        # being built), so the two must stay in step on every sample.
        self._wire_denominated = False

    def set_source_total(self, total: int) -> None:
        """Declare the payload byte count the archive will be built from."""
        with self._lock:
            self._source_total = max(0, int(total or 0))
            self._publish(force=True)

    def raise_if_stopped(self) -> None:
        """End the upload if its stop scope was set.

        This object is where the check belongs because it is the only thing both live
        loops already call — the archiver's writer thread through :meth:`on_member` and
        the sending thread through :meth:`__call__` — so one poll covers building the
        archive and putting it on the wire. Nothing below here has to know what a campaign
        or a scope is, which is the same reason ``stop_checker`` is a predicate.

        Called from both, so a cancellation lands whichever side is doing the work: a
        local archive write drives only ``on_member``, and a resumable path-based upload
        only ``__call__``.
        """
        if self._state.share_stop_requested:
            raise ShareStopped("upload to share cancelled by stop request")

    def on_member(self, nbytes: int) -> None:
        """Count *nbytes* of campaign payload as consumed by the archiver."""
        self.raise_if_stopped()
        with self._lock:
            self._source_done += max(0, int(nbytes or 0))
            self._publish()

    def __call__(self, sent, total) -> None:
        """The providers’ progress callback: *sent* bytes on the wire so far."""
        self.raise_if_stopped()
        with self._lock:
            self._sent = sent
            # A provider that knows its total (the path-based, resumable upload) has a
            # denominator of its own; adopt it when the source side has none.
            if total and (self._wire_denominated or not self._source_total):
                self._wire_denominated = True
                self._source_total = total
                self._source_done = sent
            self._publish(final=bool(total) and sent >= total)

    def finish(self) -> None:
        """Publish the true final numbers, unthrottled.

        Needed because the two counters do not end together: the source side hits 100%
        when the archiver has read the last file, while bytes keep going out for as long
        as the compressor's buffer takes to drain. Every sample after that has neither a
        percentage advance nor (on a short upload) half a second behind it, so it is
        throttled away — leaving a record that says 100% and ``0 B sent``. Called by the
        backends once the transfer has actually returned.
        """
        with self._lock:
            self._publish(force=True)

    def _percent(self):
        if self._source_total <= 0:
            return None
        return min(100.0, self._source_done / self._source_total * 100.0)

    def _publish(self, *, force: bool = False, final: bool = False) -> None:
        now = time.time()
        pct = self._percent()
        # Throttle on whichever signal exists. A `sent < total` condition would be
        # false for every sample on the streamed path (total always 0), so nothing
        # would be throttled and a large campaign would publish a status update per
        # chunk.
        # Landing on 100% is never throttled: the bar's last frame is the one a reader
        # is most likely to be looking at, and a transfer that stops at 97% reads as one
        # that stopped.
        if pct is not None and self._last_pct < 100.0 <= pct:
            final = True
        if not force and not final and self._last_t is not None:
            advanced = pct is not None and pct - self._last_pct >= 1.0
            if not advanced and now - self._last_t < 0.5:
                return
        # Only re-derive the rate when the wire counter actually moved: `on_member`
        # samples advance the source side while `sent` stands still, and dividing that
        # zero delta by the elapsed time would report a stalled transfer.
        if self._last_t is not None and now > self._last_t and self._sent > self._last_sent:
            self._rate = (self._sent - self._last_sent) / (now - self._last_t)
            self._last_sent = self._sent
        self._last_t = now
        if pct is not None:
            self._last_pct = pct
        self._state.update(extra={"upload": {
            "sent": self._sent,
            # The same value as `source_total`, for a reader that takes one denominator.
            # The explicit pair below says what it counts.
            "total": self._source_total,
            "source_done": self._source_done,
            "source_total": self._source_total,
            "percent": pct,
            "rate": self._rate,
            "updated_at": now,
        }})


def make_upload_progress_cb(state):
    """Return an :class:`UploadProgress` for *state*, or ``None`` with no control channel.

    A fresh one per upload attempt, so its rate baseline resets on a retry.
    """
    if state is None:
        return None
    return UploadProgress(state)


def _install_plugins(vast_file, campaign_config, campaign_root: str, state) -> None:
    """Install the campaign's declared ``plugins:`` as a distinct, logged phase.

    A no-op when the campaign declares no plugins (its phase flow is unchanged).
    Otherwise the phase advances to ``plugin install`` and pip's output streams live into
    ``<campaign>/_execution/plugin_install.log`` — served under the campaign log's PLUGIN
    INSTALL divider, the same per-phase pattern as ``variation``/``postprocessing`` — so
    the install is observable rather than a blank "starting", and its log rides the
    campaign into the object store / a re-run like every other phase file.

    Materialize-only (``add_to_path=False``): the packages land in
    ``.robovast_plugins/`` (and travel with the campaign to the pods and a re-run),
    while importing them onto ``sys.path`` stays in the isolated compose subprocess and
    never pollutes the long-lived service process. Composition later finds them already
    installed (marker hit) and only adjusts ``sys.path`` there.

    A stop ends the install rather than waiting for it: this phase is pip cloning
    repositories, and it is where a stop requested during a launch most often lands.
    """
    specs = list(getattr(campaign_config, "plugins", None) or [])
    if not specs:
        return
    vast_dir = os.path.dirname(os.path.abspath(vast_file))
    if state is not None:
        state.set_phase(Phase.PLUGIN_INSTALL)
    handler = None
    try:
        handler = add_campaign_log_handler(
            os.path.join(campaign_root, "_execution", "plugin_install.log"))
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not open plugin_install.log; continuing without it.",
                       exc_info=True)
    try:
        from robovast.common.config_plugins import ensure_workspace_plugins
        ensure_workspace_plugins(vast_dir, specs, add_to_path=False,
                                 should_stop=stop_checker(state, scope=STOP_RUNS))
    finally:
        remove_campaign_log_handler(handler)


def run_search_campaign(vast_file, campaign_config, results_dir, runs,
                        config_filter=None,
                        backend: ExecutionBackend | None = None,
                        options: RunOptions | None = None, campaign_id=None, state=None,
                        notifier=None, description="", created_by="", origin=None):
    """Build and run a search campaign. Requires ``campaign_config.search``.

    ``config_filter`` exists here only to be **refused**. A search names its
    configurations after parameter sets it has not drawn yet, so there is nothing
    for a glob to select — and a launch path that accepts the filter and silently
    drops it turns the documented "pilot one configuration before the full sweep"
    into a launch of the entire search budget. Failing is the point; ``pilot`` below
    is the affordance that actually works here.
    """
    from robovast.search.compose import Compose
    from robovast.search.evaluator import Evaluator
    from robovast.search.repetitions import build_repetition_policy
    from robovast.search.stages import evaluation_objectives, initial_point, stages_of
    from robovast.search.stopping import build_stop_conditions
    from robovast.search.strategy import build_strategy

    search_cfg = campaign_config.search
    if search_cfg is None:
        raise ValueError("run_search_campaign called without a 'search' block")
    if config_filter:
        raise CampaignConfigError(
            f"config_filter ({config_filter!r}) does not apply to a search campaign: "
            "its configurations are generated from parameter sets the strategy draws "
            "at run time, so there are no configuration names to match before it "
            "starts. To run a small pilot of a search, reduce 'search.per_batch' and "
            "'search.budget' in the .vast (e.g. per_batch: 1, budget: [{batches: 1}]).")

    vast_dir = os.path.dirname(os.path.abspath(vast_file))
    runs = runs if runs is not None else campaign_config.execution.runs
    campaign_id = campaign_id or campaign_id_for(campaign_config)
    be = _required_backend(backend)
    opts = options or RunOptions()
    _preflight_upload_to_share(be, opts)
    # Install declared plugins first, as their own logged phase (no-op if none), before
    # the search loop composes its first batch.
    _install_plugins(vast_file, campaign_config,
                     os.path.join(results_dir, campaign_id), state)
    # One notifier drives the whole campaign: the controller fires the lifecycle
    # events, and _finish_campaign (outside the controller) fires `uploaded`.
    notifier = notifier or Notifier.from_env(campaign_id)
    stages = stages_of(search_cfg)

    def stage_factory(stage_cfg):
        return (build_strategy(stage_cfg, vast_dir), build_stop_conditions(stage_cfg),
                build_repetition_policy(stage_cfg.repetitions, stage_cfg.search_space, runs))

    # Every stage's strategy is built once over its declared space before the first runs, so
    # a stage the campaign could not reach is refused now, not after the stages before it.
    for stage in stages:
        build_strategy(stage.config, vast_dir)
    store = CampaignStore(os.path.join(results_dir, campaign_id, STORE_FILENAME))
    controller = CampaignController(
        campaign_id=campaign_id, results_dir=results_dir, runs=runs,
        backend=be, options=opts,
        store=store, campaign_config_dump=campaign_config.model_dump(),
        vast_dir=vast_dir,
        # Scored once on every objective a stage reads: a cell may be recalled by a later
        # stage that re-proposes it.
        evaluator=Evaluator(search_cfg.model_copy(
            update={"objectives": evaluation_objectives(search_cfg)}), vast_dir),
        compose=Compose(vast_file, image_project=opts.image_project,
                        image_project_tag=opts.image_project_tag,
                        image_pins=_replayed_pins(opts),
                        should_stop=stop_checker(state, scope=STOP_RUNS)),
        postprocessing=search_cfg.postprocessing,
        stages=stages, stage_factory=stage_factory,
        initial_point=initial_point(search_cfg),
        state=state, notifier=notifier,
        description=description, created_by=created_by, origin=origin)
    try:
        return controller.run()
    finally:
        store.close()
        _campaign_root = os.path.join(results_dir, campaign_id)
        # After store.close() (campaign.db flushed, which the `runs` table is built
        # from) and before _finalize, so the campaign is finalised with its tables.
        _finish_campaign(be, _campaign_root, campaign_id, state, opts, notifier)


def _record_controller_failure(campaign_root, campaign_id, state, exc, backend):
    """Durably record *why* the controller failed, then leave it queryable.

    Writes ``_execution/outcome.json`` (the terminal ``Status`` with ``error``) and
    uploads it — plus ``controller.log`` if present — to the object store, because
    the normal ``_finalize`` upload is skipped when the failure precedes it (e.g. an
    early config-expansion crash). Best-effort: recording a failure must never mask
    the original one.
    """
    from robovast.execution.control_server import ControllerState, failure_detail

    detail = failure_detail(exc)
    if state is None:
        state = ControllerState()
        state.update(campaign_id=campaign_id)
    state.update(error=detail)
    state.set_phase(Phase.FAILED)
    _record_controller_outcome(campaign_root, campaign_id, state, backend)


def _record_controller_outcome(campaign_root, campaign_id, state, backend):
    """Durably record the campaign's current terminal ``Status``.

    Writes ``_execution/outcome.json`` from the live ``state`` — whatever phase it holds
    (``failed`` for a crash, ``stopped`` for a cooperative stop) — so a service that no
    longer has this driver resolves the terminal state from the campaign directory.
    Best-effort: never masks the caller's flow.
    """
    del backend
    from robovast.common import campaign_data

    try:
        campaign_data.write_execution_outcome(campaign_root, state.snapshot())
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not write outcome.json for %s", campaign_id, exc_info=True)


def filter_configs_by_name(configs, config_filter):
    """Select campaign configs whose expanded name matches ``config_filter``.

    ``config_filter`` is one or more comma-separated globs, and a config is selected when
    any of them matches its expanded variation name (e.g. ``config1-1-1-1``), so a bare
    config-block name like ``config1`` matches nothing — use ``config1*`` to select the
    whole block, or ``config1-1-1-1,config2-*`` to pick several.

    Raises ``CampaignConfigError`` listing the available config names when nothing
    matches, so a typo is reported with actionable choices (and no stack trace).
    """
    import fnmatch

    patterns = [p.strip() for p in config_filter.split(",") if p.strip()]
    matched = [c for c in configs
               if any(fnmatch.fnmatchcase(c["name"], p) for p in patterns)]
    if not matched:
        available = "\n".join(f"  - {c['name']}" for c in configs)
        raise CampaignConfigError(
            f"No configs matched pattern '{config_filter}'.\n"
            f"Available configs:\n{available}")
    return matched


def _replayed_pins(opts: RunOptions) -> "dict | None":
    """The digests composition resolves ``family:`` refs to, or ``None`` to resolve them.

    A replay's (``RunOptions.images_fixed``) recorded container digests: it runs the bytes its
    source ran, and a ``family:`` ref resolved from the project and tag would name whatever was
    pushed since. A fresh launch composes from its project, and its digests are fixed after.
    """
    return dict(opts.images) if opts.images_fixed else None


def _variation_progress(state):
    """A composition ``progress_update_callback`` that logs each line to ``variation.log`` and
    publishes composition's step counter as ``Status.variation``."""
    from robovast.client.status import StepProgress
    from robovast.common.config_generation import parse_composition_step

    def _callback(line):
        variation_logger.info(line)
        step = parse_composition_step(line)
        if step is not None and state is not None:
            state.update(variation=StepProgress(done=step[0], total=step[1]))
    return _callback


def build_campaign_data(vast_file, output_dir, config_filter=None,
                        progress_update_callback=None, image_project=None,
                        image_project_tag=None, should_stop=None, image_pins=None):
    """Generate the batch campaign data and apply the optional ``--config`` filter.

    Shared by :func:`run_batch_campaign` and the host-side ``cluster run``
    pre-flight check so both select configs through exactly the same code path.
    Raises ``CampaignConfigError`` if the vast-file yields no configs or the filter
    matches none (the message lists the available config block names).

    *progress_update_callback* receives the composition narrative (and the
    isolated-plugin subprocess output it forwards); :func:`run_batch_campaign`
    routes it to ``variation.log`` while the host-side pre-flight leaves it ``None``.

    *image_project* / *image_project_tag* select the project this campaign's RoboVAST
    family images resolve from; ``None`` means the process environment's. A run passes
    the campaign's own (see :class:`~robovast.execution.backends.RunOptions`) — the
    pre-flight leaves them unset, since it only counts configs.

    *should_stop* ends a composition the campaign no longer needs; the pre-flight, which
    composes for a caller waiting on the answer, leaves it unset.

    *image_pins* are a replay's recorded digests (see :func:`_replayed_pins`), which its
    ``family:`` refs resolve to instead of *image_project*.
    """
    from robovast.common.config_generation import generate_scenario_variations

    campaign_data = generate_scenario_variations(
        variation_file=vast_file, progress_update_callback=progress_update_callback,
        output_dir=output_dir, image_project=image_project,
        image_project_tag=image_project_tag, should_stop=should_stop,
        image_pins=image_pins)
    if not campaign_data["configs"]:
        raise CampaignConfigError("No configs found in vast-file")
    if config_filter:
        campaign_data["configs"] = filter_configs_by_name(
            campaign_data["configs"], config_filter)
    return campaign_data


def _preflight_upload_to_share(backend: ExecutionBackend, opts: RunOptions) -> None:
    """Reject a misconfigured ``--upload-to-share`` before the campaign starts.

    Run *before* the store/controller and the ``finally: _finish_campaign`` tail are
    set up, so a raise here is a clean pre-start failure — no half-built campaign, no
    finish-tail work on nothing — surfaced as ``CampaignConfigError`` to the caller.
    """
    if opts.upload_to_share:
        backend.preflight_upload_to_share()


def run_batch_campaign(vast_file, campaign_config, results_dir, runs, config_filter=None,
                       backend: ExecutionBackend | None = None,
                       options: RunOptions | None = None, campaign_id=None, state=None,
                       notifier=None, description="", created_by="", origin=None):
    """Build and run a batch campaign (no ``search:`` block)."""
    vast_dir = os.path.dirname(os.path.abspath(vast_file))
    runs = runs if runs is not None else campaign_config.execution.runs
    campaign_id = campaign_id or campaign_id_for(campaign_config)
    # Resolved before composition, not after: the image family's project is an input to
    # composition (it is what ``family:`` refs resolve against), so the defaulting cannot
    # wait until the backend is picked further down.
    opts = options or RunOptions()

    with tempfile.TemporaryDirectory(prefix="robovast_batch_") as tmp:
        # Capture the variation (config-generation) phase into its own phase file,
        # which the unified campaign log serves under the VARIATION divider. The
        # handler is thread-isolated (same worker thread as the composition), so
        # concurrent service campaigns keep separate variation.log files. It is
        # attached only around composition — the run phase writes controller.log.
        campaign_root = os.path.join(results_dir, campaign_id)
        # Install declared plugins first, as their own logged phase (no-op if none),
        # so the pip install is observable and its log lands beside the others.
        _install_plugins(vast_file, campaign_config, campaign_root, state)
        var_handler = None
        try:
            var_handler = add_campaign_log_handler(
                os.path.join(campaign_root, "_execution", "variation.log"))
        except Exception:  # pylint: disable=broad-except
            logger.warning("Could not open variation.log; continuing without it.",
                           exc_info=True)
        # Config-variation expansion is a distinct pre-run step (it can be slow for
        # a large campaign); surface it as its own phase so the campaign is not stuck
        # showing "starting" while it expands. run() advances to RUNNING once the
        # controller loop begins, so variation → running is automatic.
        if state is not None:
            state.set_phase(Phase.VARIATION)
        try:
            campaign_data = build_campaign_data(
                vast_file, tmp, config_filter,
                progress_update_callback=_variation_progress(state),
                image_project=opts.image_project,
                image_project_tag=opts.image_project_tag,
                should_stop=stop_checker(state, scope=STOP_RUNS),
                image_pins=_replayed_pins(opts))
        finally:
            remove_campaign_log_handler(var_handler)
        # The boundary after composition, which the predicate above ends from within: a
        # sweep composed in-process reaches here rather than raising, and submitting a
        # batch for it would report an operator's own request as a batch that produced no
        # results.
        if state is not None:
            state.raise_if_stopped("stopped while composing the campaign's configurations")

        be = _required_backend(backend)
        _preflight_upload_to_share(be, opts)
        # One notifier drives the whole campaign: the controller fires the lifecycle
        # events, and _finish_campaign (outside the controller) fires `uploaded`.
        notifier = notifier or Notifier.from_env(campaign_id)
        store = CampaignStore(os.path.join(results_dir, campaign_id, STORE_FILENAME))
        controller = CampaignController(
            campaign_id=campaign_id, results_dir=results_dir, runs=runs,
            backend=be, options=opts,
            store=store, campaign_config_dump=campaign_config.model_dump(),
            vast_dir=vast_dir, batch_campaign_data=campaign_data, state=state,
            notifier=notifier, description=description, created_by=created_by,
            origin=origin)
        try:
            return controller.run()
        finally:
            store.close()
            _campaign_root = os.path.join(results_dir, campaign_id)
            # After store.close() (campaign.db flushed, which the `runs` table is built
            # from) and before _finalize, so the campaign is finalised with its tables.
            _finish_campaign(be, _campaign_root, campaign_id, state, opts, notifier)
