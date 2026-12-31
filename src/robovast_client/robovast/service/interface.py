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

"""The one RoboVAST operation interface — the single source of truth.

Every RoboVAST operation is defined here once as an abstract method plus its
pydantic request/response models. Three bindings mirror this contract 1:1:

* the **service** HTTP endpoints (:mod:`robovast.service.app`) call an
  implementation of :class:`RobovastInterface`;
* the **HTTP transport** (:class:`robovast.service.http_client.HTTPTransport`, built by
  :func:`~robovast.service.http_client.RobovastClient`) implements it by calling those
  endpoints;
* the **MCP tools** and **``vast`` CLI commands** are thin wrappers over an
  implementation.

Campaign **status** is :class:`robovast.client.status.Status`, the model the campaign
controller writes, served with its stall verdict as :class:`~robovast.client.status.StatusResponse`.

This module is intentionally dependency-light (``pydantic`` and the client's own models)
so it imports cleanly in any binding, a client-only install included.
"""

from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from robovast.client import file_address
# Reused verbatim: the controller's live status model and the config view's geometry.
from robovast.client.scene_markers import ConfigViewContribution, SceneMarker  # noqa: F401  # pylint: disable=unused-import
from robovast.client.status import (Phase, Status, StatusResponse, StepProgress,  # noqa: F401  # pylint: disable=unused-import
                                    status_response)

# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

#: Character cap on a campaign description (:attr:`CreateCampaignRequest.description`).
#: One line in a campaign listing, not a notebook — anything longer belongs in the
#: ``.vast`` itself, which is archived with the campaign.
DESCRIPTION_MAX_LEN = 200

#: Bound on a campaign's scheduling rank (:attr:`CreateCampaignRequest.priority`).
#: Symmetric so demoting a long campaign and promoting a short one are the same gesture.
#: Bounded at all because the rank's whole job is to be compared: a value far outside the
#: range everything else uses says nothing more than the edge of the range does, and a typo
#: that parks a campaign at the top of the queue forever should be refused where it is typed.
PRIORITY_LIMIT = 100


class CreateCampaignRequest(BaseModel):
    """Start a campaign from a workspace's current project. An unknown field is refused."""

    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    config_path: str = ""            # which .vast to run (workspace-relative); "" = the one .vast
    config_filter: str = ""          # optional comma-separated globs; run only matching configs
    campaign_name: str = ""          # override the campaign name (id = <name>-<timestamp>); "" = metadata.name
    # Free text about *this* launch ("pilot: 5 reps, DWB vs MPPI"), recorded in the
    # campaign's store and shown in listings. Capped so it stays a listing-sized label
    # rather than a place to put notes; the id-shaped `campaign_name` cannot carry it.
    description: str = Field("", max_length=DESCRIPTION_MAX_LEN)
    #: Who says they launched this. **Filled in by the service** from the caller's
    #: ``X-Robovast-User`` header, not by the client — a client-supplied value here
    #: would be a second, competing answer to a question the request already answers.
    #: Self-declared either way: with one shared secret nobody can prove who they are.
    created_by: str = Field("", max_length=64)
    runs: int = 1                    # runs per configuration
    #: Launch even though a container names an image nobody could later identify.
    #:
    #: The refusal exists because that one field makes the whole campaign untraceable, and the
    #: gap surfaces a year later when it is too late to ask. An override is offered anyway, and
    #: recorded on the campaign, because a hard wall with no escape gets worked around in ways
    #: that leave no trace at all -- whereas an exemption that is written down can be found.
    allow_opaque_image: bool = False
    postprocess: bool = True         # trigger analysis postprocessing once when done
    upload_to_share: bool = False    # stream a raw (pre-postprocess) archive to the share
    #: Which project (registry/namespace) and tag this campaign's **RoboVAST family**
    #: images come from — ``""`` for the service's own default. Per campaign, and on the
    #: request rather than in the service's environment, because that is what makes
    #: "run this against my dev images" a launch decision instead of a redeployment: the
    #: images are resolved service-side, so a client that could only set an env var could
    #: not reach them at all without rolling the service.
    #:
    #: Affects **only** images RoboVAST publishes. A container whose ``image`` the
    #: ``.vast`` states is run exactly as written — that field is for the campaign's own
    #: images, and silently redirecting one would launch something nobody named.
    image_project: str = ""
    image_project_tag: str = ""
    #: Which campaign the cluster queue admits first when several are waiting. Higher goes
    #: first; the default 0 is what everything not asked about runs at, so a campaign is
    #: demoted with a negative value and promoted with a positive one.
    #:
    #: Ordering only, and only where there is a queue to order. It never stops a run that has
    #: started, so a campaign overtaken keeps what it is running and gives up only the slots
    #: those runs release. An implementation with no queue refuses a non-default value rather than
    #: accepting one it cannot act on.
    priority: int = Field(0, ge=-PRIORITY_LIMIT, le=PRIORITY_LIMIT)
    #: Launch, but admit nothing until resumed. Carried here because a campaign's scheduling
    #: is replayed when a service restart adopts it, and a paused campaign must come back
    #: paused rather than quietly starting to run while nobody is watching.
    paused: bool = False


class CampaignRef(BaseModel):
    """Identifies a launched campaign. Self-contained and workspace-independent."""

    campaign_id: str
    #: Present when the launch was accepted but something about it will not do what the
    #: caller probably meant — currently a project that declares no ``execution.timeout``,
    #: for which no stall verdict is possible. Not an error: such a campaign is a
    #: legitimate thing to run. But silence would leave the caller waiting on a verdict
    #: that cannot come.
    note: str = ""


class BuildImageRequest(BaseModel):
    """Build the derived images a workspace project's containers declare.

    Every entry in ``execution.containers`` that adds ``system_packages``,
    ``python_packages`` or ``ros_packages`` is built on top of its ``image``; one that adds nothing is
    pulled as-is and never built. So this is zero or more images, tagged by container
    name — not one "experiment image", and not tied to any particular role.

    The declarative content lives in the ``.vast``; this request only names the
    project, so the client stays free of any registry knowledge.
    Idempotent/content-addressed: if an image for the same inputs already exists it is
    reused (no build runs).
    """

    workspace_id: str
    config_path: str = ""            # which .vast (workspace-relative); "" = the sole .vast
    #: Which container's image to build, when more than one adds packages
    #: (``scenario`` / ``simulation`` / ``sut``, or an ad-hoc container's name).
    #: Omit to build every one of them.
    container: Optional[str] = None


class ImageBuildRef(BaseModel):
    """Identifies a launched (or cache-hit) image build."""

    build_id: str
    tag: str = ""                    # the container whose image this is
    #: True only when EVERY build this request covers was a cache hit — see
    #: :attr:`cached_builds`. One container's hit says nothing about another's.
    cached: bool = False
    #: Every build this request started, as ``{container: build_id}``. A campaign may
    #: build several images, and :attr:`build_id` names only one of them — poll the
    #: rest through here rather than assuming "the image" is a single thing.
    builds: dict = {}
    #: Per-container cache verdict, ``{container: bool}``. :attr:`cached` is the
    #: conjunction of these; this is the field that answers "is the image I care about
    #: built?" for a request that started several builds. Taking only the primary
    #: container's verdict and reporting it as the whole request's announces "nothing to
    #: wait for" while a sibling build is still running.
    cached_builds: dict = {}


class ImageBuildError(BaseModel):
    """Structured, LLM-actionable build failure.

    Registry-free by construction: never carries an endpoint, credential, or
    registry-qualified ref (see the zero-registry-knowledge invariant).
    """

    #: base-pull | base-image | apt | pip | source-build | build | push | resource |
    #: builder | builder-pod
    #:
    #: ``base-image`` is distinct from ``base-pull``: the image was fetched fine, it
    #: simply does not contain something the project's own packages depend on.
    #:
    #: ``builder-pod`` is not about the image being built at all: the *builder* could not
    #: start (its own image could not be pulled, or no node could take it), so there is no
    #: build output to classify. Distinct from every other value here because it is the one
    #: that must not send a reader to the ``build:`` section.
    phase: str = ""
    #: ``agent`` — the failure maps to a field in the ``.vast`` the agent can change;
    #: ``infra`` — server-side (base pull, registry push, a builder pod that cannot
    #: start), not agent-fixable.
    #:
    #: Which field is named by ``phase`` + ``message``, and it is not always under
    #: ``build:`` — a ``base-image`` failure is fixed by re-pinning
    #: ``execution.containers.<name>.image``.
    fixable_by: str = "agent"
    entry: str = ""                  # the offending build: entry, when identifiable
    message: str = ""                # one-line summary
    log_tail: str = ""               # last lines of builder output for context


class ImageBuildStatus(BaseModel):
    """Live status of an image build (poll like a campaign's :class:`Status`)."""

    build_id: str
    tag: str = ""
    #: pending | validating | building | pushing | blocked | succeeded | failed | cached
    #:
    #: ``blocked`` is in-flight, not terminal: the build's pod cannot start (image pull,
    #: unschedulable) and Kubernetes may still resolve it. It is reported rather than waited
    #: out silently so a caller learns the reason -- carried in ``error`` -- on its first
    #: poll; it becomes ``failed`` if it has not cleared shortly after the pod appeared. The
    #: same vocabulary a job uses, for the same situation (see :class:`JobSummary`).
    phase: str = "pending"
    done: bool = False
    cached: bool = False             # early-exit: image for these inputs already existed
    #: SYMBOLIC ``build:<tag>`` only — never a registry-qualified ref.
    image_ref: str = ""
    digest: str = ""                 # optional short digest for provenance (not a ref)
    #: The current diagnosis, which a non-terminal ``blocked`` phase also carries -- a
    #: status saying only "blocked" would repeat the complaint this field exists to answer.
    error: Optional[ImageBuildError] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    #: What this build carried and where it looked for layers. Both are fixed costs that
    #: are invisible in BuildKit's own output: the context is copied, uploaded and
    #: mirrored back down once per container per build, and the cache ref decides whether
    #: any layer is reused at all. Without them a build that is slow for either reason
    #: looks exactly like one that is slow for no reason. Zero/empty means "not reported".
    context_bytes: int = 0
    cache_ref: str = ""


#: The :attr:`ImageBuildStatus.phase` values meaning the image exists: built by this build,
#: or found already built for the same inputs. Every other terminal phase is a failure. One
#: definition, so the wait, the launch that depends on the build and the refusal that names
#: it cannot list it differently.
IMAGE_BUILT_PHASES: frozenset[str] = frozenset({"succeeded", "cached"})


class ExecRequest(BaseModel):
    """Run one command in the experiment image — a diagnostic, never a campaign.

    An unknown field is refused.

    Names exactly one source of the image (and, with ``config_name``, of a staged
    configuration): a workspace project, an existing campaign whose ``_config/`` is
    itself a project, or -- for a question about the software rather than about any
    project -- an image family member. A running campaign's container is deliberately
    not addressable; see :meth:`RobovastInterface.exec_in_container`.

    Carries **no timeout field**, so no client can set one: the limit is derived from
    what is being run (``execution.timeout`` for a scenario, a fixed cap for a command)
    and reported back in :class:`ExecResult`.
    """

    model_config = ConfigDict(extra="forbid")

    #: Shell command. Empty means "run the staged config's scenario as the campaign
    #: would" and requires ``config_name``; empty with no config is an error.
    command: str = ""
    workspace_id: str = ""
    config_path: str = ""            # which .vast (workspace-relative); "" = the sole .vast
    campaign_id: str = ""            # a campaign as *config source* — never a container to attach to
    #: A ``family:<member>`` ref, for a command whose answer belongs to the image rather
    #: than to a project — what this simulator documents, which plugins it carries. It
    #: stages no configuration and mounts no workspace, so it needs a ``command`` and
    #: takes no ``config_name``: there is no project here for a config to come from.
    image_family: str = ""
    #: Omitted always means the bare image; a config is never inferred, not even when
    #: the project has exactly one.
    config_name: str = ""
    #: Hold the container open for follow-up calls: the one container of this call's
    #: source, which only a call naming the same source reaches. Without it the command
    #: runs in a container of its own and leaves the source's held one alone.
    keep_alive: bool = False
    #: Which container to run in: ``scenario`` (the default -- where the scenario runs,
    #: and the only container a campaign without a simulator has), ``simulation``,
    #: ``sut``, or an ad-hoc container's name. The names are the same ones a scenario's
    #: ``remote("ipc:///ipc/<name>")`` uses, so there is one vocabulary to learn.
    container: str = ""
    #: Run this as a read-only introspection query, in the service's held query pool
    #: instead of the caller's own container -- so it is cheap to repeat and never disturbs
    #: what they are holding. Only for commands that keep nothing: the pool is LRU-evicted
    #: and idle-reaped, and ``keep_alive`` does not apply. See ``container_exec``'s module
    #: docstring for why the two are separate at all.
    query: bool = False
    #: Replace this call's container instead of joining one that is already held, so the
    #: image is pulled again on the way in. For the question a held container cannot
    #: answer: *has the image behind this tag changed?* -- reuse keys on the tag, and the
    #: tag is what moved. An action rather than part of the container's identity, so the
    #: next ordinary call reuses whatever this one created. ``reused: false`` in the
    #: result is the confirmation.
    fresh: bool = False
    #: No ``tail`` here: like the three log operations, this returns the captured text
    #: and the *reading* surface trims it (the MCP tool via ``log_view.view_log``), so a
    #: CLI caller still gets everything.


class ExecContainerState(BaseModel):
    """State of one exec container, as of one call.

    Also embedded in :class:`ResourceUsage`, so a caller that finds the cluster full can
    attribute the shortfall to held containers instead of guessing.
    """

    kept: bool = False               # container left running for follow-up calls
    #: False on a ``keep_alive`` call means a *fresh* container — the previous one, and
    #: anything running in it, is gone. Load-bearing: an agent that assumed its stack
    #: survived would misread every later observation.
    reused: bool = False
    #: The ``build:<tag>@<hash>`` this call ran, held container or not — what "which image
    #: answered?" is read from, and the only image form that may cross the API boundary.
    image: str = ""
    config: str = ""                 # staged config name; "" for a bare-image container
    #: Seconds until the idle reap. Counts only while no process this tool started is
    #: still alive; ``None`` while something is running.
    idle_expires_in_s: Optional[int] = None
    deadline_in_s: Optional[int] = None   # seconds until the hard stop


class ExecResult(BaseModel):
    """What one :class:`ExecRequest` produced. No campaign, no provenance, nothing durable."""

    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0
    limit_s: int = 0
    #: Which rule set ``limit_s`` — ``command`` (fixed cap), ``execution.timeout`` (the
    #: project's own value), or ``default`` (the project set none). Distinguishing the
    #: last two is what makes a truncation self-explaining.
    limit_source: str = ""
    #: Where a started scenario's output went *inside the container*. Set only for an
    #: empty command, whose output ``entrypoint.sh`` redirects to a file rather than
    #: stdout; read it with a follow-up ``tail`` command.
    log_path: str = ""
    container: ExecContainerState = Field(default_factory=ExecContainerState)


class ExecStopResult(BaseModel):
    """Outcome of :meth:`RobovastInterface.stop_exec_container`.

    Not :class:`ActionResult`: "there was nothing to stop" is an empty result, not a
    failure, and ``ok=False`` would conflate it with one.
    """

    stopped: bool = False
    target: Optional[str] = None     # what was stopped, when something was


class ImageResolution(BaseModel):
    """The concrete image a project's container would run — resolved, nothing started.

    Answers what :class:`ExecRequest`'s own image resolution would pick, without paying
    for a container: pure config resolution (``plan_containers`` / ``resolve_robovast_image``,
    or an image-store lookup for a ``build:`` container), never Docker or Kubernetes. Exists
    so a caller can key a cache by "this image" — e.g. a per-image catalog a container would
    report identically on every call — without running the container just to learn which one
    it is.

    For a built image this is the **registry-free identity**, ``build:<tag>@<hash>``, and not
    the concrete ref the container runs FROM: the concrete form is a registry-qualified
    ref, and that must never reach a client
    (the zero-registry-knowledge invariant). The identity still changes exactly when the
    image changes, which is all a cache key needs.
    """

    image: str = ""


class OriginKind(StrEnum):
    """The vocabulary carried by :attr:`CampaignOrigin.kind`.

    A ``StrEnum`` for the same reason as :class:`~robovast.client.status.Phase`: members
    *are* their string value, so the wire format is plain JSON and comparisons against raw
    strings keep working. The field stays typed ``str`` -- this is the *known* vocabulary,
    not a lock on it, so a reader must treat an unfamiliar value as "some other way" rather
    than as an error.
    """

    WORKSPACE = "workspace"   # launched from a workspace's .vast
    RETRIGGER = "retrigger"   # re-run of an earlier campaign, from its frozen _config/


class CampaignOrigin(BaseModel):
    """Where a campaign's configuration came from. **A record, never a link.**

    Campaigns stay workspace-independent: nothing in the execution path reads this back, a
    re-run still relaunches from the frozen ``_config/`` (see
    :mod:`robovast.service.retrigger`), and the workspace named here may have been edited,
    renamed or deleted since -- or, for an ingested campaign, may never have existed on this
    deployment at all. It answers "where did this come from?", which is a fact about the past,
    and not "where do I relaunch it from?", which is always the campaign's own snapshot.

    **The workspace fields name where the configuration ORIGINATES, not what the launch read.**
    For a re-run they are copied from the parent's own origin at launch, so a chain of re-runs
    keeps naming the workspace at its root. Denormalised rather than resolved by walking
    ``from_campaign``, for three reasons: the campaign listing is paginated, so a reader may not
    hold the parent at all; a parent is routinely deleted, and provenance that evaporates with it
    is provenance nobody can rely on; and a chain then costs no recursion.

    :attr:`kind` is the single authority on which shape this is. It is *currently* derivable
    (a non-empty ``from_campaign`` means a re-run), but a reader that derives it instead would
    have to be revisited the first time an origin appears that is neither -- so switch on
    ``kind`` and never on whether ``from_campaign`` is empty.

    **A re-run says which config version it read.** An archived campaign's frozen ``.vast`` is
    migrated on the way into the re-run's staging copy, so two runs of "the same campaign" can
    read different config versions -- which makes them different experiments, and a reader
    comparing their results has to be able to see it. :attr:`config_version_from` is recorded
    on every re-run, so "read a current config" is a fact rather than a silence:
    :attr:`config_migration_steps` is empty when nothing had to be carried forward, and
    :attr:`config_version_from` is ``None`` only when nothing was recorded at all.
    """

    #: One of :class:`OriginKind`, as a plain string. Open vocabulary.
    kind: str = ""
    #: The workspace the configuration originates from. ``""`` when it came from none.
    workspace_id: str = ""
    #: That workspace's name when the campaign was launched -- a label from the past, which
    #: may since have been renamed or reused. Carried beside the id because an id is
    #: unreadable and a name alone is not an identity.
    workspace_name: str = ""
    #: The ``.vast`` as launched, relative to the workspace root (so a project holding several
    #: in subdirectories is unambiguous). The campaign's frozen ``_config/`` keeps only the
    #: basename, which is why this is worth recording.
    config_path: str = ""
    #: The campaign this one was re-run from -- the *immediate* parent, not the root of the
    #: chain. Only meaningful for ``kind == "retrigger"``.
    from_campaign: str = ""
    #: The config version the source campaign's frozen ``.vast`` declared, which is the
    #: version this run read it at before any migration. ``None`` means it was not recorded:
    #: a launch that is not a re-run, or a re-run recorded before this was kept. Only
    #: meaningful for ``kind == "retrigger"``.
    config_version_from: Optional[int] = None
    #: The migration ladder steps applied to reach the version this run actually ran, e.g.
    #: ``["1_to_2", "2_to_3"]``; empty when the source config was already current. Kept
    #: rather than derived from the two versions: once the baseline rises past
    #: :attr:`config_version_from`, the ladder can no longer be replayed to say which steps
    #: ran, and the last step is what names the version this run reached.
    config_migration_steps: list[str] = Field(default_factory=list)


class CampaignSummary(BaseModel):
    """One row of :meth:`RobovastInterface.list_campaigns`.

    Campaigns are workspace-independent: this carries no binding to a workspace, and nothing
    here is read back to run anything. It does carry an :class:`CampaignOrigin` *record* of
    where the configuration came from -- a fact about the past, which is a different thing
    from a link (see that class).
    """

    campaign_id: str
    phase: str = Phase.UNKNOWN       # open vocabulary; see the Phase enum
    description: str = ""            # the launcher's free text; "" when none was given
    #: Who *says* they started it. With one shared secret nobody can prove who they are,
    #: so this is a label rather than an identity, and a consumer must not treat it as one.
    #: ``""`` means nobody gave a name -- a different fact from an anonymous someone, which
    #: is why it is not filled in with a placeholder, and why the web UI shows no chip at
    #: all for it rather than one reading "unattributed".
    created_by: str = ""
    #: Where the configuration came from. ``None`` means **not recorded** -- a campaign that
    #: ran before this was kept -- which is a different fact from an origin that is recorded
    #: and empty, and the reason it is never backfilled with a guess. A record, not a link:
    #: see :class:`CampaignOrigin`.
    origin: Optional[CampaignOrigin] = None
    postprocessed: bool = False      # configured postprocessing pipelines have run
    #: How the queue is treating this campaign: its rank, and whether it is admitting at all.
    #: Both are the launch defaults unless somebody set them, and both describe only what is
    #: still queued -- a paused campaign's running jobs are running. Reported so a campaign
    #: that is admitting nothing says which of the two reasons it is, rather than leaving a
    #: deliberate hold looking like a full cluster.
    priority: int = 0
    paused: bool = False
    #: How the campaign was run: ``'search'`` (a closed ask/tell loop, one batch per round)
    #: or ``'batch'`` (one batch of enumerated configurations). ``""`` when unrecorded,
    #: which a reader must treat as "not a search" rather than guessing -- an old store may
    #: predate the field. Carried on the listing because it decides how results are *read*:
    #: only for a search is a configuration's batch a meaningful grouping.
    mode: str = ""
    #: Where a search that ended before its last stage ended: ``{stage, idx, of, rule, reason,
    #: not_run}`` (see :func:`robovast.common.store.read_stage_end`). ``None`` for a campaign that
    #: ran every stage, is still running, or is not a search in stages. On the listing because a
    #: finished phase alone would show such a campaign as one that ran its whole line.
    ended_at_stage: Optional[dict] = None
    num_runs: int = 0
    num_passed: int = 0
    num_failed: int = 0
    #: Search parameter sets whose configuration could not be built at all (an
    #: unrealizable draw). They never ran, so they are counted apart from the run
    #: tallies above rather than inside them -- but they are counted, because a
    #: campaign that could not compose half of what it proposed must not read as a
    #: campaign that simply proposed less. Always 0 for a batch campaign.
    num_composition_failed: int = 0
    #: Search parameter sets that RAN but produced nothing measurable -- every run lost
    #: to infrastructure rather than to the system under test. Counted apart from
    #: ``num_failed`` for the same reason ``num_killed`` is: those runs say nothing about
    #: the SUT. Their runs ARE inside the run tallies above (they happened); what this
    #: number reports is lost search COVERAGE, which a campaign that scored a fabricated
    #: value instead would hide entirely. Always 0 for a batch campaign.
    num_no_sample: int = 0
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    # A campaign whose runs all passed still *finishes* when a post-run step fails -- the
    # runs are the deliverable -- so the failure has to travel with the listing or it is
    # invisible once the live Status is gone (a service restart drops the tracked entry).
    # The web UI already tries to read these off a summary and falls back to nothing.
    postprocessing_error: str = ""
    share_error: str = ""
    # Why a FAILED campaign failed -- the first line of ``Status.error``, and only that.
    #
    # It rides the listing for the reason the two above do: without it, "Campaign failed" is
    # all any reader outside the campaign's own card can say, and the reason is a request away
    # per campaign. The listing is a hot payload (re-sent once a second for as long as any tab
    # is open, times every campaign in it), so what travels is bounded on purpose: ``Status``
    # carries the message *and a traceback tail*, and a multi-line trace per row is exactly the
    # growth this payload must not take on. The first line is the sentence a notice needs; the
    # card fetches the whole thing from ``get_status`` when someone opens it.
    error: str = ""
    #: Total bytes the campaign's results occupy in their durable home, as measured once
    #: when the campaign ended (see ``Status.results_bytes``). ``None`` means **not
    #: recorded** -- a campaign that ended before this was measured -- which a reader shows
    #: as no figure rather than as ``0 B``.
    #:
    #: It rides this hot payload because it is one integer that was computed once and
    #: cannot change: the growth this listing must not take on is per-row work or a series,
    #: and asking storage how big a campaign is would be exactly that. Read from the same
    #: snapshot as the phase, so it costs nothing beyond the field.
    results_bytes: Optional[int] = None


#: The keys the campaign listing can be ordered by. ``recent`` is when a campaign ended (a
#: live one: when it started), ``size`` is :attr:`CampaignSummary.results_bytes`.
CampaignSortKey = Literal["recent", "size"]
#: The direction of that order. ``desc`` puts the newest or largest first.
SortOrder = Literal["desc", "asc"]


class ListCampaignsRequest(BaseModel):
    """Paginated global campaign listing (campaigns are not workspace-scoped).

    ``sort`` and ``order`` choose the order *before* ``limit``/``offset`` cut the page, so
    a page is always a window onto the whole ordered list. Either value outside its
    vocabulary is refused rather than read as the default.
    """

    limit: int = 20
    offset: int = 0
    sort: CampaignSortKey = "recent"
    order: SortOrder = "desc"


class ListCampaignsResponse(BaseModel):
    campaigns: list[CampaignSummary] = Field(default_factory=list)
    total: int = 0


class JobState(BaseModel):
    """What one **running** job is doing right now, as opposed to what it has logged.

    The sibling of :meth:`RobovastInterface.get_job_log`: that answers "what did it say",
    this answers "where is it". A caller diagnosing a wedged campaign wants the second first
    -- a log tells you what is repeating, not what the simulator is doing while it repeats.

    Every field beyond ``job_name`` is optional and **absent rather than empty** when it could
    not be read, with :attr:`unavailable` saying which and why. That asymmetry is the point: an
    empty world and a world nobody could look at must not render the same, because the first
    reads as "nothing is happening" and would be believed.
    """

    job_name: str
    #: ``running`` -- the only state this is asked about -- or what was found instead.
    status: str = "running"
    #: Which run every section below describes, as ``<config>/<run>``.
    #:
    #: Present because a cluster Job's name is not a run key: without it a caller could not tell
    #: which run it had been told about, and the sections were free to disagree about that.
    #:
    #: ``None`` for a job whose run cannot be named yet -- between starting and its first
    #: record -- when the readers are pointed at ``/out``.
    run: Optional[str] = None
    #: Whatever the campaign's simulator reports about itself: findings, and the last poses
    #: and clock. Shape belongs to the simulator (see
    #: :meth:`~robovast.common.simulators.SimulatorBackend.health_command`), so RoboVAST
    #: passes it through rather than reshaping it into a vocabulary of its own.
    simulator: Optional[dict] = None
    #: Where the scenario has got to: the action executing and the state of every node, in the
    #: shape scenario-execution's own ``tree_state`` reader gives for the log its behaviour tree
    #: writes -- folded by the service from the run's ``behaviors`` and ``behaviors_meta``
    #: tables, so the tree shown here is the one a query of the run sees.
    #:
    #: The expensive half of this call, and deliberately so: the log holds one line per status
    #: change, so the current tree is a fold over every row rather than a tail read. That is
    #: why it is here, asked for when someone wants it, and not in whatever the service polls.
    scenario: Optional[dict] = None
    #: ``{container: {"at": <wall ts>, "processes": [{name, cpu_percent, memory_rss_bytes}]}}`` --
    #: the newest sample the run's own resource monitor has written, per container.
    #:
    #: Here because it answers what neither other section can: a run stuck at 0% CPU is
    #: deadlocked, one at 100% is spinning, and both look identical in a log and in a tree that
    #: still says RUNNING. Per **process** rather than per container, because that names the node
    #: doing it instead of only saying that something is.
    #:
    #: Numbers passed through and never scored, as with the other two: which of the two states is
    #: the wrong one depends on what the run is supposed to be doing, which RoboVAST does not know.
    resources: Optional[dict] = None
    #: One line per source that could not be read, saying which and why. Never a silent gap:
    #: a diagnostic that omits its own failures is one that reports a broken run as a fine one.
    unavailable: list = Field(default_factory=list)


class JobKind(StrEnum):
    """The vocabulary carried by :attr:`JobSummary.kind`.

    A ``StrEnum`` for the same reason :class:`OriginKind` is one: members *are* their string
    value, and the field stays typed ``str`` so an unfamiliar kind reads as "some other kind
    of job" rather than as an error.

    This is the cluster's ``jobgroup`` axis narrowed to what a campaign's own listing shows,
    and the question every member answers is whether it is one of the campaign's trials.
    Only :attr:`RUN` is.
    """

    RUN = "run"                  # one of the campaign's own trials
    CALIBRATION = "calibration"  # a node-sizing probe


class JobUsage(BaseModel):
    """What one running job is consuming, against what it was given.

    Both denominators, because they answer different questions and routinely differ. The
    **request** is what the scheduler set aside, so measured-against-request answers "did we
    reserve the right amount?" -- the sizing question, and the one the capacity meter and node
    calibration are both about. The **limit** is the ceiling the kernel enforces, so
    measured-against-limit answers "is this about to be throttled or OOM-killed?". A container
    may legitimately sit anywhere between the two.

    Every field is optional, and absent means *not known* -- never zero. A container with no
    limits has no ceiling to state; a container whose cpu limit was left open may use
    the whole node, so no finite number is the truth; a cluster with no metrics API measures
    nothing. A reader draws nothing rather than a zero, which would read as an idle job. Why the
    numbers are missing, when there is a reason worth reporting, is on
    :attr:`ListJobsResponse.metrics_unavailable`.
    """

    cpu_cores: Optional[float] = None
    cpu_request: Optional[float] = None
    cpu_limit: Optional[float] = None
    memory_bytes: Optional[int] = None
    memory_request_bytes: Optional[int] = None
    memory_limit_bytes: Optional[int] = None


class JobSummary(BaseModel):
    """One execution unit of a campaign's current batch.

    A "job" is whatever the backend fans a batch out into: a **Kubernetes Job** on the
    cluster backend, running one run. ``job_name`` is the id the job operations take
    (:meth:`RobovastInterface.get_job_log`, :meth:`~RobovastInterface.tap_job`, ...) and names
    the job, not its run; ``config_name`` and ``run_id`` say which run it executes.
    ``display_name`` is an optional human-friendly label (batch/job-index on the cluster).
    """

    job_name: str
    #: One of :class:`JobKind`, as a plain string.
    #:
    #: Defaults to ``RUN`` rather than to an empty "unknown": every job of a campaign's own
    #: batch *is* a run, so the default is a true statement and
    #: no construction site has to restate it. It is also what a client sees from a service
    #: older than this field -- which is why a reader must test for the kinds it cares about
    #: (``== "calibration"``) and never for ``!= "run"``.
    kind: str = JobKind.RUN
    #: The run this job executes, keyed as the campaign's tables key it (``run_view``'s
    #: ``config_name`` and ``run_id``). Absent for a job that executes none -- a calibration
    #: probe -- and for one the service cannot tie to its run yet: on the cluster, a job still
    #: queued for capacity, which has no Kubernetes object to read it from.
    config_name: Optional[str] = None
    run_id: Optional[int] = None
    # running | pending | waiting | completed | failed | killed | blocked
    status: str = "pending"
    display_name: Optional[str] = None
    # Why a job is in its state, when there is something to say — the Kubernetes reason
    # + message for a ``blocked`` job (e.g. ``"ImagePullBackOff: Back-off pulling image
    # ..."``), or why capacity was refused for a ``waiting`` one. ``None`` otherwise.
    #
    # A ``pending`` job carries one too, when the cluster has said why it has not been
    # placed yet: a pod waiting for a node another campaign is holding, or for a pull
    # the kubelet is rate-limiting, is pending (it will start on its own) but has a
    # reason worth reading. So a detail here is not by itself a sign of trouble —
    # ``status`` is what says whether anyone needs to act.
    detail: Optional[str] = None
    #: What this job is consuming right now, where the cluster can measure it -- see
    #: :class:`JobUsage`. ``None`` on a job that is not running (a sample outlives the pod it
    #: came from, and a finished job carrying one reads as still burning cores) and on a cluster
    #: with nothing to measure. Never a zeroed record: absent is the honest answer.
    usage: Optional[JobUsage] = None
    #: The node this job's pod is running on, or ``None`` while the
    #: scheduler has not placed it yet. A pending job without one is the normal case,
    #: not a gap: it is what "not placed yet" looks like.
    node: Optional[str] = None
    #: When this job started, epoch seconds, or ``None`` where the service cannot say.
    #:
    #: The *job's* start, not its containers': it is stamped before the pod is scheduled and
    #: before the inputs are staged, so it answers "how long has this trial been going" rather
    #: than "how long has it been executing", and it is defined for a job still pending or
    #: blocked -- which is exactly where the question is worth asking. A timestamp rather than
    #: an age, so a client subtracts against its own clock; an age is stale the moment it is
    #: serialised.
    started_at: Optional[float] = None


class JobCounts(BaseModel):
    """Aggregate job status counts for a campaign's current batch."""

    running: int = 0
    pending: int = 0
    # Jobs queued for cluster capacity: planned by RoboVAST's admission controller but
    # not created yet, so they have no Kubernetes object at all. Healthy and expected —
    # every cluster batch starts here — so it is counted apart from both ``pending``
    # (the Job exists and its pod is being scheduled) and ``blocked`` (needs a human).
    waiting: int = 0
    completed: int = 0
    failed: int = 0
    # Jobs an operator stopped by hand (``stop_job``). Its own tally, and never part of
    # ``failed``: nothing was learned from the run about the system under test, so
    # counting it as a failed trial would put a human decision into the campaign's result.
    killed: int = 0
    # Jobs that cannot start and will not recover on their own (image pull / config
    # error). Distinct from ``failed``: Kubernetes still counts them active, but they
    # make no progress — see ``JobSummary.detail`` for the reason.
    #
    # "will not recover" is the whole content of this number, and it is what makes a
    # non-zero value worth acting on. A pod merely waiting its turn for a busy node is
    # counted in ``pending``, not here: counting it here made a healthy campaign on a
    # loaded cluster report work that needed a human, which is the one thing this
    # field is for.
    blocked: int = 0
    # Node-calibration probes in the same listing. Its OWN tally, and part of none of the
    # others -- ``total`` included -- for the reason ``killed`` sits outside ``failed``: a
    # probe measures the machine, so it says nothing about the system under test.
    #
    # Excluded because these counts are read as RUN facts, not job facts: ``failed`` is what
    # the web UI takes as the runs that will never deliver (``lib/eta.ts``), and it feeds the
    # run meter, the ``done/total`` label and the ETA's divisor. Counted in, one failed probe
    # reports a campaign run that never existed as finished.
    calibration: int = 0
    #: The campaign's own runs. See :attr:`calibration` for what is deliberately not in it.
    total: int = 0


class ListJobsResponse(BaseModel):
    """Live per-job list + aggregate counts for one campaign's current batch."""

    jobs: list[JobSummary] = Field(default_factory=list)
    counts: JobCounts = Field(default_factory=JobCounts)
    #: Why no job here carries :attr:`JobSummary.usage`, when the absence has a cause worth
    #: reporting -- no metrics API on the cluster, or a service role that predates the grant it
    #: needs. ``None`` when usage is available, and when its absence needs no explaining.
    #:
    #: One reason for the response rather than one per job, because the cause is always the
    #: whole read failing and never a single job's. Without it, a listing whose rows simply
    #: carry no numbers cannot be told from a cluster sitting idle.
    metrics_unavailable: Optional[str] = None


class BatchObjective(BaseModel):
    """One search batch's objective figures.

    ``min``/``max``/``mean`` are RAW and direction-free, so no reader has to know whether the
    campaign maximizes before it can read a field name; ``best_so_far`` is the one figure that
    applies the direction. ``None`` statistics with ``n_scored == 0`` mark a batch that measured
    nothing — a gap, never a zero — and ``best_so_far`` carries forward across it.
    """

    idx: int
    n_units: int = 0
    #: Units that produced the objective. Below ``n_units`` when a cell ran but nothing it
    #: produced was measurable, which is a coverage loss rather than a result.
    n_scored: int = 0
    min: Optional[float] = None
    max: Optional[float] = None
    mean: Optional[float] = None
    best_so_far: Optional[float] = None
    #: False while the batch is running, or when it was interrupted and not yet resumed: its
    #: counts are what it has recorded so far.
    complete: bool = False
    #: The stage that proposed the batch; ``min``/``max``/``mean``/``best_so_far`` are of that
    #: stage's objective, and ``best_so_far`` starts again with each stage.
    stage: Optional[str] = None


class StageObjective(BaseModel):
    """One stage of a search, as its history shows it: what it searched, and how it ended.

    ``outcome`` is ``not_run`` for a stage the campaign ended before, ``condition`` for the stage
    whose answer or region found nothing to stand on (``stop_reason`` names the rule), else
    ``running``, ``done``, ``stopped``, ``error`` or ``unproductive``. ``unavailable`` is
    ``multi_objective`` for a stage with several objectives, whose batches have no scalar to
    trend.
    """

    idx: int
    name: str
    over: list[str] = Field(default_factory=list)
    objective_name: Optional[str] = None
    direction: Optional[str] = None
    outcome: str = "not_run"
    stop_kind: Optional[str] = None
    stop_reason: Optional[str] = None
    #: The cell its answer selected: ``{rule, unit_id, values, objective}``.
    answer: Optional[dict] = None
    #: The region it left: ``{rule, cells, box}``.
    region: Optional[dict] = None
    unavailable: Optional[str] = None


class SearchHistory(BaseModel):
    """A search's per-batch objective trajectory: how the objective MOVED, not just its best.

    Answers "is this search still improving?", which the single ``Status.best_objective``
    cannot. Read from ``campaign.db`` through the record directory, so it is live during a run
    and still there for a finished campaign after a service restart.

    A search runs in one or more stages, each with its own objective, so the trajectory is per
    stage: ``stages`` lists them in the file's order and each batch names its stage. A search
    without stages has one, named ``search``.

    ``unavailable`` is set instead of returning an empty ``batches`` list, because an empty list
    reads as "measured, and there was nothing": ``batch_mode`` (not a search), ``no_store``
    (nothing readable). A stage with several objectives says so on its own entry.
    """

    stages: list[StageObjective] = Field(default_factory=list)
    batches: list[BatchObjective] = Field(default_factory=list)
    unavailable: Optional[str] = None


class ActionResult(BaseModel):
    """Generic ``ok``/``message`` result for state-changing actions."""

    ok: bool = True
    message: Optional[str] = None


class DeleteCampaignsRequest(BaseModel):
    """The campaigns to delete in one call. Each is deleted, or refused, on its own."""

    campaign_ids: list[str] = Field(min_length=1)


#: What happened to one campaign of a :meth:`RobovastInterface.delete_campaigns` call.
#: ``deleted`` and ``not_found`` leave nothing of it here (``ok``); ``partial`` removed some
#: of it and says what stopped the rest; ``running`` and ``invalid`` touched nothing.
DeletionOutcome = Literal["deleted", "not_found", "partial", "running", "invalid"]


class CampaignDeletion(BaseModel):
    """One campaign's outcome within a multi-campaign delete."""

    campaign_id: str
    outcome: DeletionOutcome
    #: Nothing of the campaign is left on this service -- ``deleted`` or ``not_found``.
    ok: bool
    message: str


class DeleteCampaignsResponse(BaseModel):
    """One :class:`CampaignDeletion` per requested id, in request order, duplicates
    dropped. The call succeeds as a whole even when some ids fail: read each entry."""

    results: list[CampaignDeletion]


class PostprocessingInfo(BaseModel):
    """The campaign's ``results_processing.postprocessing`` entries."""

    campaign_id: str
    entries: list = Field(default_factory=list)


class UpdatePostprocessingRequest(BaseModel):
    campaign_id: str
    entries: list


class PostprocessingRevision(BaseModel):
    campaign_id: str
    entries: list = Field(default_factory=list)


class PanelsSource(BaseModel):
    """The run-view ``visualization:`` block as editable YAML text."""

    campaign_id: str
    content: str = ""                # YAML text of the ``visualization:`` block


class UpdatePanelsSourceRequest(BaseModel):
    campaign_id: str
    content: str


class PostprocessingSource(BaseModel):
    """The ``results_processing.postprocessing`` block as editable YAML text.

    The webui rerun dialog edits this text and saves it straight back into the
    campaign's ``_config/<name>.vast`` — the text twin of the structured
    :class:`PostprocessingInfo`."""

    campaign_id: str
    content: str = ""                # YAML text of the ``results_processing:`` block


class UpdatePostprocessingSourceRequest(BaseModel):
    campaign_id: str
    content: str


class BuildCampaignTablesRequest(BaseModel):
    """Build a finished campaign's tables now rather than when each is first named.

    Not needed for any answer: a table is built the first time a query, a panel or an
    export names it. This only moves that cost to now, for a campaign about to be analyzed
    at length. ``tables`` names the ones to build; empty builds every table its records can
    give.
    """
    campaign_id: str
    tables: list[str] = Field(default_factory=list)


class CampaignTablesCleared(BaseModel):
    """What clearing one campaign's built tables removed. Each is built again on use."""
    campaign_id: str
    freed_bytes: int = 0


class ExportRequest(BaseModel):
    """What an export of a campaign carries: its tables as files, its bags, its records.

    An export is what a laptop analysis or a hand-off wants: the campaign's logical tables
    written one file per table, in a format pandas or DuckDB opens directly, with the
    records that produced them and, if asked, the recordings. The archive
    (``GET /data/campaigns/{id}/archive``) is the campaign as the service holds it, its
    tables in the decoder's own cache; an export is plain files, built for the request and
    disposable.
    """

    #: The tables to write, by their query names (``describe_campaign_data`` lists them).
    #: ``None`` writes every table the campaign's records can give; ``runs`` is always
    #: written. A name the catalog does not have is refused before anything is built.
    tables: Optional[list[str]] = None
    #: How each table is written: one parquet file (zstd) or one CSV file per table.
    format: Literal["parquet", "csv"] = "parquet"
    #: Which recordings ship. ``mcap`` ships each run's whole bag: what the run recorded live,
    #: and where it left out what the simulator's own recording gives, that part written from
    #: the recording and merged in, on the cluster, as the export builds (``bags`` in its
    #: status). ``live`` ships each run's ``rosbag2/`` as recorded, nothing written. Both ship
    #: each run's ``roqsim_bag/`` and each job's ``logs/rosout_bag/`` as recorded.
    #: ``sqlite3`` is ``mcap`` with each rosbag2 bag rewritten in rosbag2's sqlite3 storage, for
    #: a ROS 2 install without the mcap plugin (roqsim's recording is not a rosbag2 and is
    #: copied as mcap). ``none`` ships no recording.
    bags: Literal["none", "live", "mcap", "sqlite3"] = "none"
    #: The runs whose recordings ship, as ``config/run`` (``goal-1/0``); ``None`` is every run.
    #: The tables and records are the campaign's either way. A run the campaign does not have,
    #: an empty list, and runs with ``bags`` ``none`` are refused before anything is built.
    runs: Optional[list[str]] = None
    #: Whether the campaign's records ship: ``campaign.db``, ``_config/``, ``_execution/``,
    #: the metadata documents and every run's own files -- everything the archive carries
    #: except the recordings and the table cache.
    records: bool = True


class ExportRef(BaseModel):
    """A started export: its id, and where its file will be once it is done."""

    export_id: str
    #: The data-plane route the finished file is downloaded from; a 404 until it is done.
    url: str


class ExportBags(BaseModel):
    """Where writing the runs' whole bags has got to, in an export that writes any.

    Only the runs whose recording gives a part their live bag left out are written; the
    others ship as recorded and are not counted here.
    """

    #: Runs whose bag is written from the recording and the live bag.
    runs: int = 0
    #: Of those, the ones whose whole bag is written.
    written: int = 0
    #: ``{config/run: why}`` of runs whose whole bag could not be written; each ships its live
    #: bag as recorded.
    failed: dict[str, str] = Field(default_factory=dict)
    #: ``{config/run: what is missing}`` of runs whose bag is written without some topics, which
    #: the simulator could not give from its recording.
    incomplete: dict[str, str] = Field(default_factory=dict)
    #: ``queued``, ``rebuilding`` or ``done``.
    stage: str = ""


class ExportStatus(BaseModel):
    """Where one export has got to (poll like an image build's :class:`ImageBuildStatus`)."""

    export_id: str
    done: bool = False
    #: Why it failed, when it did; ``""`` otherwise. A failed export is ``done``.
    error: str = ""
    #: The finished file's size; 0 until it is done.
    bytes: int = 0
    #: Rows written per table, filled as the tables are written.
    tables: dict[str, int] = Field(default_factory=dict)
    #: The runs' whole bags, when the export writes any (``bags`` ``mcap`` or ``sqlite3``).
    bags: Optional[ExportBags] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class RunPostprocessingRequest(BaseModel):
    """(Re)run one campaign's postprocessing.

    ``force`` clears the campaign's built tables first, so what it declares is built again
    and its steps run with ``force``; ``replay`` clears them and builds every table the
    records can give, for every run, before the campaign-end pass -- the rows a live watcher
    wrote as the runs went, built again from the records.
    """
    campaign_id: str
    force: bool = False
    replay: bool = False
    skip: list[str] = Field(default_factory=list)


class RunShareRequest(BaseModel):
    campaign_id: str


class LogChunk(BaseModel):
    """An incremental slice of a byte-addressed log: the service's own, an image build's.

    Clients poll from a byte *offset* and append — ``next_offset`` is where to resume;
    ``eof`` is True once nothing more will be written.
    """
    text: str = ""
    next_offset: int = 0
    eof: bool = False


class CampaignLogRow(BaseModel):
    """One record of a campaign's infrastructure log.

    A stamped line of a phase file (``<date> <level> <logger>: <message>``, or the
    ``[<level>] [<t>] [<node>]:`` form a run's containers relay into ``controller.log``)
    with the unstamped lines under it joined into ``message``; an unstamped line with no
    record above it is its own row at level ``NOTE`` -- build and pip output, mostly.
    """
    #: The phase whose file holds the row: ``IMPORT``, ``BUILD``, ``PLUGIN INSTALL``,
    #: ``VARIATION``, ``RUN``, ``POSTPROCESSING``, ``SHARE`` or ``TABLES``.
    phase: str = ""
    #: The row's position in the whole campaign log: phase order, then file order.
    seq: int = 0
    #: Epoch seconds from the line's own stamp; ``None`` for a ``NOTE`` row.
    wall_ts: Optional[float] = None
    #: The level as written (``INFO``, ``WARNING``, ...), ``NOTE`` for an unstamped line.
    level: str = "NOTE"
    #: The Python logger or the relaying node that wrote it; empty for a ``NOTE`` row.
    logger: str = ""
    #: The line's text; continuation lines are joined with ``\n``.
    message: str = ""


class CampaignLogChunk(BaseModel):
    """The rows of a campaign's infrastructure log that arrived after *cursor*.

    Read from the phase files under the campaign's ``_execution/`` (the archived runs of a
    repeatable phase under ``sections/`` included), which grow while the campaign runs,
    so a running campaign and a finished one answer alike. The filters a
    read was given are applied while reading, so ``rows`` is what they kept and the
    cursor still advances over what they skipped.
    """
    rows: list[CampaignLogRow] = Field(default_factory=list)
    #: Opaque: pass it back to continue after these rows.
    cursor: str = ""
    #: The campaign's log is complete; nothing more will arrive.
    eof: bool = False
    #: Every phase the campaign's log has, in log order, whatever the filters kept -- so a
    #: read narrowed to one phase still says which others exist.
    phases: list[str] = Field(default_factory=list)


class JobLogRow(BaseModel):
    """One record of a job's log: a stamped line and the unstamped lines that follow it."""
    #: Epoch seconds from the line's own stamp; ``None`` for a line written without one.
    wall_ts: Optional[float] = None
    #: ``stamp`` when :attr:`wall_ts` is the line's own, ``none`` when it has none.
    time_source: str = "none"
    #: The container that wrote it: ``robovast`` for the scenario's ``system.log``, else the
    #: sidecar's name from ``system_<name>.log``.
    container: str = ""
    node: str = ""
    #: The level as written (``INFO``, ``WARN``, ...); empty when the line carries none.
    level: str = ""
    #: The one severity classification every log surface uses (``log_summary.severity_of``).
    severity: str = ""
    #: The line's text; continuation lines are joined with ``\n``.
    message: str = ""


class JobLogChunk(BaseModel):
    """The rows of a job's log that arrived after *cursor*.

    Read from the job's ``logs/system*.log`` files in the campaign directory, which grow
    while the job runs, so a running job and a finished one answer alike.
    Rows within a chunk are in stamp order; across chunks, in the order they arrived. The
    finished, deduplicated record of a run's log is the ``run_log`` table.
    """
    rows: list[JobLogRow] = Field(default_factory=list)
    #: Opaque: pass it back to continue after these rows.
    cursor: str = ""
    #: The job's logs are complete; nothing more will arrive.
    eof: bool = False


#: Longest a tap on a live job may run, in seconds. A tap holds an exec open in the run's
#: simulation container and a request open on the service, so it is bounded by construction;
#: a reader who wants longer opens another, which is recorded as another probe.
TAP_MAX_S = 120


class TapRow(BaseModel):
    """One line a tap relayed from a live job's simulation container, as it was printed."""
    #: Epoch seconds when the service received the line.
    t_wall: float
    line: str = ""


class TapEnd(BaseModel):
    """How a tap ended: the last item its stream yields.

    ``exit_code`` is the tap command's, ``124`` with ``timed_out`` when its bound cut it, and
    ``None`` when the reader closed the tap before the command ended -- there is no status to
    report for a process that was cut off rather than waited for.
    """
    exit_code: Optional[int] = None
    timed_out: bool = False


class VersionInfo(BaseModel):
    """Server/client version for the compatibility handshake (see plan 0.7)."""

    #: What the compatibility handshake compares, and *not* a semver in the general case:
    #: it is whatever ``get_app_version()`` resolved, which prefers a revision over package
    #: metadata whenever a revision can be had. A deployed image bakes one in, so in every
    #: real deployment this equals :attr:`code_revision`. Read :attr:`package_version` when
    #: what is wanted is the release, and this one only to compare two processes.
    robovast_version: str
    #: The revision the running code was built from, or ``""`` when this deployment cannot
    #: tell. It answers "is the change I just made loaded?" — which a service that loads
    #: its code once at startup makes a real question.
    #:
    #: ``""`` is information, not a gap: it means the answer is unavailable here, so a
    #: caller must not read it as "a revision that does not match". Reporting the version in
    #: its place would leave the field unable to detect the staleness it exists for.
    code_revision: str = ""
    #: The packaged semver of the running code (``2.1.0``), or ``""`` when there is no
    #: package metadata to read. The stable one of the three: it moves on a release, so it
    #: is what an operator means by "which RoboVAST is this?" and the only one here that
    #: can be held against a changelog.
    #:
    #: It exists because :attr:`robovast_version` cannot answer that question, despite the
    #: name. That field prefers a revision whenever one is determinable, and one always is
    #: in a deployed image — which bakes it in and has a test to keep it baked — so the two
    #: older fields carried the same SHA and the semver was reported nowhere at all. A
    #: surface showing both was showing one string twice.
    package_version: str = ""
    #: When the image this service runs was built (RFC 3339, UTC), or ``""`` when this
    #: deployment cannot tell — a source checkout, or an image built without the build arg.
    #:
    #: The fourth question the three above cannot answer between them: *how old is what is
    #: deployed?* A revision and a semver are both only comparable against something else —
    #: a checkout, a changelog — while a date is legible on its own, which is what an
    #: operator deciding whether to upgrade actually reads.
    #:
    #: ``""`` is information, exactly as it is for :attr:`code_revision`. A consumer prints
    #: nothing rather than a placeholder: a substituted date would be believed.
    built_at: str = ""
    api_version: str = "0"
    backend: Optional[str] = None    # "kubernetes" (informational)

    # -- cluster ------------------------------------------------------------
    # Which cluster a campaign would land in. Reported because the defaults are
    # invisible and each is a different cluster: an unset context means "whatever
    # kubectl points at", which is a property of the host the service happens to run
    # on, not of the service. A campaign started against the wrong one is only
    # discovered by its absence.
    #: Kubeconfig context the service dispatches into; ``None`` = the active one.
    kube_context: Optional[str] = None
    #: Where ``kube_context`` came from: ``"--context"``, ``"ROBOVAST_KUBE_CONTEXT"``
    #: or ``"active kubeconfig context"``. The implicit case is the one that surprises.
    kube_context_source: Optional[str] = None
    #: Namespace the service submits Jobs into.
    namespace: Optional[str] = None
    #: True when the service runs *inside* the cluster (it reads its volumes
    #: directly); false off-cluster, where campaigns are driven through a kubectl
    #: port-forward that is fragile under large result transfers. The two modes fail
    #: in different ways, so a client diagnosing a stalled transfer needs to know which.
    in_pod: Optional[bool] = None
    #: The API server URL the service resolves to, so "which cluster is this?"
    #: is answerable without reading the caller's kubeconfig.
    api_server: Optional[str] = None

    # -- can this deployment build an experiment image? ----------------------
    # A campaign whose container adds packages needs somewhere to push the derived image.
    # That is the service's own in-pod registry, reached over its
    # Ingress — so a service that is unpublished, or whose registry prefix a `setup`
    # re-run dropped, cannot build at all. Nothing said so until a campaign was
    # submitted and refused, after a project push, a workspace create and a launch.
    #
    # **Capability, not liveness.** This answers "does this deployment have the
    # infrastructure a build needs", which is a property of how it was set up. Whether
    # Docker is running right now is a different question, answered by `resource_usage`
    # and by the run preflight; probing it here would make the cheapest call in the
    # interface the slowest.
    #
    # So `True` is not a promise that a build will be *published*. It
    # means a registry is configured; whether the credential it would push with is still
    # accepted is asked once per build, at submit time and before any layer is built (see
    # `RegistryImageStore.push_refused`), because that answer costs a round trip to the
    # registry and cannot be cached across the calls every client makes. A consumer must
    # not read `True` as "this build will succeed" -- it rules out the deployment having
    # nowhere to push, and nothing else.
    #: True when this deployment can build an experiment image; ``None`` when the service
    #: did not say. **A consumer must treat ``None`` as "no verdict" and print nothing**:
    #: a service older than this field leaves it absent, and reading that as ``False``
    #: would tell every healthy pre-field deployment to go and fix itself.
    can_build_images: Optional[bool] = None
    #: Why not, and the commands that fix it. Non-null only when ``can_build_images`` is
    #: False. Never carries a registry host, prefix or credential — registry details do
    #: not cross this interface (see :class:`RegistryConfig`), and this reaches a client.
    build_unavailable: Optional[str] = None
    #: True when this service queues campaigns against each other, so a campaign's priority and
    #: pause mean something (``set_campaign_scheduling``, ``--priority`` at launch); False on
    #: a service that runs one campaign at a time and refuses both. ``None`` when the service did
    #: not say -- an older one has no such field -- which a consumer must read as "no
    #: verdict", the same rule as ``can_build_images``. A property of the deployment, fixed when the
    #: service started, not of how busy it is.
    can_schedule: Optional[bool] = None

    # -- how to reach files -------------------------------------------------
    #: The address templates, so a caller learns the file address space from the
    #: service rather than from documentation it may not have.
    results_address: str = "/results/{campaign_id}/{path}"
    sources_address: str = "/sources/{workspace_id}/{path}"
    #: The origin to prefix a route or an address with, so a caller that cannot be handed
    #: bytes can be handed a link instead: ``"https://<ingress-host>"`` on a published
    #: deployment, the bound address for a local ``vast serve``.
    #:
    #: The **service** declares it because only the service knows it. A transport's
    #: ``base_url`` is where *it* dials, which is the same string only by accident, and the
    #: MCP mounted inside the service has no transport at all.
    #:
    #: ``""`` means this deployment has no origin to declare — unpublished, or bound to a
    #: wildcard where no single address is the one a caller used. Information, not a gap:
    #: a consumer omits the link rather than emitting one nobody can open.
    web_base: str = ""


class UpgradeInfo(BaseModel):
    """Whether this deployment can roll itself onto newer bytes, and whether it should.

    Three questions a single boolean kept collapsing:

    * *what is running* -- :attr:`running_digest`, the imageID the kubelet resolved. With a
      floating tag it is the only thing that tells two builds apart;
    * *what is published* -- :attr:`registry_digest`, one HEAD against the tag
      :attr:`image_ref` resolves to;
    * *may I* -- :attr:`supported` with :attr:`unsupported_reason`, so a caller can say why
      there is no button rather than hiding one silently.

    **This is a roll, not a reconciliation.** It stamps the Deployment's restart annotation
    and nothing else: RBAC, the registry Ingress route, the credential Secrets and the
    build daemon are untouched, so a version needing a permission the last one did not will
    deploy and then 403 at runtime. ``vast service upgrade`` is the command that reconciles
    all of it, and the one a consumer must name. The Secrets in particular can *never* be
    done from in here: they are rebuilt from the operator's environment, which the pod does
    not have.
    """

    supported: bool = False
    #: Why not, in the reader's terms and naming the way in. Non-null exactly when
    #: :attr:`supported` is False.
    unsupported_reason: Optional[str] = None
    #: The image ref the Deployment asks for -- what the registry is asked about, as
    #: opposed to :attr:`running_digest`, which is what arrived.
    image_ref: str = ""
    #: What the kubelet resolved that ref to for the newest Running pod.
    running_digest: str = ""
    #: What the tag points at in the registry right now. ``""`` means the registry did not
    #: say, which is **not** "nothing newer".
    registry_digest: str = ""
    #: When the published image was built (RFC 3339), read from its OCI ``created`` label.
    #: ``""`` when the registry did not say or the image carries no stamp -- never a
    #: substituted date, which would be read as the age of what is published and believed.
    #: There is no counterpart for :attr:`running_digest`: the running image reports its own
    #: build date in ``VersionInfo.built_at``, from inside, without asking the registry.
    registry_built_at: str = ""
    #: True/False when both digests are known. **``None`` means unknown** and must not be
    #: rendered as "up to date" -- a consumer still offers the roll, it just cannot promise
    #: the roll will change anything.
    upgrade_available: Optional[bool] = None
    #: Campaigns this service is still driving. A roll replaces the pod their controller
    #: runs in, which is why this is a warning and not a note -- the same reasoning
    #: ``vast service upgrade --no-restart`` exists for.
    active_campaigns: list[CampaignSummary] = Field(default_factory=list)


class ServiceSetting(BaseModel):
    """One environment setting this service is running with, as reported to one caller.

    The **environment** is what produces this list -- everything a ``.env`` set arrives in
    the pod as an environment variable -- so a setting the service reads is here whether or
    not anyone has described it. An undescribed one arrives with empty :attr:`group` and
    :attr:`description` and ``withheld="unclassified"``: visible, because it IS in force,
    and valueless, because a credential added later must not leak through a surface written
    earlier.
    """

    key: str
    #: Where the consumer files it. ``""`` for a key nothing has classified yet.
    group: str = ""
    #: One line, for the operator. ``""`` for a key nothing has classified yet.
    description: str = ""
    #: Present, and non-empty, in this service's environment. This is what makes a
    #: client-side comparison against a locally loaded ``.env`` possible: the service says
    #: what it has, the client knows what it would send.
    is_set: bool = False
    #: The effective value, or ``None`` when the setting is unset **or** withheld from this
    #: caller -- :attr:`withheld` distinguishes those, and :attr:`is_set` settles it too.
    value: Optional[str] = None
    #: What the reading code falls back to when unset. ``None`` where there is no default,
    #: or where the constant lives in a distribution the service cannot import.
    default: Optional[str] = None
    #: Why THIS caller got no value though the setting is set: ``"secret"`` (a credential;
    #: never shown to anyone, in any form), ``"server_only"`` (registry details, which do
    #: not cross this interface -- see ``RegistryConfig``), ``"host_path"`` (shown to a
    #: loopback caller only), or ``"unclassified"``.
    #: ``None`` when :attr:`value` stands, and when the setting is simply unset.
    withheld: Optional[str] = None


class ServiceConfig(BaseModel):
    """What this service is configured with -- the read-back of the operator's ``.env``.

    **Effective, not provenance.** In the pod every value arrives as an environment
    variable, and nothing there can tell a ``.env`` line from a real environment variable.
    So this reports what is in force; claiming a value "came from ``.env``" would be a claim
    the process cannot check.

    Read-only. Making settings writable means a ``PATCH`` and a field naming what accepts
    one; adding that field later is additive, whereas one that is ``False`` in every
    response until then states nothing and has to be kept truthful meanwhile.
    """

    settings: list[ServiceSetting] = Field(default_factory=list)
    #: How a change is applied on THIS deployment, in the operator's terms -- the service
    #: is the only party that knows whether that is a pod roll or a local restart.
    how_to_change: str = ""


class DiskSpace(BaseModel):
    """Capacity and current use of one filesystem, in bytes.

    One object rather than two optional fields on the caller, because the pair is only
    meaningful whole: a meter drawn from a half-populated reading shows a full or an
    empty disk, and nothing downstream could tell that from a real one.
    """

    capacity_bytes: int
    used_bytes: int


class ResourceUsage(BaseModel):
    """Live compute capacity and current usage of the service's execution backend.

    Backend-neutral by design: how the backend measures is resolved inside the service
    (it reads the Kubernetes nodes), so a consumer — the UI chip or the
    MCP tool — reads the same fields regardless of where it runs and never branches on
    ``backend``.

    **Reserved and measured are two different questions, and the field names say which.**
    ``*_reserved`` is what the scheduler has committed; ``*_measured`` is what is actually
    being consumed. A cluster campaign that reserves nine cores per pod and uses two
    reports 9 and 2, and the gap between them is the number that sizes the next sweep.
    Either can be ``None``, meaning **this backend has no such reading** rather than zero:
    a cluster without metrics-server cannot measure — see ``metrics_unavailable`` — and
    a pod that sets no container limits reserves nothing. ``cpu_*`` are CPU cores;
    ``memory_*`` are bytes.

    ``cpu_used`` / ``memory_used_bytes`` **alias whichever of the two the backend leads with**
    — the request sum on the cluster — and exist because every
    consumer already reads them. They are the headline "how much is currently claimed", so
    they are never null; a consumer that must distinguish the two readings reads the pair
    above and branches on neither ``backend`` nor these. On the cluster the request sum is
    over the non-terminal pods **bound to a node** (schedulability, matching how the
    scheduler reasons about capacity — pods still queued for a node are reported by
    ``jobs_pending``, not here, so ``used`` never exceeds ``capacity``).

    ``disk`` and ``results`` are **actual filesystem bytes** -- the one place
    this model does not follow the ``cpu_used``/``memory_used`` pattern. Requests cannot
    answer it: ``ephemeral-storage`` is almost never requested, so a request sum would
    report a few hundred MB used on a node that is 95% full. ``disk`` is the filesystem a
    run writes into: on the cluster the kubelet-reported *nodefs* of the ONE node carrying
    the service pod, deliberately not a sum over the node set -- the workspaces are a
    ``hostPath`` there, so that is the disk which decides whether a campaign can be
    written, and a total would read as tens of terabytes free while it filled.
    ``results`` is the volume the campaigns
    live on, reported only where it is a separately measurable claim.

    ``parallel_runs`` is a backend-intrinsic flag, **not** a count: ``False`` means
    scenario runs execute one at a time, ``True`` means they run in parallel bounded
    only by free capacity (cluster). How many runs
    actually fit is left to the consumer, which knows each project's per-run
    reservation — the service does not.

    ``jobs_running`` / ``jobs_pending`` are scenario-run counts across every campaign
    this backend is driving, not one. One definition: ``running`` is what is
    **executing right now**, ``pending`` is work the backend has **accepted but is not
    executing**. On the cluster that means planned + pod-pending + blocked Jobs. So the
    pair can be read — and summed into an "outstanding work" total — without branching
    on ``backend``.

    The two counts deliberately answer a different question from ``cpu_used`` above:
    they include work that has been accepted but has no compute granted yet, which is
    why counting it as *usage* reported more cores in use than the cluster had.
    ``completed`` and ``failed`` runs are past work and appear in neither; the
    per-campaign :class:`JobCounts` is the finer-grained view (it keeps ``waiting`` and
    ``blocked`` apart, which a capacity meter has no use for).
    """

    backend: str                     # "kubernetes" (informational only)
    cpu_capacity: float              # total cores (cluster allocatable / host logical CPUs)
    cpu_used: float                  # cores claimed (cluster pod requests / host utilization)
    memory_capacity_bytes: int
    memory_used_bytes: int
    parallel_runs: bool              # runs execute in parallel? cluster=True
    jobs_running: int = 0            # scenario-run pods in phase Running, backend-wide
    jobs_pending: int = 0            # scenario-run pods admitted/queued but not yet Running
    #: What the scheduler has **committed**: the pod-request sum on the cluster (the same
    #: number ``cpu_used`` carries there). ``None`` on a backend that reserves nothing, so a
    #: consumer draws no reservation there rather than mislabelling a measurement as one.
    #: Also ``None`` from a service too old to have the field.
    cpu_reserved: Optional[float] = None
    memory_reserved_bytes: Optional[int] = None
    #: What is actually being **consumed**: metrics-server's node totals on the cluster.
    #: ``None`` means no
    #: reading, never zero -- see ``metrics_unavailable`` for why, when the backend knows.
    cpu_measured: Optional[float] = None
    memory_measured_bytes: Optional[int] = None
    #: Why there is no measured reading, when the backend tried and failed. Same contract
    #: as ``disk_unavailable`` below, including its rule: names counts and the fixing
    #: command, **never a node name**, because this string crosses the interface. Non-null
    #: only when the measured pair is None *and* the reason is known.
    metrics_unavailable: Optional[str] = None
    #: The filesystem this backend's runs write into: nodefs on the cluster (container
    #: writable layers, emptyDir scratch, pulled image layers -- the disk kubelet's
    #: eviction thresholds watch). **``None`` means "no
    #: verdict"** -- an older service, or a backend whose disk could not be read -- and a
    #: consumer must then show nothing rather than a zero.
    disk: Optional[DiskSpace] = None
    #: Which node ``disk`` was measured on, when the backend has nodes. This is the one
    #: number here that names a machine, and it does so because it is the one number that
    #: silently changes meaning when a pod moves: the meter follows the service pod, so a
    #: capacity that halves after a re-setup is not a reading that drifted, it is a
    #: different disk. ``None`` on a backend with no node concept, or an older service.
    disk_node: Optional[str] = None
    #: The **results volume** -- where campaigns live -- when it is separately measurable:
    #: a provisioned claim on the service pod. ``None`` where the volume is a directory on
    #: the service's node (the kubelet reports no per-volume figure for one, and ``disk``
    #: is then the same filesystem).
    results: Optional[DiskSpace] = None
    #: Why there is no ``disk``, when the backend tried and failed. Non-null only when
    #: ``disk`` is None *and* the reason is known -- a service too old to have this field
    #: leaves both absent, which reads identically to "did not try". Names counts and the
    #: fixing command, **never a node name**: this string crosses the interface.
    disk_unavailable: Optional[str] = None
    #: Why new disk-consuming work -- a campaign, a rerun, an image build, an import,
    #: postprocessing -- is refused right now: ``disk`` or ``results`` has less free space than
    #: the reserve the service keeps (``ROBOVAST_DISK_RESERVE_GB``). ``None`` while there is
    #: room, and when neither meter could be read. Judged on the two readings above, so this
    #: and the meters are one measurement; the same sentence is what a refused call carries.
    #: Names amounts, **never a node or a path**.
    storage_refusal: Optional[str] = None
    #: The containers ``exec_in_container`` holds for its callers, one per source, keyed by
    #: slot. A diagnostic container can hold a ROS stack's worth of memory, and a caller
    #: told only "the cluster is full" has no way to discover that held ones are the reason.
    exec_containers: dict[str, ExecContainerState] = Field(default_factory=dict)
    #: The service's *query* containers, held for read-only introspection (see
    #: ``ExecRequest.query``), keyed by slot. Reported for the same reason as the ones
    #: above and never folded into them: they are no caller's and are reaped on their own
    #: schedule.
    query_containers: dict[str, ExecContainerState] = Field(default_factory=dict)


class CacheSize(BaseModel):
    """One cache the service keeps, and what it holds now."""

    #: Which cache, in the reader's terms.
    name: str
    size_bytes: int = 0
    entries: int = 0


class KeptCacheEntry(BaseModel):
    """An entry a clear leaves in place, and why."""

    cache: str
    #: The entry: a world key for the scene cache.
    name: str
    size_bytes: int = 0
    reason: str


class ServiceCache(BaseModel):
    """The service's caches: copies it can rebuild from durable data, and nothing else.

    Clearing one loses nothing but the time to rebuild what is next asked for. An entry that
    may still be in use is never removed; ``kept`` names each and why. After a clear,
    ``freed_bytes`` and ``removed_entries`` say what it did and ``caches`` is what remains.
    """

    caches: list[CacheSize] = Field(default_factory=list)
    #: Entries a clear leaves (or, in a report, would leave) in place.
    kept: list[KeptCacheEntry] = Field(default_factory=list)
    #: What a clear removed. Zero in a report.
    freed_bytes: int = 0
    removed_entries: int = 0


class UsageSample(BaseModel):
    """One :class:`ResourceUsage` reading, at a point in time.

    Capacity is carried **per sample**, and that is the whole reason this is not four
    arrays and two scalars: a node joining or being drained changes the denominator, and a
    fraction computed against today's capacity would redraw last night's history as if the
    cluster had always been this size.

    A deliberate subset of :class:`ResourceUsage`. Disk, store, the exec containers and the
    job counts are point-in-time facts a trend line has no use for; carrying them would make
    a 24 h reply many times the size for nothing anyone plots.

    The reserved/measured pair is carried, because the *gap* between them over time is what
    the chart drawing this exists to show. ``metrics_unavailable`` is not: a per-sample
    reason string would multiply the reply for something only the live reading can act on,
    and a sample whose measurement failed says so by being ``None`` -- which a plot must
    draw as a **gap**, not as a drop to zero.
    """

    #: Epoch seconds, as :attr:`Status.phase_since` and its neighbours use.
    at: float
    cpu_used: float
    cpu_capacity: float
    memory_used_bytes: int
    memory_capacity_bytes: int
    #: As on :class:`ResourceUsage`, and ``None`` for the same reasons: a backend with no such
    #: reading, a window whose measurement failed, or a sample recorded by a service too old
    #: to have the fields.
    cpu_reserved: Optional[float] = None
    memory_reserved_bytes: Optional[int] = None
    cpu_measured: Optional[float] = None
    memory_measured_bytes: Optional[int] = None


class ServiceEvent(BaseModel):
    """One thing the service did, as recorded.

    ``kind`` is an open string and ``subject_type``/``subject_id`` are a typed pair rather than
    a bare campaign id: a workspace, an image build or the service itself are all things worth
    an event later, and widening this model is a change where adding a ``kind`` is not.
    """

    seq: int
    at: float
    kind: str
    severity: str = "info"
    actor: str = ""
    subject_type: str = ""
    subject_id: str = ""
    message: str = ""
    payload: dict = Field(default_factory=dict)


class ServiceEvents(BaseModel):
    """A page of the event log, oldest first, with the cursor to resume from.

    Oldest first because a caller is resuming a position rather than browsing: it holds
    :attr:`next_seq` and asks for what came after. A page asked for with ``newest=true`` is the
    tail of the record in the same order. Presenting newest-first is the reader's job.
    """

    events: list[ServiceEvent] = Field(default_factory=list)
    #: Pass as ``since`` to continue. Unchanged when nothing new arrived.
    next_seq: int = 0


class UsageHistory(BaseModel):
    """What the service can say about recent CPU/memory use.

    **In memory only, and it says so.** The recording lives in the serving process, so
    :attr:`service_started_at` is a hard floor on what this can ever cover: a restart is not
    a gap in the data, it is the beginning of the data. A consumer that drew an empty first
    hour as "nothing was running" would be inventing a fact, which is why the floor is
    reported rather than left to be inferred from the first sample.

    Persisting it was considered and refused. A durable metrics store is a real dependency
    -- retention, a disk budget, a rotation policy -- and this answers "how busy has the
    cluster been lately", which a volatile 24 h window answers.
    """

    samples: list[UsageSample] = Field(default_factory=list)
    #: How often the recorder samples, so a consumer can tell a quiet period from a gap.
    sample_interval_s: float = 0.0
    #: Epoch seconds when this process began recording. The window cannot reach past it.
    service_started_at: float = 0.0
    #: Seconds between the samples actually returned: :attr:`sample_interval_s` for a short
    #: window, a multiple of it for a long one, because a reply strides rather than sending
    #: thousands of points into a chart a few hundred pixels wide.
    step_s: float = 0.0


class McpToolStat(BaseModel):
    """One MCP tool's calls, aggregated over the log.

    A tool that has never been called still gets a row, with :attr:`calls` at zero. That is
    the row worth reading: a tool nobody chooses costs an agent's context on every session
    and is invisible to any aggregate computed only over calls that happened.
    """

    tool: str
    calls: int = 0
    errors: int = 0
    mean_ms: float = 0.0
    max_ms: float = 0.0
    last_at: Optional[float] = None


class McpCall(BaseModel):
    """One recorded MCP tool call.

    :attr:`args` and :attr:`answer` are truncated where they are recorded, not here -- see
    ``robovast.mcp_server.tool_stats``. What survives is a few lines, marked when cut, which
    is enough to see what a call was given and what it said and never a whole file body.
    """

    at: float
    tool: str
    duration_ms: float
    ok: bool
    args: str = ""
    answer: str = ""
    #: Who authenticated: the resolved principal's name and the source it authenticated
    #: by. Empty where the transport resolves no principal.
    actor: str = ""
    #: ``"<client>/<session>"`` -- which client, and which of its connections. What tells
    #: two agents sharing one token apart, which :attr:`actor` cannot. Empty where the
    #: transport names neither.
    session: str = ""


class McpToolStats(BaseModel):
    """The ranking, plus what the record covers."""

    tools: list[McpToolStat] = Field(default_factory=list)
    #: The retained window, so a reader is never told a month when a burst left a day.
    max_age_s: float = 0.0
    max_rows: int = 0


class McpCalls(BaseModel):
    """A page of the call log, newest first.

    The page reports its own bounds, for the reason :class:`McpToolStats` reports the
    retained window: a reader given rows and no total cannot tell a record that ended
    from a page that did, and will read a busy afternoon as the whole month the ranking
    beside it summarises. :attr:`offset` walks the rest.
    """

    calls: list[McpCall] = Field(default_factory=list)
    #: How many rows matched, ignoring the page bound.
    total: int = 0
    #: True when rows matched beyond this page -- ask again with a larger :attr:`offset`.
    truncated: bool = False
    #: The bounds this page was read with, as applied rather than as asked for.
    limit: int = 0
    offset: int = 0


# -- workspaces (editable project inputs; independent of campaigns) ---------


class CreateWorkspaceRequest(BaseModel):
    name: str = ""
    #: Seed the new workspace from this campaign's frozen ``_config/`` — the way from *reading*
    #: a campaign's configuration (``/results/<id>/_config/``, read-only) to *editing* it.
    #: A campaign id rather than a source address, because the copy is not a copy: ``_config/``
    #: stores the scenario at its basename while the ``.vast`` may declare a subdirectory path,
    #: so the tree has to be reconstructed the way a retrigger reconstructs it
    #: (:func:`robovast.service.retrigger.stage_project`). Empty for an empty workspace.
    from_campaign: str = ""
    #: Seed the new workspace from a workspace archive on the share — its slug, or the
    #: object's full name when the share holds several that slug the same. At most one of
    #: this and :attr:`from_campaign`; both set is refused rather than resolved by
    #: precedence, since either answer would silently discard a source the caller asked for.
    #:
    #: A **new** workspace, always: an archive carries project files and no identity, and
    #: what arrives is a project to work on rather than a record to restore. The name
    #: defaults to the slug, and the registry suffixes it (``foo-2``) when that is taken.
    from_share: str = ""


class WorkspaceInfo(BaseModel):
    workspace_id: str
    name: str = ""
    created_at: Optional[str] = None
    #: Campaigns running *right now* out of this workspace. Live state, not a stored
    #: binding: a finished campaign is workspace-independent (which is why
    #: ``_execution/launch.yaml`` records no ``workspace_id``), and only the service
    #: driving the run can answer this at all. Empty on a service that tracks none.
    running_campaigns: list[str] = Field(default_factory=list)
    #: The subset of those still *reading* this workspace. A batch campaign composes and
    #: stages out of it and then reads only its own campaign directory, so it drops off
    #: this list before its first container starts; a search campaign re-composes every
    #: generation and stays on it for its whole life. So this — and not
    #: ``running_campaigns`` — is what a bulk write has to wait for.
    #:
    preparing_campaigns: list[str] = Field(default_factory=list)


class ListWorkspacesResponse(BaseModel):
    workspaces: list[WorkspaceInfo] = Field(default_factory=list)


class FileMeta(BaseModel):
    """Result of a write/upload — metadata only, never the content.

    Echoing content back would double its token cost for no benefit.
    """

    #: The address that was written (``/sources/<workspace_id>/<path>``). No separate
    #: ``path``: it is this string's tail, and two spellings of one location is how
    #: they come to disagree.
    address: str
    bytes: int = 0
    sha256: str = ""
    executable: bool = False


class WriteFileRequest(BaseModel):
    """Inline authoring — ``.vast``/``.osc`` only (enforced server-side)."""

    #: ``/sources/<workspace_id>/<path>``. ``/results`` is read-only and refused.
    address: str
    content: str


class EditFileRequest(BaseModel):
    """Old/new-string edit so the validate→fix loop sends a diff, not a file."""

    address: str
    old_string: str
    new_string: str


class FileEntry(BaseModel):
    """One directory entry, when a listing is asked for with ``detail=True``.

    Everything here comes from one ``stat()``. Deliberately no ``sha256``: hashing
    every file to list a campaign would read the whole tree to answer "what is in this
    directory".
    """

    name: str
    is_dir: bool = False
    #: ``None`` where the substrate does not report it (not zero — that is a real size).
    bytes: Optional[int] = None
    modified: Optional[float] = None
    #: Whether the file is executable — the run-script bit, carried end-to-end into the
    #: campaign. ``None`` where the substrate has no such concept (object storage).
    executable: Optional[bool] = None


class FileListing(BaseModel):
    """What is inside one directory of the address space.

    ``entries`` are **strings** by default, directory names suffixed with ``/`` and all
    of them relative to :attr:`address` — which is echoed once so the next address is a
    concatenation rather than a re-derivation. That is a deliberate cost decision: the
    same listing as objects is an order of magnitude more tokens spent describing sizes
    that are rarely the question. ``detail=True`` switches to :class:`FileEntry` objects
    for a caller (the web UI) that renders them.

    ``total`` counts the entries **before** ``offset``/``limit``, so a truncated listing
    still says how much it left out.
    """

    address: str
    entries: list[str] = Field(default_factory=list)
    detailed: list[FileEntry] = Field(default_factory=list)
    total: int = 0
    truncated: bool = False
    recursive: bool = False


class FileText(BaseModel):
    """A page of a text file. Binary files are refused, not mangled."""

    address: str
    total_lines: int = 0
    returned_lines: int = 0
    offset: int = 0
    content: str = ""


class CreateUploadRequest(BaseModel):
    """Grant an HTTP PUT for any file type (keeps bytes out of the token stream)."""

    #: ``/sources/<workspace_id>/<path>`` — the same address space as every other file op.
    address: str
    executable: bool = False


class UploadGrant(BaseModel):
    """A one-time, TTL-scoped upload grant; PUT the bytes to ``url``."""

    token: str
    path: str
    expires_in: int
    url: Optional[str] = None    # absolute when issued by an HTTP service


class StagedArchive(BaseModel):
    """Where an uploaded campaign archive landed on the service host.

    The PUT that streams the bytes deliberately stops here rather than importing: import is
    one op with one report, and making the byte channel a second entrance to it would give
    the same operation two implementations to keep in step.
    """

    path: str
    size: int = 0


class OutputsIngested(BaseModel):
    """What a streamed tar of outputs left in a campaign or a staged slot."""

    files: int = 0
    bytes: int = 0
    #: Members refused rather than written -- a path leaving the tree, a hard link, a
    #: path only the service writes. Named, so a pod whose output vanished can read why.
    refused: list[str] = Field(default_factory=list)
    #: Files whose delivered range did not start where the file ends here; the sender
    #: sends each of them whole next time.
    resync: list[str] = Field(default_factory=list)
    #: Whole files that arrived and were already held byte for byte, so nothing of them
    #: was written; and the bytes received of whole members that were not written -- all of
    #: a held one, the agreeing start of one extended in place.
    held_files: int = 0
    held_bytes: int = 0


class HeldFile(BaseModel):
    """A file a sender is about to deliver: its path in the tree and its size."""

    path: str
    size: int = Field(ge=0)


class HeldQuery(BaseModel):
    """What a sender asks before it delivers: which of these the tree already holds."""

    files: list[HeldFile] = Field(default_factory=list)


class HeldCopy(BaseModel):
    """What the tree holds of one asked-about file: its copy's size and SHA-256."""

    path: str
    size: int
    sha256: str


class Held(BaseModel):
    """The answer to a :class:`HeldQuery`: one entry per file whose copy is a regular file
    no longer than the sender's. A file not named is held by no answer, and is sent
    whole."""

    files: list[HeldCopy] = Field(default_factory=list)


class ImportCampaignRequest(BaseModel):
    """Which campaign archive to take in, and from where. Exactly one source.

    Two sources rather than one because the interesting one is the share: having the
    *service* fetch from it is what keeps a multi-gigabyte campaign off the path through
    somebody's laptop, and out of reach of a user whose share credentials are read-only or
    absent. ``archive_path`` is the other end of the same op — a file already on the service
    host, including one just uploaded through
    :meth:`~robovast.service.interface.RobovastInterface.create_archive_upload`.
    """

    #: A path on the **service host**: a staged upload, or a file put there by other means.
    archive_path: str = ""
    #: A campaign id or archive name on the configured share; the service downloads it.
    share_archive: str = ""
    #: Replace a campaign of the same id that is already here. Destructive by construction:
    #: the campaign it replaces is deleted, so it is off by default and asked for per call.
    force: bool = False
    #: Reconstruct ``campaign.db`` from the results tree — the recovery a corrupt store's
    #: stage names.
    rebuild_store: bool = False


class IngestStage(BaseModel):
    """One stage of an import, and what to do about it if it is not ``ok``.

    ``verdict`` is one of ``ok``/``migrated``/``absent``/``degraded``/``newer``/``failed``
    (:mod:`robovast.service.ingest`); only ``failed`` blocks. The remaining fields are
    per-stage and absent where they do not apply, which is why every one is optional.
    """

    verdict: str = ""
    detail: str = ""
    #: Config-version stages: the version found, and the migration steps applied to read it.
    version: Optional[int] = None
    steps: list[str] = Field(default_factory=list)
    #: Store stages: the schema version, how many runs it indexes, and whether the store was
    #: reconstructed from the results tree rather than recorded live by a controller.
    schema_version: Optional[int] = None
    runs: Optional[int] = None
    rebuilt: Optional[bool] = None
    #: What the caller can do about this stage, when there is something.
    recovery: str = ""


class IngestReport(BaseModel):
    """What happened to an imported campaign, per stage.

    ``ok`` is False only when a stage genuinely blocks. A *degraded* import is reported as
    usable-but-incomplete rather than discarded, because throwing away a campaign somebody
    already has in order to keep a boolean clean is the wrong trade.
    """

    campaign_id: str = ""
    ok: bool = False
    #: Names of the stages that block, so a caller can say *which* part failed.
    blocking: list[str] = Field(default_factory=list)
    stages: dict[str, IngestStage] = Field(default_factory=dict)
    #: Where the campaign was extracted, on the service host.
    path: str = ""


class ShareArchive(BaseModel):
    """One campaign archive on the configured share."""

    campaign_id: str = ""
    #: ``raw`` (before postprocessing -- what a campaign-end upload leaves) or
    #: ``postprocessed``. Read from the object's name; an archive written before the name
    #: carried it is raw, which is what it is.
    variant: str = ""
    #: The object's own name on the share, which is what an import names.
    object_name: str = ""
    #: ``-1`` where the provider cannot say.
    size: int = -1
    #: A link a person can open, where the provider has one. Absent for sftp, and for a
    #: webdav share whose URL needs credentials.
    url: Optional[str] = None


class ShareWorkspaceArchive(BaseModel):
    """One workspace archive on the configured share."""

    #: The share-safe reduction of the workspace's name it was published under, and the
    #: name an import offers the new workspace. Not a workspace id: the workspace this
    #: came from may be gone, may never have existed on the importing service, and is in
    #: any case not the one an import creates.
    slug: str = ""
    #: The object's own name on the share, which is what an import names.
    object_name: str = ""
    #: ``-1`` where the provider cannot say.
    size: int = -1
    #: A link a person can open, where the provider has one. Absent for sftp, and for a
    #: webdav share whose URL needs credentials.
    url: Optional[str] = None


class ShareListing(BaseModel):
    """What the share holds, and which provider answered.

    ``configured`` is False when this service has no share at all — a real answer, and a
    different one from an empty share. A client that conflated them would offer to import
    from nowhere, or claim a configured share was empty when it simply could not be read.
    """

    configured: bool = False
    share_type: str = ""
    #: **Newest campaign first**, ordered by the timestamp inside each campaign id (no
    #: provider reports a modification time). A campaign's ``raw`` and ``postprocessed``
    #: archives are two entries sharing an id, ordered by object name between themselves so
    #: that two calls cannot disagree.
    archives: list[ShareArchive] = Field(default_factory=list)
    #: The workspaces on the same share, by slug. A separate list rather than a ``kind``
    #: on one: the two carry different fields and a caller acts on them differently --
    #: importing a campaign restores it under its own id, importing a workspace creates a
    #: new one -- so a client that had to filter before it could render either would be
    #: one refactor away from offering the wrong verb.
    workspaces: list[ShareWorkspaceArchive] = Field(default_factory=list)


# -- validation / preview / authoring help (config editor) ------------------


class ValidationProblem(BaseModel):
    """One problem from :meth:`RobovastInterface.validate_project`.

    ``stage`` is the check that failed (``file``/``parse``/``schema``/
    ``scenario``/``generation``/plugin-ref/…); ``config``/``field`` locate it.

    ``severity`` states which of three answers this is, because a caller acts on them
    differently and the text alone cannot be branched on:

    - ``error`` — the campaign is wrong. It makes ``valid`` false.
    - ``advice`` — a checked fact worth saying (a large build context, a container with
      no memory limit). ``valid`` stays true; the campaign runs. An *advisory* check that
      could not run says so as advice too: it was never part of the verdict, so silence
      would be the only wrong answer and ``valid`` has nothing to lose.
    - ``unchecked`` — one of the checks a caller **asks for** (``check_world``,
      ``check_scenario``) could not run here, so *nothing* was learned about it either
      way. It makes ``valid`` false without being a defect in the file, and its message
      names what would settle it.
    """

    stage: str = ""
    config: Optional[str] = None
    field: Optional[str] = None
    message: str = ""
    severity: str = "error"


class ValidationReport(BaseModel):
    """Collect-all validation result (mirrors ``validate_project_file``).

    ``valid`` means every check this report covers ran **and** passed, so a caller may
    act on that one boolean — which is the only thing a boolean is good for. A check
    that could not run makes it false and appears as an ``unchecked`` problem: "I could
    not look" and "it is fine" are different answers, and a caller that reads only
    ``valid`` must not be handed the second when the first is true.

    ``world_checked`` and ``scenario_checked`` are three-state answers for the two checks a
    caller *asks* for: ``True`` it ran and passed, ``False`` it was asked for and could not
    run, ``None`` it was not asked for (``check_world`` / ``check_scenario`` false, or --
    for the scenario -- no scenario file to parse).

    They are not the only things here that need a container: composing the file runs an
    ``execution.generate`` generator and any variation declaring a helper image. Those carry
    no flag of their own because there is no request to answer -- nothing asks for them and
    they are never skipped on request, so two of the three states could not arise. When one
    cannot run it is reported the same way every unrunnable check is, as an ``unchecked``
    problem that makes ``valid`` false.
    """

    valid: bool = False
    world_checked: Optional[bool] = None
    #: Did the scenario parse in the image that would run it, imports and all? The
    #: question has no answer off the image: ``import osc.<library>`` resolves against
    #: what is installed there, so a scenario that parses on the service's host can die
    #: at its first line in every trial.
    scenario_checked: Optional[bool] = None
    problems: list[ValidationProblem] = Field(default_factory=list)
    configs: int = 0
    runs_per_config: int = 0
    total_trials: int = 0
    #: The jobs the trials are dispatched as: one per trial, unless ``execution.runs_per_job``
    #: packs runs into one.
    jobs: int = 0
    #: One sentence per pod group when ``execution.runs_per_job`` packs: which configurations
    #: share a pod, and why one keeps its own. Empty at one run per job. Every client shows
    #: these lines as they are, so the three surfaces say the same thing.
    pods: list[str] = Field(default_factory=list)


class RetriggerAxis(BaseModel):
    """One axis of a retrigger pre-flight.

    ``verdict`` is ``ok`` / ``upgradable`` / ``unknown`` / ``blocked``. ``unknown`` is not a
    failure: a campaign recorded before a given field existed is exactly the kind this exists
    to rescue, so it is reported and does not block. ``detail`` must be actionable -- for a
    blocked axis it names the artifact and how to obtain it.

    ``data`` carries the axis's structured findings (the pinned images, the resolved plugins,
    the migration steps), which differ per axis and so are not modelled field by field here --
    a caller that wants them knows which axis it asked about.
    """

    verdict: str = ""
    detail: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class RetriggerReport(BaseModel):
    """Whether a campaign can be re-run, per axis (mirrors ``retrigger.check``).

    Five axes, reported together on purpose: they fail independently, so learning about one at
    a time means fixing the config only to discover the image is gone as well.
    """

    campaign_id: str = ""
    runnable: bool = False
    blocking: list[str] = Field(default_factory=list)
    axes: dict[str, RetriggerAxis] = Field(default_factory=dict)


class MigrationMarker(BaseModel):
    """One decision a migration could not make, and where it is."""

    path: str = ""
    reason: str = ""


class WorkOrder(BaseModel):
    """A campaign materialised as a workspace to finish migrating by hand.

    Returned instead of a campaign id, because nothing was launched: what the caller gets is a file
    with work left in it. ``markers`` is what remains to decide -- and while any of them stands the
    config deliberately will not validate, since a partly-migrated one that loaded would run a
    different experiment than the campaign it came from.
    """

    workspace_id: str = ""
    config_path: str = ""
    reached: int = 0
    capability: str = ""
    markers: list[MigrationMarker] = Field(default_factory=list)


class VariationRemote(BaseModel):
    """Where a variation type's Module-Federation preview bundle is served from.

    Field-for-field what ``ServiceBase._plugin_remotes`` builds — the container name
    (``REMOTE_NAME``, defaulting to the entry-point name), the ``remoteEntry.js`` URL, and
    the exposed module.
    """

    name: str = ""
    remote_entry_url: str = ""
    module: str = ""


class VariationPreview(BaseModel):
    """One variation's web preview: its type, its resolved params, and its renderer."""

    variation_type: str = ""
    params: dict = Field(default_factory=dict)
    remote: Optional[VariationRemote] = None


class ServedContribution(ConfigViewContribution):
    """A contribution as the service serves it: the geometry, plus what went wrong collecting it.

    ``errors`` is not part of what a *variation* returns -- it is what the collection observed, one
    entry per hook that raised. Reported rather than swallowed: a view missing one variation's
    markers is indistinguishable from a variation that placed nothing.
    """

    errors: list[str] = Field(default_factory=list)


class PreviewConfiguration(BaseModel):
    """One resolved configuration a ``.vast`` expands to."""

    name: str
    #: The scenario parameters, i.e. what the trial is given.
    parameters: dict = Field(default_factory=dict)
    #: The resolved ``sim`` block: the world this configuration runs in and the plugin
    #: overrides on it. A different level from ``parameters`` rather than a subset —
    #: one says what the trial does, the other what it runs in.
    sim: dict = Field(default_factory=dict)
    #: The resolved ``sut`` block: how the system under test is configured for this
    #: configuration, as ``{"<source>.<path>": value}``. The third level beside the other
    #: two — what the trial does, what it runs in, and what is under test.
    sut: dict = Field(default_factory=dict)
    #: The ``_``-prefixed keys a variation wrote for other readers (``_map_file``,
    #: ``_path``, …). Shown behind a toggle, the way the desktop editor's ``--debug`` did.
    internals: dict = Field(default_factory=dict)
    #: Geometry and files the config view's panels draw. Typed rather than a bare dict so the
    #: generated web-UI types describe a marker; the models are the ones a variation returns.
    contribution: ServedContribution = Field(default_factory=ServedContribution)
    #: Per-variation preview descriptors (Phase 2b — Module Federation remotes /
    #: host-native built-ins); empty when a variation contributes no preview.
    previews: list[VariationPreview] = Field(default_factory=list)


class PreviewResponse(BaseModel):
    """Result of :meth:`RobovastInterface.preview_configurations`.

    ``state`` is ``ready`` for a preview that waited for the expansion (the default). A
    preview asked for with ``wait=False`` answers ``composing`` while the expansion runs in
    the background (``progress`` then counts its steps once the first is counted), ``ready``
    once every other field holds, and ``failed`` when the expansion raised, with ``error``
    saying why; the counts and ``configurations`` are empty in every state but ``ready``.
    ``stage`` says what a ``composing`` preview waits on before it can compose: the build of
    the image the campaign's simulator runs in, which the preview builds when it is not built
    yet. ``search`` marks a search ``.vast``, whose configurations are one sample of what it
    draws while it runs: their names are not ones a config filter can select.
    """

    state: Literal["composing", "ready", "failed"] = "ready"
    progress: Optional[StepProgress] = None
    stage: str = ""
    error: str = ""
    configs: int = 0
    runs_per_config: int = 0
    total_trials: int = 0
    #: The jobs the trials are dispatched as: one per trial, unless ``execution.runs_per_job``
    #: packs runs into one.
    jobs: int = 0
    #: One sentence per pod group when ``execution.runs_per_job`` packs: which configurations
    #: share a pod, and why one keeps its own. Empty at one run per job. Every client shows
    #: these lines as they are, so the three surfaces say the same thing.
    pods: list[str] = Field(default_factory=list)
    configurations: list[PreviewConfiguration] = Field(default_factory=list)
    truncated: bool = False
    #: Auxiliary containers this expansion actually ran — a variation's helper image, by
    #: container name. Composing a sweep is not always free: a variation may have to run a
    #: generator to produce what it varies, and then the answer cost a container. Empty is
    #: the common case, and means nothing but this process expanded the file.
    aux_containers: list[str] = Field(default_factory=list)
    search: bool = False
    #: The Config tab's third column, from ``visualization.config.panels`` of the same file —
    #: flattened, with a Module-Federation ``remote`` attached to a package-provided panel.
    config_panels: list[dict] = Field(default_factory=list)


class WorldDescription(BaseModel):
    """What a campaign's world offers — :meth:`RobovastInterface.describe_world`.

    The vocabulary inside ``components`` and ``overridable`` is the **simulator's**, not
    RoboVAST's: a backend answers in its own terms (roqsim reports geoms and actuators; a
    different simulator would report its own objects) and RoboVAST only fixes the shape. Hence
    plain mappings rather than modeled fields — typing them here would make this the second
    place a simulator's schema is written down, and the two would disagree.

    ``image`` is not decoration. Which world a ref resolves to depends on what is *installed*,
    so this answer is only true for that image — a caller comparing two answers has to know
    whether it is comparing worlds or images.
    """

    #: The simulator backend that answered, the image it was asked in, and what it cost --
    #: seconds, because the first call against a cold image pulls it.
    backend: str = ""
    image: str = ""
    duration_s: float = 0.0
    #: The world as the simulator resolved it, and whether it came from an installed package.
    world: str = ""
    packaged: bool = False
    #: Everything the world is built from (a path world's YAML chain and its MJCF/meshes).
    inputs: list[str] = Field(default_factory=list)
    #: Each component under the address an override names it by, with the paths that
    #: exist. Named ``components`` because that is what the world document calls them and
    #: what an override path is spelled with (``components.robot.lidar.rays``); the payload
    #: key lagged that rename, and a ``.vast``'s own unrelated top-level ``plugins:``
    #: (variation packages) made the old name a collision as well as a mismatch.
    components: list[dict] = Field(default_factory=list)
    #: The entities the world compiles — ``None`` unless asked for, since it costs a build.
    entities: Optional[list[str]] = None
    #: What the world's start state holds that will not stop it from loading but is likely to
    #: make a run misbehave, as the simulator words it: ``{"check", "message", "hint"}`` each
    #: (roqsim: two bodies placed inside one another). Comes with ``entities``, from the reset
    #: that follows the same build; ``None`` when the world was not reset, ``[]`` when its start
    #: state has nothing to say. ``validate_project`` reports each one as advice.
    warnings: Optional[list[dict]] = None
    #: ``{"fields": [...], "targets": {...}}``: the model values a run may change, and (when a
    #: target glob was given) the objects that can be named with their current values.
    overridable: dict = Field(default_factory=dict)
    #: Transport plugins the simulator left out of the build that answered this — a describe
    #: publishes nothing, so a bridge contributes nothing to it but a way to fail. Reported
    #: because ``entities`` was arrived at without them.
    dropped_transport: list[str] = Field(default_factory=list)
    #: Why a half of the answer is missing, when the simulator could produce only part of it
    #: (``{"build": "..."}`` with ``entities`` left ``None``, or ``{"reset": "..."}`` with
    #: ``warnings`` left ``None``). Empty when the reply is complete — and a caller must read it
    #: before concluding that a null ``entities`` means the world compiles none.
    errors: dict = Field(default_factory=dict)


class VariationTypeParam(BaseModel):
    """One parameter of a variation type (from its pydantic model)."""

    name: str
    type: str = ""
    required: bool = False
    default: Optional[object] = None
    description: Optional[str] = None


class VariationTypeInfo(BaseModel):
    """A registered ``robovast.variation_types`` entry point + its params."""

    name: str
    summary: str = ""
    params: list[VariationTypeParam] = Field(default_factory=list)


class VariationTypesResponse(BaseModel):
    types: list[VariationTypeInfo] = Field(default_factory=list)


# -- results data query (eval viewer) ---------------------------------------


class DataTable(BaseModel):
    """One queryable table, as :meth:`describe_campaign_data` reports it."""

    #: The schema the table is in: ``main`` for views and tables, ``campaign`` for the
    #: campaign's record. Spelled ``schema_`` because the bare name is a pydantic attribute,
    #: and serialised as ``schema`` -- which is the key every client path hands on, so a
    #: reader looking it up finds it.
    schema_: str = Field("", alias="schema")
    table: str = ""
    #: ``name TYPE`` per column; empty until the table is built for some run.
    columns: list[str] = Field(default_factory=list)
    rows: Optional[int] = None
    #: ``view``, ``table`` (built per run on first use) or ``record`` (the campaign schema).
    kind: str = ""
    #: For a built-per-run table: how many runs it covers, and for how many it is built.
    runs: Optional[int] = None
    built: Optional[int] = None
    #: Runs the table has no rows for, or only the rows from before a topic stopped decoding
    #: (counted in ``built``), keyed by run, with the reason (at most a sample of them).
    failed: dict[str, str] = Field(default_factory=dict)
    description: str = ""
    column_notes: dict = Field(default_factory=dict)

    model_config = {"populate_by_name": True, "serialize_by_alias": True}


class DataDescribe(BaseModel):
    """Schema of a campaign's tables, views and ``campaign`` record.

    Each ``tables`` entry is a :class:`DataTable`, whose schema is the key ``schema`` in
    every dump it appears in.
    """

    campaign_id: str
    tables: list["DataTable"] = Field(default_factory=list)
    note: str = ""


class TrackDeviation(BaseModel):
    """How far one recorded track stayed from a path its configuration contributed.

    Computed over **every** pose of the track, so ``points`` is the whole recording rather
    than a sample of it. ``planar`` says whether heights were ignored: a path
    whose points state no height (a floor plan's) is compared in the plane, since the tracked
    frame sits above the floor -- and both lengths are then measured in the plane too, so the
    two are comparable.
    """

    campaign_id: str
    config_name: str
    run_id: int
    source: str
    frame: str
    marker_label: str = ""
    planar: bool = True
    points: int = 0
    mean_m: Optional[float] = None
    max_m: Optional[float] = None
    path_length_m: float = 0.0
    #: How far the track itself ran, summed between consecutive poses on the measurement clock.
    track_length_m: float = 0.0
    #: ``path_length_m / track_length_m``: how much of the driving the path accounts for. 1.0 is
    #: a track as short as the path it followed; below it, the run drove further than the path is
    #: long. ``None`` for a track that did not move.
    efficiency: Optional[float] = None


class ArrowQueryRequest(BaseModel):
    """A read-only ``SELECT`` answered as an Arrow IPC stream (``POST /campaigns/{id}/query.arrow``).

    The typed twin of ``query.csv``: a ``LIST`` column arrives as a list and every column in
    its type, with no row cap. What ``robovast-data`` reads a service's tables through.
    """

    sql: str
    #: The caller's own relations the query may name beside the campaign's tables: each an
    #: Arrow IPC stream, base64-encoded, registered under its name for this query alone.
    tables: Optional[dict[str, str]] = None


class DataQueryResult(BaseModel):
    """Rows from a read-only ``query_campaign_data_sql``."""

    campaign_id: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    # Present when the reply was cut at its size ceiling, or leaves out runs a table could
    # not be built for (see ``data_query.query_data_db``). Carried on the model so the
    # hint survives the HTTP path, not just the in-process one.
    note: Optional[str] = None


class ScreenshotFrame(BaseModel):
    """A rendered screenshot, as :meth:`RobovastInterface.campaign_screenshot` returns it.

    Two things, because a render has two lives: the bytes this caller holds now, and the copy
    the service keeps so the render can be fetched again -- by this caller later, or by anyone
    it hands the address to. ``robovast.service.screenshot`` states how long it is kept.
    """

    #: A local file holding the PNG. Remove it with ``robovast.service.screenshot.discard``,
    #: which removes a transient copy and leaves a kept render alone, so the caller need not
    #: know which of the two it was given.
    path: str
    #: The render's name under :meth:`Routes.campaign_screenshot_frame`. Empty when the
    #: service kept no copy, so there is nothing to address.
    name: str = ""


class SceneStatus(BaseModel):
    """Whether this run's 3D geometry is ready, and if not, what is happening about it.

    *Say why you are about to wait, before you wait.* A
    scene is compiled on demand, in the campaign's own image, and cached by world identity;
    the first viewer of a given world pays for it and everyone after reads it from disk.

    Reading it never starts anything: that is ``POST .../scene/run``. A ``GET`` that launched a 2 GB
    image pull would fire on a browser prefetch or a strict-mode double render.
    """

    campaign_id: str
    config_name: str = ""
    run_id: str = ""
    #: Ready to fetch: the scene is in the cache and ``url`` points at it.
    cached: bool = False
    #: Nothing cached yet, so a viewer must POST to have it built. False when cached.
    generation_required: bool = False
    #: Someone is building this exact world right now; a second request joins rather than duplicating.
    in_progress: bool = False
    #: Which step the wait is on, so a panel can name it instead of spinning: ``queued`` (no node
    #: has taken the build yet) / ``pulling`` (a 2 GB image onto a fresh node — the dominant cold
    #: cost, and where an image this host cannot reach stalls) / ``starting`` / ``compiling`` /
    #: ``""`` when nothing is running.
    stage: str = ""
    #: The cluster's own words for that step, if any — a pod's ``ImagePullBackOff`` message,
    #: say. Shown beside the stage and never in place of it: the stage is what a client branches on,
    #: this is what only a human can read. It is why a wait that will never end says so in seconds
    #: rather than at the build's deadline.
    stage_detail: str = ""
    #: Size of the cached scene, 0 when there is none: what a browser fetches at most, since one
    #: that accepts gzip is served the compressed copy.
    bytes: int = 0
    #: Where the scene (one glTF file) is served from, once cached.
    url: str = ""
    #: The world identity this run needs, for display and for diagnosis when geometry looks wrong.
    world: str = ""
    #: False when the run's recording carries no overrides: geometry is compiled from the *bare*
    #: world, which is wrong for a run that varied it. Surfaced rather than silently assumed.
    overrides_known: bool = True
    #: Set when geometry cannot be produced at all, naming the reason.
    error: str = ""
    #: One human sentence, for a client to show or an agent to repeat.
    note: str = ""


class PlotSpec(BaseModel):
    """One declared plot: a runnable query plus the Vega-Lite spec that charts it."""

    title: str = ""
    query: str = ""
    vega_lite: dict = Field(default_factory=dict)


class CampaignPlotsResponse(BaseModel):
    """User-declared plots for a campaign (from its snapshot ``.vast``
    ``evaluation.plots``). Each entry is ``{title, query, vega_lite}``."""

    campaign_id: str
    plots: list["PlotSpec"] = Field(default_factory=list)


class PlaybackTimeline(BaseModel):
    """The table and column defining a non-ROS run's playback range.

    Typed rather than a bare dict because the run view feeds ``table`` straight into a
    query: as ``Optional[dict]`` the generated client saw ``{}``, and only a hand-written
    type that happened to say ``string`` kept that call type-checking.
    """

    table: str = ""
    time_column: str = "timestamp"


class CampaignPanelsResponse(BaseModel):
    """The run-view panels for a campaign: the ones its snapshot ``.vast``
    declares under ``visualization.results.run_view.panels``, plus the
    contributed ones no ``.vast`` has to write (the ``playback`` transport
    always, a ``scene3d`` for a simulator that records its scene state). Each entry
    is the flattened panel dict (``type`` + ``position`` + panel-specific data
    bindings), rendered by the web run-view against the campaign's results tables.
    ``timeline`` (optional, ``visualization.results.run_view.timeline``) names
    the table + column that defines the playback range for non-ROS runs.
    ``transport_only`` answers, for the run view, whether any of it is content."""

    campaign_id: str
    panels: list[dict] = Field(default_factory=list)
    timeline: Optional["PlaybackTimeline"] = None
    #: Whether the served list holds nothing but the always-on transport -- i.e. this run view has
    #: nothing to look at, and the web UI says so and points at **Edit visualization**. The served
    #: list is never empty, so "bare" cannot be its length; and which panels a campaign gets
    #: without asking is settled here, where they are merged in (a simulator that records its scene
    #: state contributes its own ``scene3d``, which *is* content), rather than in the web UI, which would
    #: then have to spell the contributed types a second time.
    transport_only: bool = False


# The costmap frame endpoint is not on this interface: ``robovast_nav`` ships it as a
# package-provided service endpoint (``robovast.service_endpoints`` group). See
# ``robovast.service.endpoint_plugin`` for the generic mechanism.


class CampaignVisualization(BaseModel):
    """One ``evaluation.visualization`` notebook workload + the node levels it
    defines a notebook for (a subset of ``run``/``config``/``batch``/``campaign``).
    A ``batch`` notebook is only reachable on a search campaign, whose tree has the
    batch nodes to select."""

    name: str
    levels: list[str] = Field(default_factory=list)


class CampaignVisualizationsResponse(BaseModel):
    """The notebook workloads declared for a campaign (its snapshot ``.vast``
    ``evaluation.visualization``). The web Explorer renders one tab per workload and
    fetches the executed HTML per selected node via :meth:`render_campaign_notebook`."""

    campaign_id: str
    workloads: list[CampaignVisualization] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# The interface
# ---------------------------------------------------------------------------


class ServiceError(OSError):
    """A refusal from the service, carrying what the service actually said.

    A plain ``raise_for_status()`` in the HTTP transport discards FastAPI's
    ``{"detail": ...}`` body, so every 4xx reaches an MCP tool or the CLI as
    ``"400 Client Error: Bad Request for url: http://…?as=text&lines=200"`` — the status
    line and the URL, with the actual message dropped. The service's refusals are written
    to say what to do next ("is a binary file — read it as bytes…", "stop it first"), and
    none of that survives the trip, while the web UI, which parses ``detail`` itself, sees
    the real text: two client families, two answers about the same call.

    Subclasses ``OSError`` deliberately: ``requests.HTTPError`` already did (via
    ``IOError``), so every existing ``except OSError`` — notably
    :data:`robovast.mcp_server.data_access._REPORTED`, which relies on it to turn a
    service-side SQL rejection into a reported error rather than a traceback — keeps
    working unchanged.

    ``include_traceback = False``: what the service said is the whole of the report -- a
    bug on its side already arrives rendered with the frames it broke in -- and the frames
    on this side are the HTTP transport's, which name nothing.
    """

    include_traceback = False

    def __init__(self, status: int, detail: str, url: str = "", code: str = "",
                 next_step: str = ""):
        self.status = status
        self.detail = detail
        self.url = url
        #: The refusal's class, from :data:`ERROR_CODE_HEADER`; ``""`` when the service
        #: named none. What a caller branches on, the detail being what it prints.
        self.code = code
        #: The command that moves the caller forward, from :data:`NEXT_STEP_HEADER`;
        #: ``""`` when there is none.
        self.next_step = next_step
        super().__init__(detail)


class ServiceUnreachable(OSError):
    """No robovast-service answered at the URL a client was given.

    Not a refusal: nothing answered, so there is no status and no ``detail``. What a
    caller needs is the address it tried and the socket-level reason, in one sentence --
    ``requests`` wraps that reason in two layers of pool and retry bookkeeping, and the
    resulting paragraph, printed with the frames it was raised through, read as a crash
    in the client rather than as a service that is down.

    ``include_traceback = False``, as for :class:`ServiceError`: the frames are the HTTP
    transport's and name nothing the reader can act on.
    """

    include_traceback = False

    def __init__(self, url: str, reason: str):
        self.url = url
        self.reason = reason
        super().__init__(f"no robovast-service answered at {url}: {reason}")


#: Header naming the CLASS of a refusal, for the few whose class a caller must act on
#: rather than print. The message says what happened and is written for a person; a client
#: that has to *behave* differently -- degrade to "unchecked", report the deployment rather
#: than the image -- cannot get that from prose without matching on it, and a message
#: matched on by a client is one nobody may reword.
#:
#: A header rather than a field in the body: the body is FastAPI's ``{"detail": ...}`` for
#: every refusal the service composes, and one shape for all of them is worth more than a
#: second shape for the handful that carry a code.
ERROR_CODE_HEADER = "x-robovast-error"

#: Header carrying an :class:`~robovast.common.errors.ActionableError`'s ``next_step``: the
#: literal command that moves the caller forward. Absent when the refusal has none.
NEXT_STEP_HEADER = "x-robovast-next-step"

#: No command can be run in a container on this deployment --
#: :class:`~robovast.common.errors.ExecPathUnavailable` crossing HTTP. Every code is a fact
#: a client acts on; there is no code for "something went wrong", which is what the status
#: and the detail already say.
EXEC_PATH_UNAVAILABLE = "exec_path_unavailable"

#: The operation exists on the interface but the implementation answering does not offer it --
#: :class:`UnsupportedOperation` crossing HTTP. A client acts on it by not retrying and not
#: blaming its input.
UNSUPPORTED_OPERATION = "unsupported_operation"


class UnsupportedOperation(ServiceError):
    """An operation this implementation does not offer, refused by name.

    One sentence, ``<operation> is not supported by the <implementation> implementation``,
    followed by a hint when there is somewhere else to go. One sentence on both sides of HTTP: a service raises
    it, the app maps it to ``501`` with the sentence as ``detail`` and
    :data:`UNSUPPORTED_OPERATION` in :data:`ERROR_CODE_HEADER`, and the HTTP transport hands a
    caller a :class:`ServiceError` carrying that status, code and sentence -- so the CLI, the
    MCP tools, the web UI and a raw HTTP client all print the same line. Across the wire the
    class is that :class:`ServiceError` and the code is what identifies it; in process it is
    this exception itself, so an MCP mounted inside the service reports what a remote one
    does without matching on the words.

    A refusal that names the implementation cannot be mistaken for bad input (``400``), a
    conflict to retry after (``409``), a bug (``500``) or success -- an operation accepted and
    quietly not done.

    An implementation raises it for itself, in its own class, never as an inherited default,
    so ``grep UnsupportedOperation`` lists every operation an implementation does not offer.
    """

    STATUS = 501

    def __init__(self, operation: str, implementation: str, hint: str = ""):
        self.operation = operation
        self.implementation = implementation
        self.hint = hint
        where = (f"by the {implementation} implementation" if implementation
                 else "by this service")
        sentence = f"{operation} is not supported {where}"
        super().__init__(self.STATUS, f"{sentence}. {hint}" if hint else sentence,
                         code=UNSUPPORTED_OPERATION)


#: A text read of a binary file -- :class:`BinaryFile` crossing HTTP.
BINARY_FILE = "binary_file"


class BinaryFile(ServiceError, ValueError):
    """A text read refused because the file is binary.

    ``url`` is the route that serves the file's bytes, relative to the service's origin. A
    ``ValueError`` like any refused input, so the app answers ``400``, with
    :data:`BINARY_FILE` in :data:`ERROR_CODE_HEADER`; the HTTP transport raises this class
    again from that code, so a caller catches one type wherever the service runs.
    """

    STATUS = 400

    def __init__(self, address: str, detail: str = ""):
        name = address.rstrip("/").rsplit("/", 1)[-1]
        super().__init__(
            self.STATUS,
            detail or (f"{name} is a binary file — read it as bytes (GET the address "
                       "without 'as=text', or 'vast files get'), or download the "
                       "campaign archive."),
            url=Routes.file(address), code=BINARY_FILE)
        self.address = address


API_VERSION = "0"

#: The port a robovast-service listens on unless told otherwise, and the one every
#: client probes to find a local one. Here rather than beside either the server or
#: the deployment because both need it and so does a client that has neither: it was
#: declared twice, in ``service/app.py`` and in the cluster deploy manifests, which
#: is one edit away from a client probing a port nothing listens on.
DEFAULT_PORT = 8800

#: The wall-clock cap on one ``exec_in_container`` command; anything needing longer wants
#: a campaign. Part of the wire contract, not an implementation detail of either side: the
#: server enforces it and the client sizes its read timeout by it, so a client install --
#: which has no server -- still has to know the number.
COMMAND_LIMIT_S = 300


def campaign_archive_query(raw: bool) -> dict:
    """The query of :meth:`Routes.campaign_archive`: the campaign with its built tables, or
    with ``raw=true`` its records alone. One spelling for the transport, the CLI helpers and
    the MCP's link."""
    return {"raw": "true"} if raw else {}


class Routes:
    """Canonical HTTP paths — shared by the service app and the HTTP client so
    the two bindings cannot drift."""

    VERSION = "/version"
    HEALTHZ = "/healthz"
    #: Exchange the shared secret for a session cookie. Served, so the dev proxy and the
    #: middleware's public-path list must both know it — hence a member here rather than
    #: a literal at the route.
    LOGIN = "/login"
    USAGE = "/usage"
    #: Recent usage, sampled in the serving process. Under ``/usage`` because it IS usage --
    #: the same reading over time rather than the same reading now -- which also keeps it
    #: inside a dev-proxy prefix that already exists.
    USAGE_HISTORY = "/usage/history"
    #: The operator surface: what version is running and whether something newer is
    #: published (GET), the roll onto it (POST), and this service's own log. One prefix so
    #: the dev proxy needs one entry and the generated route table reads as one section.
    ADMIN_UPGRADE = "/admin/upgrade"
    #: What this service is configured with, read back out of its own environment.
    ADMIN_CONFIG = "/admin/config"
    #: The service's rebuildable caches: what they hold (GET), and clearing them (DELETE).
    ADMIN_CACHE = "/admin/cache"
    #: What this service DID -- durable, unlike the log above it. Cursor-keyed, and its own
    #: route rather than a field on a polled payload, per the tiers in docs/http_api.rst.
    ADMIN_EVENTS = "/admin/events"
    ADMIN_LOG = "/admin/log"
    ADMIN_LOG_STREAM = "/admin/log/stream"
    #: What the MCP tools were asked and what they answered: the per-tool ranking, the call
    #: log behind it, and that log as a CSV export. Under ``/admin`` because it describes
    #: this serving process's own surface rather than any campaign.
    ADMIN_MCP_TOOLS = "/admin/mcp-tools"
    ADMIN_MCP_CALLS = "/admin/mcp-calls"
    ADMIN_MCP_CALLS_CSV = "/admin/mcp-calls.csv"
    CAMPAIGNS = "/campaigns"
    #: SSE stream of the campaign list — a server-side loop over the same
    #: ``list_campaigns`` pull (``CAMPAIGNS`` above stays the authoritative read for
    #: MCP / the CLI), pushing the full list on connect and on every change.
    CAMPAIGNS_STREAM = "/campaigns/events"
    WORKSPACES = "/workspaces"
    #: The file side channel: POST an address for a grant, then PUT the bytes to the
    #: token URL. Not workspace-scoped — the request carries a ``/sources`` address.
    UPLOADS = "/uploads"
    UPLOAD = "/uploads/{token}"
    #: Taking a campaign in. ``CAMPAIGN_ARCHIVES`` is the archive side channel (POST for a
    #: grant, PUT the bytes to the token URL, exactly as ``UPLOADS`` above); it stores the
    #: archive and stops there. ``CAMPAIGN_IMPORT`` is the import itself, and is what every
    #: caller uses — an upload, a CLI, the MCP tool — so the operation has one entrance.
    #:
    #: Two distinct words rather than a singular/plural pair: ``/campaigns/import`` beside
    #: ``/campaigns/imports`` is a difference no reader spots. Neither can shadow a campaign
    #: id, since those must match ``<name>-<timestamp>`` (``is_campaign_dir``).
    CAMPAIGN_ARCHIVES = "/campaigns/archives"
    CAMPAIGN_ARCHIVE_UPLOAD = "/campaigns/archives/{token}"
    CAMPAIGN_IMPORT = "/campaigns/import"
    #: Delete several campaigns in one call. ``POST`` with the ids in the body rather than
    #: ``DELETE`` on a collection: a list of ids is not a path, and a body on ``DELETE`` is
    #: what proxies and clients drop. Cannot shadow a campaign id, as above.
    CAMPAIGNS_DELETE = "/campaigns/delete"
    #: What is on the configured share, read by the service with the service's own
    #: credentials. Its own namespace rather than under ``/campaigns``: the share is a
    #: separate system, and what it holds is not a subset of what this service has --
    #: a campaign can be cleaned up here while its archive stays up there.
    SHARE_ARCHIVES = "/share/archives"
    #: Authoring help — static, no workspace (config editor).
    CONFIG_SCHEMA = "/config/schema"
    VARIATION_TYPES = "/variation_types"

    @staticmethod
    def workspace(workspace_id: str) -> str:
        return f"/workspaces/{workspace_id}"

    #: The two **content** namespaces. Everything else in this table is a *control*
    #: namespace: a fixed vocabulary of service-owned verbs. File content lives apart
    #: from it so that no user-chosen name can ever be shadowed by a route — including
    #: routes added later. See :mod:`robovast.client.file_address`.
    RESULTS = f"/{file_address.RESULTS}"
    SOURCES = f"/{file_address.SOURCES}"

    @staticmethod
    def file(address: str) -> str:
        """The URL for a file address — which *is* the address (see file_address)."""
        return address if address.startswith("/") else f"/{address}"

    @staticmethod
    def workspace_archive(workspace_id: str) -> str:
        # The workspace's project files as one tar.gz. Named here like every other path so
        # the web UI's download link and the route serving it are one string.
        return f"/workspaces/{workspace_id}/archive"

    @staticmethod
    def workspace_share(workspace_id: str) -> str:
        # Publish that archive to the configured share. A verb on the workspace rather than
        # on the share, because the service uploads it with its own credentials.
        return f"/workspaces/{workspace_id}/share"

    @staticmethod
    def workspace_validate(workspace_id: str) -> str:
        return f"/workspaces/{workspace_id}/validate"

    @staticmethod
    def workspace_preview(workspace_id: str) -> str:
        return f"/workspaces/{workspace_id}/preview"

    @staticmethod
    def workspace_world(workspace_id: str) -> str:
        # What the campaign's simulator says its world provides -- answered by the simulator's
        # own image, so it is a workspace verb rather than static authoring help.
        return f"/workspaces/{workspace_id}/world"

    @staticmethod
    def variation_asset(name: str, path: str) -> str:
        # A variation plugin's web-preview asset (Module Federation remoteEntry + chunks).
        return f"/variation_types/{name}/assets/{path}"

    @staticmethod
    def panel_types_asset(name: str, path: str) -> str:
        # A package-provided run-view panel's web asset (Module Federation remoteEntry +
        # chunks), served from the providing plugin's ``WEB_PANEL`` dir.
        return f"/panel_types/{name}/assets/{path}"

    @staticmethod
    def campaign_panel_asset(campaign_id: str, path: str) -> str:
        # A user-authored ``custom`` panel's bundle, staged into the campaign's _config/.
        return f"/campaigns/{campaign_id}/panel_assets/{path}"

    @staticmethod
    def upload(token: str) -> str:
        return f"/uploads/{token}"

    @staticmethod
    def campaign_archive_upload(token: str) -> str:
        return f"/campaigns/archives/{token}"

    @staticmethod
    def campaign(campaign_id: str) -> str:
        # The campaign resource itself — DELETE removes its directory wholesale. GET is
        # not served; use the sub-resources below.
        return f"/campaigns/{campaign_id}"

    @staticmethod
    def campaign_status(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/status"

    @staticmethod
    def campaign_search_history(campaign_id: str) -> str:
        # Namespaced under `search/` rather than a flat `search-history`: a quality-diversity
        # archive and a multi-objective Pareto front are already produced by shipped strategies
        # and have no live view, so `search/archive` and `search/front` are the obvious
        # neighbours. A namespace costs nothing now and saves renaming a published route later.
        return f"/campaigns/{campaign_id}/search/history"

    @staticmethod
    def campaign_stop(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/stop"

    @staticmethod
    def campaign_scheduling(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/scheduling"

    @staticmethod
    def campaign_retrigger(campaign_id: str) -> str:
        # Under the SOURCE campaign, because that is what the request identifies; the campaign
        # it creates is new and is named in the response.
        return f"/campaigns/{campaign_id}/retrigger"

    @staticmethod
    def campaign_retrigger_workspace(campaign_id: str) -> str:
        # Under the source campaign like the retrigger itself: the request identifies it, and what
        # it creates is named in the response.
        return f"/campaigns/{campaign_id}/retrigger/workspace"

    @staticmethod
    def campaign_retrigger_check(campaign_id: str) -> str:
        # GET, not POST: it changes nothing and costs nothing, which is the whole point of
        # having it beside the retrigger rather than inside it.
        return f"/campaigns/{campaign_id}/retrigger/check"

    #: The data plane: every route that moves a campaign's or a slot's bytes as a tar
    #: stream. One prefix, so a front can hand it to its own process and a pod's token can
    #: be confined to it (``auth.scope_allows``). The paths below carry the prefix in full:
    #: the data app answers them at the same address whether it is mounted into the
    #: control plane's app or served on its own behind a front.
    DATA = "/data"

    @staticmethod
    def campaign_archive(campaign_id: str) -> str:
        # The campaign as a tar.gz, streamed from the service's tree. Named here like every
        # other path so the MCP's download link and the route serving it are one string.
        return f"{Routes.DATA}/campaigns/{campaign_id}/archive"

    @staticmethod
    def campaign_export_download(campaign_id: str, export_id: str) -> str:
        # A finished export's file. On the data plane like the archive: it is a campaign's
        # bytes leaving the service, and a ``campaign:<id>`` token may fetch it.
        return f"{Routes.DATA}/campaigns/{campaign_id}/exports/{export_id}"

    @staticmethod
    def campaign_inputs(campaign_id: str) -> str:
        # What a job pod is given: the campaign's `_config/` and `_transient/`, flattened,
        # with only the named jobs' own documents from the latter.
        return f"{Routes.DATA}/campaigns/{campaign_id}/inputs"

    @staticmethod
    def campaign_outputs(campaign_id: str) -> str:
        # Where a pod delivers what it produced. A control route on purpose: `/results`
        # has no write verb, and must not grow one.
        return f"{Routes.DATA}/campaigns/{campaign_id}/outputs"

    @staticmethod
    def campaign_live(campaign_id: str) -> str:
        """A run's tables as it records, as server-sent events.

        ``?run=<config>/<run_id>&tables=a,b``. On the data plane because it is answered
        by the process the pods' deliveries land in, which is where the decoder can follow
        a recording as it is appended to; a finished run's rows are the SQL's.
        """
        return f"{Routes.DATA}/campaigns/{campaign_id}/live"

    @staticmethod
    def campaign_frame(campaign_id: str) -> str:
        """One camera frame of a run as JPEG: ``?run=<config>/<run_id>&topic=<topic>[&t=<s>]``.

        The nearest frame at or before ``t`` (the newest without it), its stamp in the
        ``X-Frame-Time`` header. On the data plane beside ``live``: a running run's frame
        comes from the watcher following its recording there.
        """
        return f"{Routes.DATA}/campaigns/{campaign_id}/frame"

    @staticmethod
    def campaign_frame_index(campaign_id: str) -> str:
        """The stamps of every frame of a run's image topic: ``?run=<config>/<run_id>&topic=``."""
        return f"{Routes.DATA}/campaigns/{campaign_id}/frame-index"

    @staticmethod
    def campaign_points(campaign_id: str) -> str:
        """One point cloud of a run as an Arrow IPC stream, one column per field:
        ``?run=<config>/<run_id>&topic=<topic>[&t=<s>][&after=1]``.

        The cloud at or before ``t`` (the last without it), or with ``after`` the first one
        strictly after ``t`` (the first of the run without it), which is how a reader steps
        through a topic. Its stamp is the ``X-Frame-Time`` header. Beside ``frame`` on the
        data plane: the bytes come from the recording.
        """
        return f"{Routes.DATA}/campaigns/{campaign_id}/points"

    @staticmethod
    def staged(slot: str) -> str:
        # A scratch tree the control plane stages for one pod, by its slot name.
        return f"{Routes.DATA}/staged/{slot}"

    @staticmethod
    def campaign_logs(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/logs"

    @staticmethod
    def campaign_logs_stream(campaign_id: str) -> str:
        # SSE transport over ``campaign_logs``: the same ``cursor``, ``phase``,
        # ``min_level`` and ``grep`` query parameters, rows pushed as the phase files
        # change, resumed from the cursor a client carries in ``Last-Event-ID``. The pull
        # endpoint above stays the authoritative read for MCP.
        return f"/campaigns/{campaign_id}/logs/stream"

    @staticmethod
    def campaign_jobs(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/jobs"

    @staticmethod
    def job_stop(campaign_id: str) -> str:
        # ``job_name`` is a query param for the same reason as ``job_log`` below: a job
        # name may be "<config>/<run>", which contains a '/'.
        return f"/campaigns/{campaign_id}/job-stop"

    @staticmethod
    def job_log(campaign_id: str) -> str:
        # ``job_name`` is a query param (it may contain '/', e.g. a local
        # "<config>/<run>" id), so it never has to be path-encoded.
        return f"/campaigns/{campaign_id}/job-log"

    @staticmethod
    def job_state(campaign_id: str) -> str:
        # Same ``job_name``-as-query-param reason as ``job_log``: it may contain '/'.
        return f"/campaigns/{campaign_id}/job-state"

    @staticmethod
    def job_exec(campaign_id: str) -> str:
        # POST: it changes the run, unlike ``job_state``. Same ``job_name``-as-query reason.
        return f"/campaigns/{campaign_id}/job-exec"

    @staticmethod
    def job_log_stream(campaign_id: str) -> str:
        # SSE transport over ``job_log``: the same ``job_name`` query param, resumed by cursor.
        return f"/campaigns/{campaign_id}/job-log/stream"

    @staticmethod
    def job_tap(campaign_id: str) -> str:
        # SSE only, never a pull: a tap is a bounded live relay, not a record to page through.
        # ``?job_name=&selection=a,b&max_seconds=``, the job as a query param for the same
        # reason as ``job_log``. Not resumable: what a tap printed before a reconnect is gone.
        return f"/campaigns/{campaign_id}/job-tap"

    #: Object-store bucket cleanup (server-side; not campaign-scoped in the path
    #: because it also serves the "all campaigns" case).

    #: Experiment image builds (declared by a project's ``build:`` section).
    IMAGE_BUILDS = "/image-builds"

    @staticmethod
    def image_build_status(build_id: str) -> str:
        return f"/image-builds/{build_id}/status"

    @staticmethod
    def image_build_log(build_id: str) -> str:
        return f"/image-builds/{build_id}/log"

    #: Diagnostic command execution in an experiment image. POST runs a command,
    #: DELETE stops the held container. Produces no campaign, so it is not under
    #: ``/campaigns``.
    EXEC = "/exec"
    #: Resolves the image EXEC would use, without running anything.
    EXEC_RESOLVE_IMAGE = "/exec/resolve-image"

    @staticmethod
    def campaign_scene(campaign_id: str) -> str:
        # Control route: status only, and never starts work (see SceneStatus).
        return f"/campaigns/{campaign_id}/scene"

    @staticmethod
    def campaign_scene_run(campaign_id: str) -> str:
        # ``<noun>/run``, as postprocessing and share already are.
        return f"/campaigns/{campaign_id}/scene/run"

    @staticmethod
    def workspace_scene(workspace_id: str) -> str:
        # The config view's geometry: the world a .vast declares, before anything has run. Status
        # only, like its campaign sibling and for the same reason.
        return f"/workspaces/{workspace_id}/scene"

    @staticmethod
    def workspace_scene_run(workspace_id: str) -> str:
        return f"/workspaces/{workspace_id}/scene/run"

    @staticmethod
    def workspace_scene_asset(workspace_id: str, path: str) -> str:
        # A separate route from the campaign's, but the SAME cache behind it -- an entry is keyed
        # by world identity, so a project and a campaign built from it share one.
        return f"/workspaces/{workspace_id}/scene_assets/{path}"

    @staticmethod
    def campaign_screenshot(campaign_id: str) -> str:
        # A POST: it *runs* the simulator, in the campaign's own image. No status sibling —
        # the render is synchronous, so its result and its reason arrive in the response.
        return f"/campaigns/{campaign_id}/screenshot"

    @staticmethod
    def campaign_screenshot_frame(campaign_id: str, name: str) -> str:
        # A kept render, fetched again by a GET. Its own segment rather than a child of the POST
        # above, so the route that runs the simulator and the one that only serves bytes cannot
        # be mistaken for each other.
        return f"/campaigns/{campaign_id}/screenshots/{name}"

    @staticmethod
    def campaign_scene_asset(campaign_id: str, path: str) -> str:
        # The scene's bytes, served from the shared cache like a panel bundle. A separate first
        # segment from ``scene`` on purpose: ``scene/run`` would otherwise collide with a cached file
        # called ``run``.
        return f"/campaigns/{campaign_id}/scene_assets/{path}"

    @staticmethod
    def campaign_postprocessing(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/postprocessing"

    @staticmethod
    def campaign_tables(campaign_id: str) -> str:
        # DELETE clears the campaign's built tables; its sibling below builds them.
        return f"/campaigns/{campaign_id}/tables"

    @staticmethod
    def campaign_tables_build(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/tables/build"

    @staticmethod
    def campaign_exports(campaign_id: str) -> str:
        # POST starts an export; the file itself is fetched on the data plane
        # (``campaign_export_download``), where every route that moves a campaign's bytes is.
        return f"/campaigns/{campaign_id}/exports"

    @staticmethod
    def campaign_export(campaign_id: str, export_id: str) -> str:
        return f"/campaigns/{campaign_id}/exports/{export_id}"

    @staticmethod
    def campaign_postprocessing_run(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/postprocessing/run"

    @staticmethod
    def campaign_share_run(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/share/run"

    @staticmethod
    def campaign_postprocessing_source(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/postprocessing/source"

    @staticmethod
    def campaign_describe(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/describe"

    @staticmethod
    def campaign_query(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/query"

    @staticmethod
    def campaign_query_csv(campaign_id: str) -> str:
        # The uncapped, streamed twin of ``campaign_query``. A GET (not the POST the JSON
        # query uses) so the whole thing is one URL a browser or curl can follow.
        return f"/campaigns/{campaign_id}/query.csv"

    @staticmethod
    def campaign_query_arrow(campaign_id: str) -> str:
        # The typed twin of ``campaign_query_csv``: an Arrow IPC stream, so a LIST column
        # arrives as a list. A POST, so the caller's own tables travel with the query.
        return f"/campaigns/{campaign_id}/query.arrow"

    @staticmethod
    def campaign_plots(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/plots"

    @staticmethod
    def campaign_panels(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/panels"

    @staticmethod
    def campaign_contribution(campaign_id: str) -> str:
        # The configuration is a query argument, like a job name: a route per config would
        # make the config name part of the path grammar.
        return f"/campaigns/{campaign_id}/contribution"

    @staticmethod
    def campaign_track_deviation(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/track_deviation"

    @staticmethod
    def campaign_panels_source(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/panels/source"

    @staticmethod
    def campaign_visualizations(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/visualizations"

    @staticmethod
    def campaign_notebook(campaign_id: str) -> str:
        return f"/campaigns/{campaign_id}/notebook"


class RobovastInterface(ABC):
    """The full RoboVAST operation surface.

    Implemented by the server core and by the client transports; both satisfy
    the identical contract so callers are transport-agnostic.
    """

    #: Which side is answering: ``"cluster"`` for the service itself,
    #: ``"http"`` for the transport that only forwards to one. Named in every
    #: :class:`UnsupportedOperation` an implementation raises, so a refusal says *which* side
    #: declined rather than "this service". Empty only on the interface itself.
    IMPLEMENTATION: str = ""

    # -- version / health ---------------------------------------------------

    @abstractmethod
    def version(self) -> VersionInfo:
        """Report the implementation's RoboVAST + API version (handshake)."""

    @abstractmethod
    def resource_usage(self) -> ResourceUsage:
        """Report the execution backend's CPU/memory capacity + current usage."""

    @abstractmethod
    def service_cache(self) -> ServiceCache:
        """What the service's rebuildable caches hold, and what a clear would keep."""

    @abstractmethod
    def clear_service_cache(self) -> ServiceCache:
        """Remove every cache entry nothing may still be using; report what was freed.

        Only copies of durable data are touched, so nothing is lost but the time to rebuild
        it. Kept, and named in ``kept``: a running campaign's files, an entry an operation has
        pinned, and one read recently enough that its reader may still hold the path.
        """

    # -- rolling this service onto newer bytes ------------------------------

    @abstractmethod
    def upgrade_info(self) -> UpgradeInfo:
        """Can this deployment roll itself, and is there anything newer to roll onto?

        Read-only, and safe to call on any deployment: a deployment that cannot roll itself says
        so in ``unsupported_reason`` rather than raising, because "there is no button here"
        is an answer a caller renders, not a failure it reports.
        """

    @abstractmethod
    def upgrade_service(self, force: bool = False) -> ActionResult:
        """Roll this service onto the newest image at its resolved tag.

        Returns once the roll has been *asked for* -- **not** once the new pod is serving.
        The Deployment's strategy is ``Recreate``: the pod answering this call stops before
        its replacement starts, so the API is away for a few seconds; a caller learns the
        handover happened by watching ``upgrade_info().running_digest`` change, never from
        this return value.

        Refuses while a live campaign could not be picked up again by the replacement,
        because the controller driving it runs in the pod being replaced. ``force`` overrides that refusal and nothing else -- in
        particular it does not make an unsupported deployment supported, nor roll a deployment
        pinned to a fixed version, which ``upgrade_info`` reports as unsupported.
        """

    # -- workspaces (editable project inputs) -------------------------------

    @abstractmethod
    def create_workspace(self, request: CreateWorkspaceRequest) -> WorkspaceInfo:
        """Create a workspace to author a project in.

        Empty, or seeded from one of two sources. ``from_campaign`` takes that campaign's
        frozen ``_config/``, reconstructed rather than copied (the scenario is placed where
        the ``.vast`` declares it); ``from_share`` takes a workspace archive off the share,
        which the service fetches with its own credentials. Both set is a ``ValueError``.

        Refuses, leaving no workspace behind, when the source cannot produce a project: a
        campaign snapshot that would not run the same configuration, an archive that is not
        a workspace archive, or one whose members do not sit under a single directory.
        """

    @abstractmethod
    def list_workspaces(self) -> ListWorkspacesResponse:
        """List workspaces, newest first."""

    @abstractmethod
    def get_workspace(self, workspace_id: str) -> WorkspaceInfo:
        """Return one workspace."""

    @abstractmethod
    def delete_workspace(self, workspace_id: str) -> ActionResult:
        """Delete a workspace and its inputs.

        Campaigns are self-contained, so this never affects existing results.
        """

    # -- files (one address space) ------------------------------------------
    # Every file operation takes an *address* — ``/results/<campaign_id>/<path>`` or
    # ``/sources/<workspace_id>/<path>`` — which is also the URL that serves it. The
    # namespace carries the permission: only ``/sources`` is writable, and the write
    # operations below refuse ``/results`` rather than each caller remembering to.
    # See :mod:`robovast.client.file_address`.

    @abstractmethod
    def list_files(self, address: str, recursive: bool = False, detail: bool = False,
                   offset: int = 0, limit: int = 100) -> FileListing:
        """List one directory of the address space.

        **Non-recursive by default**: a campaign holds one directory per configuration
        and one per run, so a recursive listing of its root is thousands of entries a
        caller did not ask for. ``total`` reports what was there before ``offset`` /
        ``limit``, so a truncated page still says how much it left out.

        Raises ``ValueError`` on a malformed address (→ 400) and ``KeyError`` when the
        campaign/workspace or the directory does not exist (→ 404).
        """

    @abstractmethod
    def read_file(self, address: str, lines: int = 200, offset: int = 0) -> FileText:
        """Read a page of a text file. Binary content is refused, never mangled.

        Line-based paging happens **server-side**, so a caller reading 100 lines of a
        log on the cluster transfers 100 lines, not the file.

        Raises :class:`BinaryFile` on a binary file and ``ValueError`` on a malformed
        address (both → 400), and ``KeyError`` when the file does not exist (→ 404).
        """

    @abstractmethod
    def read_file_bytes(self, address: str) -> bytes:
        """Return one file's raw bytes — the representation a browser or ``vast files
        get`` wants (e.g. a camera panel's recorded frame). Same errors as :meth:`read_file`,
        minus the binary refusal."""

    def local_file(self, address: str) -> Path:
        """A real filesystem path for *address*, so the HTTP layer can stream the file.

        Part of the **serving** contract rather than the client one: a response built from a
        path streams, and carries ``Range`` and conditional requests with it — which is what
        keeps a rosbag out of the service's memory and lets a browser seek a ``.webm``
        instead of downloading it before playing.

        Concrete-with-a-refusal rather than ``@abstractmethod`` because an implementation
        that only *calls* a service (:class:`HTTPTransport`) has no local file to offer and
        should not be forced to write a stub claiming otherwise. It says so here, as
        :class:`UnsupportedOperation` naming the implementation, instead of failing as a missing
        attribute in a route.

        Every implementation that is actually served from — ``ServiceBase`` and its
        subclasses — overrides this. Callers must therefore **not** probe for it with
        ``getattr``: such a check can only succeed, and the code that believed otherwise sent
        cluster campaigns down the local resolver for years.
        """
        raise UnsupportedOperation(
            "local_file", self.IMPLEMENTATION,
            hint=f"only a served transport has a file to stream, and {address!r} is not "
                 "one here")

    @abstractmethod
    def write_file(self, request: WriteFileRequest) -> FileMeta:
        """Write a ``.vast``/``.osc`` file inline (other types → :meth:`create_upload`).

        ``/sources`` only; a ``/results`` address raises ``ValueError``.
        """

    @abstractmethod
    def edit_file(self, request: EditFileRequest) -> FileMeta:
        """Replace a unique string in a ``.vast``/``.osc`` file (token-cheap fix loop)."""

    @abstractmethod
    def delete_file(self, address: str) -> ActionResult:
        """Delete a file. ``/sources`` only."""

    @abstractmethod
    def create_upload(self, request: CreateUploadRequest) -> UploadGrant:
        """Grant a one-time, TTL-scoped HTTP PUT for any file type.

        Takes a ``/sources`` address like every other file operation; the grant's
        ``url`` is a one-time capability, not an address.
        """

    # -- campaign lifecycle -------------------------------------------------

    @abstractmethod
    def create_campaign(self, request: CreateCampaignRequest) -> CampaignRef:
        """Validate the workspace's project and start a campaign; return its id.

        Returns immediately (fire-and-forget); poll :meth:`get_status`.
        """

    @abstractmethod
    def retrigger_campaign(self, campaign_id: str, force: bool = False) -> CampaignRef:
        """Launch a **new** campaign from what an existing one recorded; return its id.

        Reads the source campaign's frozen ``_config/`` and its ``_execution/`` records
        instead of a workspace — campaigns are workspace-independent, and the workspace a
        campaign came from may be gone or may have moved on, while its ``_config/`` is
        already the single source of truth for its configuration. The source is never
        written to; this produces a separate campaign with its own timestamped id, so it
        works whatever state the source ended in.

        Reproduces the configuration and **runs exactly the image digests the source's launch
        record holds** — every container, the sidecar and every auxiliary helper image — and
        resolves none of them again, whatever the image project, its tags or the composition
        cache say now. A source whose record lacks a digest for anything it runs is refused,
        naming each one, whatever ``force`` says: there is nothing to replay, and
        :meth:`materialize_retrigger_workspace` / ``create_workspace(from_campaign=...)``
        rebuild its project for a fresh launch instead. The recorded
        ``_execution/launch.yaml`` also replays the ``config_filter`` and requested ``runs``,
        so re-running a one-config pilot stays a one-config pilot.

        Everything downstream of the configuration is **re-expanded**: ``execution.generate``
        generators re-run (their cache is not archived), so a stochastic generator draws new
        samples. This is a re-run, not a replay of the same trials.

        **The pre-flight is the gate, and it is here.** :meth:`check_retrigger` runs
        service-side before anything is staged, and a blocking axis refuses the launch — so a
        campaign whose recorded image no host can drive is answered in the call that would
        have launched it, whichever client asked. ``force`` launches anyway, for an axis the
        caller has decided they understand; it is the only way past, and the refusal names
        every blocking axis with what to do about it.

        Returns immediately, exactly like :meth:`create_campaign`; poll :meth:`get_status`.
        """

    @abstractmethod
    def materialize_retrigger_workspace(self, campaign_id: str,
                                        workspace_name: str) -> WorkOrder:
        """Materialise *campaign_id* as a workspace with its config migrated as far as possible.

        For a config no ladder step can carry forward. Nothing is launched: the result is a
        workspace holding the campaign's project, the config upgraded to the point it stopped, and
        a marker at every decision left -- deliberately invalid until each is resolved, because a
        partly-migrated config that loaded would run a different experiment.

        A workspace rather than a bespoke editing mode, so the whole existing authoring toolchain
        (the web editor, read/write/edit_file, validate_project) applies unchanged.
        """

    @abstractmethod
    def check_retrigger(self, campaign_id: str) -> RetriggerReport:
        """Whether *campaign_id* can be re-run, and what is missing if not.

        Answers without staging anything, starting a container or spending compute. Reports
        every axis at once -- config version, host/container protocol, images, third-party
        plugins, asset providers -- because they fail independently.

        The same report :meth:`retrigger_campaign` refuses on, read without launching: this is
        how a client explains a refusal before or instead of provoking it, not how the refusal
        is decided.

        Computed service-side, like :meth:`validate_project`: a client-only install has no
        access to the service's results directory, so a client that tried to work this out for
        itself could not answer at all.
        """

    @abstractmethod
    def get_status(self, campaign_id: str) -> Status:
        """Return the campaign's live :class:`Status` (phase, progress, history)."""

    @abstractmethod
    def get_search_history(self, campaign_id: str) -> SearchHistory:
        """Return a search's per-batch objective trajectory.

        Deliberately its own call rather than a field on :meth:`get_status`: the status is
        polled by every campaign card at 1.5s, and a series that grows with the batch count
        does not belong on a payload whose cost is multiplied by campaigns on screen. This one
        is read only when something is actually displaying it.
        """

    @abstractmethod
    def get_campaign_logs(self, campaign_id: str, cursor: str = "", *,
                          phase: Optional[str] = None, min_level: Optional[str] = None,
                          grep: Optional[str] = None) -> CampaignLogChunk:
        """Return the campaign's infrastructure log rows after *cursor*, running or finished.

        Read from the phase files under the campaign's ``_execution/`` (one per phase, the
        archived runs of a repeatable phase under ``sections/``), which grow while the
        campaign runs. Resume with :attr:`CampaignLogChunk.cursor`; stop at
        :attr:`CampaignLogChunk.eof`.

        The filters are applied while reading and a read still advances the cursor over
        the rows they skipped: *phase* keeps one phase (its name, case-insensitively;
        ``"all"`` and ``None`` keep every phase), *min_level* keeps rows at least that
        severe (``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``, ``CRITICAL`` -- ``WARN``,
        ``warn`` and ``error`` are accepted spellings; a ``NOTE`` row ranks by the shared
        keyword classifier), *grep* keeps rows whose message or logger matches that
        case-insensitive regex. A filter value the service does not know raises
        ``ValueError``; so does a cursor it did not issue.
        """

    @abstractmethod
    def list_jobs(self, campaign_id: str) -> ListJobsResponse:
        """List the campaign's current-batch jobs (live) plus aggregate counts.

        A "job" is one execution unit (a Kubernetes Job on the cluster). Reports live
        status only; pair with :meth:`get_job_log` to read a
        running job's log.

        Jobs that are not the campaign's own runs are listed and marked with
        :attr:`JobSummary.kind`, but kept out of the counts -- see
        :attr:`JobCounts.calibration`.
        """

    @abstractmethod
    def get_job_log(self, campaign_id: str, job_name: str, cursor: str = "") -> JobLogChunk:
        """Return a job's log rows after *cursor*, running or finished.

        *job_name* is a job as :meth:`list_jobs` reports it, or the key ``<config>/<run>`` of
        one of the campaign's runs, which reads the log of the job that executes that run. The
        run key is resolved through the campaign's job-link manifest, so it also reads a run's log
        once its job is no longer listed; it is not a job's name.

        Read from the job's ``logs/system*.log`` files in the campaign directory, which grow
        while it runs. Resume with :attr:`JobLogChunk.cursor`; stop at
        :attr:`JobLogChunk.eof`. Raises ``KeyError`` for a job the campaign does not have.

        **Every** container the job runs, in one stream: a job is not one container (the
        ROS shape gives the simulator and the system under test their own), and their
        output only explains a failure when read together. Each row names its container.
        """

    def get_job_state(self, campaign_id: str, job_name: str) -> "JobState":
        """What a **running** job is doing right now, from the run's own tools.

        The sibling of :meth:`get_job_log`, and the first thing to reach for on a wedged
        campaign: the log says what is repeating, this says what the simulator is doing while
        it repeats.

        Read by running the simulator's own **fixed** health command inside the job (see
        :meth:`~robovast.common.simulators.SimulatorBackend.health_command`) and passing its
        JSON through. Two consequences worth stating, because they are what make this safe to
        offer at all:

        * **RoboVAST parses no simulator's file format.** The tool that owns the records is the
          only thing that reads them, so a simulator is free to reshape its own recording
          without breaking this.
        * **The command is the service's, never the caller's.** That is the line between this
          and ``exec_in_container``: a fixed read cannot be turned into arbitrary execution by
          choosing its arguments, so it needs no provenance record. A caller-supplied command
          in a live job would be a different thing and would have to be recorded as one.

        Not abstract: a transport that cannot do this inherits a refusal rather than being
        forced to implement one, which is the same courtesy :meth:`share` gets. The refusal
        is :class:`UnsupportedOperation`, so it names the implementation that declined.
        """
        del campaign_id, job_name
        raise UnsupportedOperation("get_job_state", self.IMPLEMENTATION)

    def exec_in_job(self, campaign_id: str, job_name: str, command: str,
                    container: str = "scenario", source: str = "api") -> "ExecResult":
        """Run *command* inside a **running** job. Recorded against the run.

        The escape hatch for what a copy cannot answer. ``exec_in_container`` stages the same
        configuration and is the right first move precisely because it perturbs nothing -- but a
        fault that only appears under contention, a particular random draw, or a long warm-up does
        not reproduce there, and its *failure* to reproduce is itself the finding that sends you
        here.

        **This is a probe and it is written down.** The run is no longer untouched, so
        :func:`~robovast.common.campaign_data.record_intervention` records it *before* the command
        runs -- the same ordering :meth:`stop_job` uses, and for the same reason: a crash in
        between must not leave perturbed data with no explanation. Every run the job covers is
        marked, which surfaces as ``runs.probed`` in the campaign's tables.

        That is the whole line between this and :meth:`get_job_state`: there the service chooses a
        fixed read, so nothing arbitrary can ride in and nothing needs recording. Here the *caller*
        chooses, which cannot be bounded -- so it is recorded instead of refused.

        Confirming a cause is the point; making a wedged run go green is not. The fix belongs in the
        ``.vast`` and the number belongs to a clean relaunch, with the probed run dropped.

        Args:
            container: A **role** (``scenario`` / ``simulation`` / ``sut``), not a container name
                -- the concrete name is the implementation's to choose. Spelled literally rather
                than imported from ``robovast.common.config``: this package deliberately does
                not depend on the core (see ``test_client_needs_no_core``).
            source: Which surface asked, for the ledger. Not an identity: who asked is
                the request's authenticated principal.

        Not abstract, for the reason :meth:`get_job_state` is not: a transport that cannot do this
        inherits a refusal rather than being made to write one.
        """
        del campaign_id, job_name, command, container, source
        raise UnsupportedOperation("exec_in_job", self.IMPLEMENTATION)

    def tap_job(self, campaign_id: str, job_name: str, selection: Optional[list] = None, *,
                max_seconds: int = TAP_MAX_S, source: str = "api"):
        """Follow what a **running** job's simulator is publishing *now*, for a bounded time.

        The stream form of :meth:`get_job_state`: that is a fixed read, this starts the
        backend's own following command in the job's simulation container
        (:meth:`~robovast.common.simulators.SimulatorBackend.tap_command`) and relays its
        stdout line by line. Yields :class:`TapRow` per line and one :class:`TapEnd` last.

        *selection* is what the backend's command takes -- topic names in the ROS shape,
        where an empty selection lists the topics once so a caller learns what to select.
        *max_seconds* is capped at :data:`TAP_MAX_S`; closing the iterator ends the tap.

        **A tap is a probe and is recorded** as one, before it starts, exactly as
        :meth:`exec_in_job` is: a process the service started is running in the simulator's
        container for as long as the tap lasts, and a run that carried one is marked
        ``probed``. Refused when the job is not running (``KeyError`` / ``RuntimeError``),
        when the backend has no tap (``ValueError`` naming it), and while another tap is open
        on the same job (``RuntimeError``, one relay per job at a time).

        Not abstract, for the reason :meth:`get_job_state` is not: a transport that cannot do
        this inherits a refusal rather than being made to write one.
        """
        del campaign_id, job_name, selection, max_seconds, source
        raise UnsupportedOperation("tap_job", self.IMPLEMENTATION)

    @abstractmethod
    def stop(self, campaign_id: str) -> ActionResult:
        """Request a cooperative stop of a running campaign."""

    def set_campaign_scheduling(self, campaign_id: str, priority: Optional[int] = None,
                                paused: Optional[bool] = None) -> ActionResult:
        """Set how the queue treats a campaign: its rank, whether it admits, or both.

        One operation rather than two verbs, because it sets one fact -- a campaign's standing
        with the queue -- and setting half of it must not disturb the other half. ``None``
        leaves that half alone, so holding a campaign keeps the rank it will resume at.

        **Ordering only.** Neither setting stops a run that has started: a campaign demoted or
        held keeps the jobs it is running and gives up only the slots they release. That is
        what makes it safe on a campaign whose results matter -- nothing is discarded, and no
        partial run is produced.

        Higher ranks are admitted first; ``0`` is what a campaign nobody asked about runs at,
        so a long campaign is moved out of the way with a negative value and a short one is
        let past with a positive one. Bounded by :data:`PRIORITY_LIMIT`.

        Takes effect on the next admission pass, and reaches the batches the campaign has not
        submitted yet as well as the jobs already queued.

        Raises ``ValueError`` when neither argument is given -- a call that asked for nothing
        is a caller's mistake, and answering it "done" would report a change that never
        happened. Raises :class:`UnsupportedOperation` on an implementation with no queue to
        order, and ``ValueError`` on a campaign that is already over.

        Not abstract, for the reason :meth:`exec_in_job` is not: a transport that cannot do
        this inherits a refusal rather than being made to write one.
        """
        del campaign_id, priority, paused
        raise UnsupportedOperation(
            "set_campaign_scheduling", self.IMPLEMENTATION,
            hint="this implementation does not queue campaigns against each other")

    @abstractmethod
    def stop_job(self, campaign_id: str, job_name: str,
                 reason: Optional[str] = None,
                 source: str = "api") -> ActionResult:
        """Kill **one** running job; the rest of the campaign keeps going.

        The narrow intervention for a job that is visibly wedged and will not exit on its
        own. It is not how a campaign is ended — that is :meth:`stop`, which requests the
        cooperative stop this deliberately does *not*.

        Only a job whose status is ``running`` may be stopped. Anything else raises
        ``RuntimeError`` naming the phase it is actually in: a ``pending`` or ``waiting``
        job has not started (there is nothing wedged to kill), and a ``blocked`` one has a
        problem — no quota, an unpullable image — that deleting it does not fix.

        The kill is recorded durably (:func:`~robovast.common.campaign_data.record_intervention`),
        so the runs it cut short report ``status == "killed"`` rather than being
        indistinguishable from runs whose results went missing on their own. That record
        is permanent and is *not* a trial failure: a killed run is excluded from a
        campaign's pass/fail counts as a distinct category.

        Args:
            campaign_id: The campaign the job belongs to.
            job_name: The job as :meth:`list_jobs` reports it — the Kubernetes Job name
                on the cluster.
            reason: The operator's optional explanation, stored with the record.
            source: Which surface asked — ``"webui"``, ``"mcp"``, ``"cli"``. Recorded for
                the audit trail; not a user identity, which is the request's
                authenticated principal.

        Raises:
            KeyError: No such campaign, or no such job in it.
            RuntimeError: The job is not running.
        """

    @abstractmethod
    def list_campaigns(
        self, request: Optional[ListCampaignsRequest] = None
    ) -> ListCampaignsResponse:
        """List campaigns known to this service (global, live first, then by ``sort``).

        Campaigns still being worked on lead under every ordering, and ``sort``/``order``
        order each group. A campaign runs for hours to days, so any other first key buries
        the one the caller is asking about under everything launched since. A campaign that
        becomes active again — a re-triggered postprocessing, an upload-to-share, an import
        — leads for as long as that lasts, without its ``started_at`` changing.

        ``sort="recent"`` (the default) orders a live campaign by its recorded start time
        and a finished one by when it ended, falling back to its start; ``order="desc"``
        (the default) puts the newest first. ``sort="size"`` orders by
        :attr:`CampaignSummary.results_bytes`, largest first under ``desc``; campaigns of
        equal size, and campaigns with no recorded size, keep the default recency order
        among themselves.

        Ordered *before* ``limit``/``offset`` are applied, so a page is the N most
        pertinent and never an arbitrary window; in particular a live campaign is on the
        first page however old it is. Callers render this order as given; a start time is
        never derived from the campaign id, whose ``<name>-`` prefix is user-supplied. A
        campaign with no value for the sort key — no recorded start time, no recorded size
        — comes last within its group in both directions: an unknown is not the smallest.
        """

    @abstractmethod
    def delete_campaign(self, campaign_id: str) -> ActionResult:
        """Permanently delete **one** campaign wholesale: its directory under the results
        root, a share copy an import staged and kept, plus any
        leftover Jobs and its token Secret.

        Refuses a campaign that is still running (raises so it surfaces as a 409);
        stop it first. A campaign that is already gone deletes idempotently. A path that
        could not be removed makes the result ``ok=False`` naming it; deleting again
        retries only what is left. The copy on an external share provider (if any) is
        never touched — it is a separate system.
        """

    @abstractmethod
    def delete_campaigns(self, request: DeleteCampaignsRequest) -> DeleteCampaignsResponse:
        """Delete several campaigns, each exactly as :meth:`delete_campaign` would.

        Not all-or-nothing: every id gets its own :class:`CampaignDeletion`, so one
        running campaign or mistyped id neither stops the rest nor hides what happened to
        them. What would make the single delete raise -- a running campaign, an id that is
        not a campaign id -- is that id's outcome here instead, and nothing of it is
        touched. Raises only for a request that names no campaign.
        """

    # -- the data plane: tar streams in and out of the campaign tree --
    #
    # These five move bytes and nothing else. They are served by the data app
    # (:mod:`robovast.service.data_app`), which reads the results tree directly rather
    # than through a transport, so a pod's upload never shares a process with the
    # control plane; the HTTP client reaches them under ``Routes.DATA``.

    @abstractmethod
    def campaign_tar_stream(self, campaign_id: str, raw: bool = False):
        """Yield the campaign as a ``tar.gz``, in chunks, for ``GET .../archive``.

        What comes out is the campaign as this service holds it: its records, what
        postprocessing derived from them, and its built tables (the ``.cache/`` catalog and
        its table files), so it opens in a notebook without building anything. *raw* is
        the records alone: no table cache and nothing postprocessing recorded producing, so
        an import postprocesses it afresh. Streamed, never buffered: the tree is tarred
        into the response as it is read.
        """

    @abstractmethod
    def workspace_tar_stream(self, workspace_id: str):
        """Yield the workspace as a ``tar.gz``, in chunks, for ``GET .../archive``.

        The project files under a single ``<workspace-id>/`` member, which is what makes
        the archive extractable on its own and what an import reads back. A pinned
        workspace is a live project tree, so what its *listing* hides -- hidden files,
        campaign outputs -- is not in the archive either: the two answers to "what is in
        this workspace" may not disagree.

        Streamed, never buffered, like the campaign archive: the same route shape, and a
        workspace that has grown a large input is not a reason to hold it in memory.
        """

    @abstractmethod
    def export_workspace(self, workspace_id: str) -> ShareWorkspaceArchive:
        """Upload the workspace's archive to the configured share; return what landed.

        The service transfers it with its own credentials, so a browser -- which has none
        -- can publish one, exactly as it can trigger a campaign's upload.

        Synchronous, unlike :meth:`run_share`: a campaign is gigabytes and its upload is
        tracked as a phase of the campaign, while a workspace is a source tree with no row
        to report progress on. What comes back is the object as named on the share, which
        is what an import asks for.

        Raises:
            RuntimeError: no share is configured on this service.
            KeyError: no such workspace.
        """

    def campaign_inputs_tar_stream(self, campaign_id: str, job_tags: "list[str]",
                                   config_files: "list[tuple[str, str]] | None" = None):
        """Yield the tar a job pod extracts into its ``/config``.

        The campaign's ``_config/`` and ``_transient/`` with those two segments stripped,
        so the members land where the containers expect them -- of the per-job documents in
        ``_transient/``, only those of *job_tags*, the jobs this pod runs; plus, for each
        ``(config_name, rel)`` in *config_files*, the cell's ``<config>/_config/<rel>``
        as ``<rel>`` -- what a configuration declared as its own input, staged under the
        campaign-wide name the containers read. Executable bits and symlinks are members
        of the tar, so nothing has to be restored on the other side.
        """

    @abstractmethod
    def ingest_campaign_outputs(self, campaign_id: str, stream) -> OutputsIngested:
        """Extract a tar *stream* of run outputs into the campaign's directory.

        The last writer wins, member by member: the containers of one pod share an
        output tree and each contributes its own files to it. Refused with a
        ``KeyError`` for a campaign that is not here; one that has ended still takes it, since
        a stop tears pods down while they flush. What a pod never writes -- the campaign's
        own store, its ``_config/``, ``_transient/`` and ``_execution/`` -- is refused per
        member and reported, never written.
        """

    @abstractmethod
    def campaign_outputs_held(self, campaign_id: str, query: HeldQuery) -> Held:
        """What the campaign already holds of the files a pod is about to deliver.

        For each file of *query* whose copy is a regular file no longer than the sender's,
        the copy's size and the SHA-256 of its bytes, read from the copy now; the sender
        sends nothing of a file it holds whole and only the rest of one it holds a prefix
        of. A file it may not write, and one whose copy could not be read, is left out, so
        it is sent whole. ``KeyError`` for a campaign that is not here.
        """

    @abstractmethod
    def staged_tar_stream(self, slot: str, path: str = ""):
        """Yield a staged slot -- or *path* within it -- as a ``tar.gz``.

        A slot is a scratch tree the control plane puts down for one pod (a build
        context, an exec pod's workspace); it is named by the caller and read once.
        """

    @abstractmethod
    def ingest_staged(self, slot: str, stream) -> OutputsIngested:
        """Extract a tar *stream* into the staged slot *slot*, creating it."""

    @abstractmethod
    def staged_held(self, slot: str, query: HeldQuery) -> Held:
        """:meth:`campaign_outputs_held` for the staged slot *slot*."""

    @abstractmethod
    def export_tar_stream(self, campaign_id: str, export_id: str):
        """Yield a finished export's ``tar.gz`` in chunks, for ``GET .../exports/{id}``.

        Read from the file the export wrote, so the data plane answers it from the tree
        alone. ``KeyError`` for an export that is not here or not finished yet, and
        ``RuntimeError`` naming the reason for one that failed.
        """

    def campaign_archive_name(self, campaign_id: str, raw: bool = False) -> str:
        """The file name :meth:`campaign_tar_stream`'s bytes should be offered under.

        ``<campaign-id>.tar.gz`` for a campaign that is over (``<campaign-id>.raw.tar.gz``
        for its *raw* records), and that is what this default answers. An implementation
        that can tell a **running** campaign apart overrides it to say so in the name
        (``<campaign-id>.incomplete.tar.gz``): a mid-run snapshot has the shape of a
        finished campaign, so once the file is sitting in a downloads directory its name is
        the only thing that still distinguishes it.

        Concrete rather than abstract because an implementation with no notion of liveness
        -- a client transport, a fake -- has a correct answer available, and forcing it to
        write one out would be inviting a wrong one.
        """
        return f"{campaign_id}.raw.tar.gz" if raw else f"{campaign_id}.tar.gz"

    @abstractmethod
    def list_share_archives(self) -> ShareListing:
        """What the configured share holds, read with **this service's** credentials.

        For the callers that cannot hold share credentials of their own: a browser has
        none at all, which is why the web UI's campaign rows and its Share view both come
        from here. The ``vast share`` verbs you perform yourself use *your* credentials
        instead, which is what lets a read-only one work — the provider layer underneath is
        the same one implementation either way.

        Nothing caches this. A "does this campaign have a share copy" field on a campaign
        was tried and is deliberately absent: it would be a second copy of another system's
        state, and the first out-of-band delete makes it a lie.

        Reports ``configured=False`` rather than an empty list when there is no share, since
        "nothing there" and "nowhere to look" are different answers.

        Ordered **newest campaign first**; see :class:`ShareListing`.
        """

    # -- taking a campaign in (the opposite direction to the archive download) --

    @abstractmethod
    def create_archive_upload(self) -> UploadGrant:
        """Grant a one-time, TTL-scoped PUT for a campaign archive.

        The campaign-archive counterpart of :meth:`create_upload`, and separate from it
        because that one addresses ``/sources`` — it needs workspaces configured, and an
        archive is not project input. The PUT stores the bytes and answers where they
        landed; :meth:`import_campaign` is what then imports them.
        """

    @abstractmethod
    def import_campaign(self, request: ImportCampaignRequest) -> CampaignRef:
        """Take a campaign in, as a tracked background operation.

        The one import op, whatever the source: an upload redeemed through
        :meth:`create_archive_upload`, a file already on the service host, or an archive on
        the configured share, which the *service* fetches so a campaign never has to travel
        through somebody's laptop to get between two servers. After it the campaign is
        indistinguishable from one that ran here — which takes registration, not just
        extraction, since listings and the web UI answer from ``campaign.db`` rather than
        from the results tree. When what arrived was **raw** -- no postprocessing provenance
        record, which is what the share holds -- postprocessing is chained, because a campaign without its
        metric tables is not one anybody can ask anything.

        Returns a :class:`CampaignRef`, not a report: the work is a download, a
        multi-gigabyte extraction and then postprocessing, and an inline wait would turn a
        succeeding import into a client timeout. A ref for the same reason
        :meth:`create_campaign` and :meth:`retrigger_campaign` return one — all three mean
        "a campaign now exists, here is its id, go watch it", and an id a caller has to read
        out of a prose message is an id that breaks the first time the message is reworded.
        Per-stage detail lands in the campaign's ``_execution/import.json`` and its
        narrative in ``_execution/import.log``.

        The campaign is registered at phase ``importing`` before any bytes move — its id is
        read from the archive's member list, or from the share object's name — so it appears
        in the campaign view while it is still arriving, and ``vast campaign wait`` follows it like
        any other work.

        A failed import is **kept**, as a failed campaign: registering it is what makes it
        visible while it is arriving, so deleting the tree afterwards would leave it listed
        with nothing behind it to explain why. Its ``import.log`` and ``import.json`` stay
        where they are, and it is removed like any other campaign. The archive is untouched,
        so a retry with ``force`` costs only the transfer.

        Reads an arbitrary path on the service host by design: that is what lets a caller
        import a dataset it put there by other means, and it is the same privilege
        ``get_service_info``'s roots and :meth:`exec_in_container` already assume of an
        authenticated caller. An archive the *service* staged is deleted once imported; a
        path the caller named is left alone.

        Raises ``ValueError`` for an archive that is not one campaign or a request that does
        not name exactly one source, ``KeyError`` when the named archive is not there, and
        ``RuntimeError`` when a campaign of the same id is already here and ``force`` was not
        set, or when that campaign is busy with another operation.
        """

    # -- image builds (experiment image, from the project's build: section) --

    @abstractmethod
    def build_image(self, request: BuildImageRequest) -> ImageBuildRef:
        """Build the derived images the project's containers declare.

        A container is built when it adds ``system_packages``, ``python_packages`` or
        ``ros_packages``, whatever its role; one that adds nothing is pulled as-is.

        Idempotent/content-addressed: returns immediately with ``cached=True`` when
        an image for the same inputs already exists; otherwise starts a build and
        returns its id (poll :meth:`get_image_build_status`). The image is referenced
        from ``execution.image`` as ``build:<tag>``; the concrete registry-qualified
        ref is resolved server-side and never crosses this interface. Raises
        ``ValueError`` if the project declares no derived image or it fails
        validation (fail-fast at submit).
        """

    @abstractmethod
    def get_image_build_status(self, build_id: str) -> ImageBuildStatus:
        """Return an image build's live status (phase, done, structured error)."""

    @abstractmethod
    def get_image_build_log(self, build_id: str, offset: int = 0) -> LogChunk:
        """Return the builder's raw log from byte *offset* onward.

        Same streaming protocol as :meth:`get_campaign_logs` (poll, append
        :attr:`LogChunk.text`, resume from :attr:`LogChunk.next_offset`). The raw
        builder output for deep dives when :class:`ImageBuildError` is not enough.
        """

    # -- container exec (diagnostic; produces no campaign) ------------------

    @abstractmethod
    def exec_in_container(self, request: ExecRequest) -> ExecResult:
        """Run one command in the experiment image and return what it produced.

        This is for **testing a container and its setup**, not for running experiments:
        nothing it does is durable — no campaign directory, no ``/out`` mount, no
        provenance, no repetitions — so its output cannot be compared with a campaign's.
        Use :meth:`create_campaign` to run the experiment.

        Two shapes, distinguished by ``config_name``: omitted, the bare image (imports,
        ``ros2 pkg list``, file checks); named, that config staged as a campaign would
        stage it, where an empty ``command`` starts its scenario.

        **A running campaign is never a target *of this call*.** There is no path from here to
        a job's container or pod, and the reason has not changed: a campaign in flight is
        provenance-recorded, reproducible compute, and attaching to it perturbs the thing it
        exists to produce. What changed is that the perturbation can now be *recorded* instead
        of forbidden -- :meth:`exec_in_job` enters the live job and marks every run it covers as
        probed, and :meth:`get_job_state` reads one without perturbing it at all.

        So this stays the right first move rather than the only one: it answers the same
        question against a copy, at no cost to the campaign. Reach for the live job when a fault
        does not reproduce here, which is itself the finding.

        ``keep_alive`` holds one container per source -- the workspace, campaign or image
        family the request names -- and only a call naming that source reaches it;
        ``keep_alive=False`` runs in a container of its own and leaves the held one alone.
        Raises ``ValueError`` when the request names no source, names more than one, names
        an unknown ``config_name``, or asks for an empty command with no config staged, and
        :class:`~robovast.common.errors.ExecContainersFull` when callers already have as
        many exec containers as the service allows.
        """

    @abstractmethod
    def stop_exec_container(self, workspace_id: str = "", campaign_id: str = "",
                            image_family: str = "") -> ExecStopResult:
        """Stop the exec container held for one source, if there is one.

        Exactly one of *workspace_id*, *campaign_id* or *image_family* names it, as the
        :class:`ExecRequest` that held it did; ``ValueError`` otherwise. Containers held for
        other sources are not touched. Idempotent: with nothing held this reports
        ``stopped=False`` rather than failing. Never touches a campaign's container.
        """

    @abstractmethod
    def resolve_image(self, request: ExecRequest) -> ImageResolution:
        """Resolve the image :meth:`exec_in_container` would use for *request*, without
        running anything. See :class:`ImageResolution`. ``request.command``/``keep_alive``
        are unused — only the addressing fields matter.
        """

    # -- postprocessing (editable, re-runnable) ------------------------------

    @abstractmethod
    def get_postprocessing(self, campaign_id: str) -> PostprocessingInfo:
        """Return the campaign's effective postprocessing entries + revisions."""

    @abstractmethod
    def update_postprocessing(
        self, request: UpdatePostprocessingRequest
    ) -> PostprocessingRevision:
        """Write a new versioned postprocessing override (validated)."""

    @abstractmethod
    def get_postprocessing_source(self, campaign_id: str) -> PostprocessingSource:
        """Return the effective ``results_processing.postprocessing`` block as
        editable YAML text (drives the campaigns-view rerun dialog)."""

    @abstractmethod
    def update_postprocessing_source(
        self, request: UpdatePostprocessingSourceRequest
    ) -> PostprocessingSource:
        """Validate an edited postprocessing block and write it into the campaign's
        ``_config/<name>.vast`` in place, replacing only that block."""

    @abstractmethod
    def run_postprocessing(self, request: RunPostprocessingRequest) -> ActionResult:
        """(Re)run analysis postprocessing for one campaign with the effective config."""

    @abstractmethod
    def build_campaign_tables(self, request: BuildCampaignTablesRequest) -> ActionResult:
        """Build a finished campaign's tables now, in the background; returns at once.

        Progress goes to the campaign log's TABLES section, and ``describe_campaign_data``
        reports each table as built for M of M runs when it is done. Never needed for an
        answer: every table is built the first time something names it.
        """

    @abstractmethod
    def clear_campaign_tables(self, campaign_id: str) -> CampaignTablesCleared:
        """Remove one campaign's built tables to free storage; each is built again on use.

        Refused while the campaign runs or its tables are being built."""

    @abstractmethod
    def create_export(self, campaign_id: str, request: ExportRequest) -> ExportRef:
        """Start building an export of *campaign_id* as *request* describes; returns at once.

        The export is a ``tar.gz`` built on the service under the campaign's ``.cache/``,
        from its records and its tables -- built first for every run, for the tables the
        request names -- and fetched from the data plane once :meth:`get_export_status`
        says it is done. Several exports of one campaign may build at once; while one does,
        the campaign's tables are in use and a clear keeps them.

        Raises ``KeyError`` for a campaign that is not here, ``ValueError`` for a table the
        campaign's catalog does not have -- checked before anything is built -- and
        ``RuntimeError`` while the campaign still runs.
        """

    @abstractmethod
    def get_export_status(self, campaign_id: str, export_id: str) -> ExportStatus:
        """Where an export has got to. ``KeyError`` for an id this campaign never had.

        Answered from the export's own record on disk once it is finished, so a status read
        after a service restart still answers; one that was building when the service
        stopped reads as failed.
        """

    @abstractmethod
    def run_share(self, request: RunShareRequest) -> ActionResult:
        """(Re)trigger the upload-to-share of one finished campaign's raw archive.

        Works from disk with no live in-memory entry (usable after a service restart);
        the target provider comes from the current environment (``ROBOVAST_SHARE_TYPE``
        + credentials), so adjusting it and re-triggering re-uploads to a new provider.
        """

    # -- validation / preview / authoring help (config editor) --------------

    @abstractmethod
    def validate_project(self, workspace_id: str, path: str = "",
                         check_world: bool = True,
                         check_scenario: bool = True) -> ValidationReport:
        """Collect-all validation of a workspace ``.vast`` project.

        Wraps ``config_validation.validate_project_file``. ``path`` selects which
        ``.vast`` (workspace-relative); empty picks the sole ``.vast`` (error if
        there are several — pass ``path``). An empty ``workspace_id`` raises ``ValueError``.
        Returns every problem at once (schema, scenario file, plugin refs) + counts.

        Two checks run a container, and each catches a failure that is otherwise
        per-trial — discovered after the pull and the schedule, once per run.

        ``check_world`` asks the simulator whether the world(s) this campaign would load
        actually load and compile. It runs only once the cheap checks pass.

        ``check_scenario`` asks the scenario image to parse the scenario, imports and all.
        That question has no answer off the image: ``import osc.<library>`` resolves
        against what is installed there, so a scenario that parses on the service's host
        can die at its first line in every trial while the campaign still reports finished.

        Both containers are held, so a repeat validation of the same project pays an exec
        rather than a container start. Pass ``False`` while iterating on YAML to keep the
        call sub-second.

        A simulator whose container adds packages runs in the image the campaign builds, and
        is asked there. An image not built yet is started building, as :meth:`start_campaign`
        builds it, or its running build joined, once the checks that need no image pass --
        whatever ``check_world`` says, since composing the file asks the simulator too -- and
        the call does not wait for it: the simulator's checks are ``unchecked`` problems naming
        the build and how to follow its log, and a validation once it is built answers them.
        A build that cannot start (no registry, the storage reserve) is the reason they name,
        beside every other check's problems.
        """

    @abstractmethod
    def preview_configurations(
        self, workspace_id: str, max_configs: int = 0, path: str = "", wait: bool = True
    ) -> PreviewResponse:
        """Expand a workspace ``.vast`` into resolved configurations (no run).

        Wraps ``config_generation.generate_scenario_variations(output_dir=None)``;
        nothing is executed or written. ``path`` selects which ``.vast`` (empty =
        the sole one); ``max_configs`` caps the returned list.

        A simulator whose container adds packages runs in the image the campaign builds, and
        is asked there: an image not built yet is built first, the same content-addressed
        build :meth:`start_campaign` runs and then reuses, and a failed build fails the
        preview with the build's id. First come the checks :meth:`validate_project` runs before
        it composes, which need no container: a file with a problem of its own fails the
        preview at once with those problems, one line each as validation words them, and
        starts no build.

        With ``wait=False`` the call never waits on the expansion: the first call starts
        it in the background and answers at once in state ``composing``, with ``stage``
        saying so while it builds; the caller polls the same call until it is ``ready`` or
        ``failed``. A landed answer is given once, and the call after it composes again,
        through the composition cache; one of a ``.vast`` edited since is not given. That is
        how the launcher learns the names its filter selects from without blocking on a
        helper container, and how the CLI and the MCP tool wait while saying what they wait
        on. A search ``.vast`` previews a sample of what it draws, marked ``search``, in
        either mode.
        """

    @abstractmethod
    def describe_world(self, workspace_id: str, path: str = "", targets: str = "",
                       entities: bool = False) -> WorldDescription:
        """Describe the world this campaign's simulator will load.

        The other half of authoring the ``sim`` channel. ``preview_configurations`` says what
        the campaign expands to; this says what the *world* offers it — which components an
        override can address, and with *targets* which model values a run may change at all,
        with the objects that can be named and their current values. Written against a guess,
        both are refused inside the container after an image pull; the whole point of asking
        here is that it costs one container run and no compute.

        Only the simulator can answer: resolving a world's ``extends`` chain, and which world a
        ref even names, needs the simulator installed. So the answer comes from **the image the
        campaign runs**, and carries which image that was.

        *targets* is a glob over object names and *entities* asks for the compiled entity list;
        both cost a model build, which is why neither is implied.
        Raises ``ValueError`` when no answer is possible — no backend, an image that must be
        built first, no container runner here — because "unverifiable" is not an empty result.
        """

    @abstractmethod
    def get_config_schema(self) -> dict:
        """Return the ``.vast`` JSON Schema (``ConfigV1.model_json_schema()``).

        Static — feeds the web editor's schema-driven completion/validation.
        """

    @abstractmethod
    def list_variation_types(self) -> VariationTypesResponse:
        """List the registered ``robovast.variation_types`` + their parameters."""

    # -- results data query (eval viewer) -----------------------------------

    @abstractmethod
    def describe_campaign_data(self, campaign_id: str) -> DataDescribe:
        """Describe a campaign's tables, views and ``campaign`` record.

        The dir is resolved per transport (local disk / object-store fetch); the
        query logic is shared with the MCP ``run_data`` plugin
        (:mod:`robovast.results_processing.data_query`).
        """

    @abstractmethod
    def query_campaign_data_sql(
        self, campaign_id: str, sql: str, max_rows: int = 500,
        max_bytes: Optional[int] = None, campaigns: Optional[list] = None,
    ) -> DataQueryResult:
        """Run a read-only ``SELECT`` over a campaign's data.

        The campaign record is reachable in the same query as schema ``campaign``, and a
        search's trace -- what each batch's steps handed over and its extractor scored -- as
        schema ``search``. The query sees **only** *campaign_id*'s files, so ``WHERE campaign_id = ...`` is never
        needed to keep another campaign's rows out.

        A query may span campaigns by naming them in *campaigns*. Deliberate rather than
        default, because spanning them by accident and on purpose look identical in the
        reply.

        The reply is bounded on two axes: ``max_rows`` (clamped at 5000) and its serialized
        size. The size ceiling defaults to a *context* budget, because the caller that
        cannot afford a large reply is the one reading it into a context window; a caller
        that renders the rows passes ``max_bytes`` to lift it.
        """

    @abstractmethod
    def stream_campaign_query_csv(self, campaign_id: str, sql: str):
        """The same ``SELECT``, yielded as CSV text with **no row cap**.

        :meth:`query_campaign_data_sql` clamps at 5000 rows and reports ``truncated``,
        which left a caller who wanted the whole result with nowhere to go. This is that
        somewhere: streamed, so neither end holds it, and cheap enough for an MCP tool to
        hand over the URL rather than spend context on rows.
        """

    @abstractmethod
    def campaign_frame(self, campaign_id: str, run: str, topic: str,
                       t: "float | None" = None) -> "tuple[float, bytes]":
        """``(stamp, JPEG)`` of the camera frame of *topic* of *run* (``<config>/<run_id>``)
        at or before *t* seconds, the newest without *t*: what ``GET /data/…/frame`` serves.

        ``KeyError`` for a run without the topic or with no frame of it yet.
        """

    @abstractmethod
    def campaign_scene_status(
        self, campaign_id: str, config_name: str, run_id: str
    ) -> SceneStatus:
        """Is this run's 3D geometry ready, and if not, what is happening about it.

        **Pure**: it reads the run's ``sim_recording`` row and the campaign's image identity, and
        never starts a build. That is :meth:`run_campaign_scene`, because a ``GET`` that launches a 2 GB
        image pull would fire on a browser prefetch.
        """

    @abstractmethod
    def run_campaign_scene(
        self, campaign_id: str, config_name: str, run_id: str
    ) -> ActionResult:
        """Build this run's geometry if it is not cached, and return immediately.

        Joins an in-flight build of the same world rather than starting a second one; a build serves
        every campaign that used that world, so the work is shared even across campaigns. Poll
        :meth:`campaign_scene_status` for progress.
        """

    @abstractmethod
    def workspace_scene_status(self, workspace_id: str, path: str = "") -> SceneStatus:
        """Is this project's world compiled, and if not, what is happening about it.

        The config view's counterpart of :meth:`campaign_scene_status`, and pure for the same
        reason. The world comes from the ``.vast`` rather than from a run's recording, so this
        answers before the project has ever been run.
        """

    @abstractmethod
    def run_workspace_scene(self, workspace_id: str, path: str = "") -> ActionResult:
        """Compile this project's world if it is not cached, and return immediately.

        Shares the cache with :meth:`run_campaign_scene`: a campaign launched from this project
        finds the geometry already built, and the reverse.
        """

    @abstractmethod
    def resolve_workspace_scene_asset(self, workspace_id: str, path: str) -> str:
        """Filesystem path of one file of a cached scene, for the workspace route."""

    @abstractmethod
    def campaign_screenshot(self, campaign_id: str, config_name: str, run_id: str, *,
                            at: Optional[float] = None, view: Optional[dict] = None,
                            focus: Optional[list] = None, camera: Optional[str] = None,
                            size: str = "960x720") -> ScreenshotFrame:
        """Re-render one moment of a run from a chosen viewpoint; return the image.

        The counterpart of :meth:`campaign_scene_status` for *pixels* rather than geometry, and
        unlike it this one **does** work: it runs the simulator in the campaign's own pinned
        image. Synchronous, because the result is the point and nothing about it is cacheable —
        the key would be a camera pose and a moment.

        Needs a simulator that can re-render (``SimulatorBackend.simulation_screenshot``) and a
        run that recorded its state. Raises with the reason when either is missing.

        The service keeps each render for a while and serves it at
        :meth:`Routes.campaign_screenshot_frame` under the returned ``name``, so it can be
        fetched again without rendering it again. The caller removes the returned ``path``
        with ``robovast.service.screenshot.discard``, which leaves the kept copy alone.
        """

    @abstractmethod
    def resolve_campaign_screenshot(self, campaign_id: str, name: str) -> str:
        """Absolute path of a render :meth:`campaign_screenshot` kept under *name*.

        Raises ``KeyError`` when it is not, or no longer, kept -- the contract
        :meth:`resolve_campaign_scene_asset` has, so the route serves both the same way.
        """

    @abstractmethod
    def resolve_campaign_scene_asset(self, campaign_id: str, path: str) -> str:
        """Absolute path of one file of this campaign's cached scene.

        Raises ``KeyError`` when it is not cached or the path escapes the entry -- the same contract
        :meth:`resolve_campaign_panel_asset` has, so the route serves both the same way.
        """

    @abstractmethod
    def list_campaign_plots(self, campaign_id: str) -> CampaignPlotsResponse:
        """Return the campaign's user-declared plots (``evaluation.plots`` in its
        snapshot ``.vast``): ``{title, query, vega_lite}`` each, rendered by the
        eval viewer against :meth:`query_campaign_data_sql`."""

    @abstractmethod
    def get_config_contribution(self, campaign_id: str,
                                config_name: str) -> "ServedContribution":
        """What one configuration of a campaign contributes to its view: the markers its
        variations place (a planned path, goals, obstacles) and the files its panels read
        (``files``, campaign-relative, e.g. the occupancy map under ``_config/``).

        The same answer the workspace preview gives for the configuration it composed,
        derived from what the campaign froze -- its ``configurations.yaml`` and its ``.vast``
        -- rather than stored, so it cannot disagree with them. A variation whose hook
        raises, or whose type cannot be resolved, is reported in ``errors``.
        """

    @abstractmethod
    def get_track_deviation(self, campaign_id: str, config_name: str, run_id: int,
                            source: str = "poses", frame: str = "base_link",
                            marker_label: Optional[str] = None) -> "TrackDeviation":
        """How far one recorded track (*frame* of run *run_id*, from pose table *source*)
        stayed from a ``path`` marker of its configuration, over every pose.

        *marker_label* names the path when the configuration contributes several; with one
        it may be omitted, and with several and no label the call is refused with their
        labels rather than guessing.
        """

    @abstractmethod
    def list_campaign_panels(self, campaign_id: str) -> CampaignPanelsResponse:
        """Return the campaign's run-view panels (top-level ``visualization.panels``
        in its snapshot ``.vast``): the raw panel dicts, rendered by the web run-view
        against the campaign's results tables."""

    @abstractmethod
    def get_panels_source(self, campaign_id: str) -> PanelsSource:
        """Return the effective ``visualization:`` block as editable YAML text
        (drives the run-view 'edit visualization' dropdown)."""

    @abstractmethod
    def update_panels_source(
        self, request: UpdatePanelsSourceRequest
    ) -> PanelsSource:
        """Write an edited ``visualization:`` block into the campaign's
        ``_config/<name>.vast`` in place. The run view reloads its panels from it
        afterwards."""


    @abstractmethod
    def list_campaign_visualizations(
        self, campaign_id: str
    ) -> CampaignVisualizationsResponse:
        """Return the campaign's ``evaluation.visualization`` notebook workloads
        (from its snapshot ``.vast``) + the node levels each defines a notebook for.
        Drives the Explorer's visualization tabs."""

    @abstractmethod
    def render_campaign_notebook(
        self, campaign_id: str, workload: str, level: str,
        config_name: str = "", run_id: Optional[int] = None, theme: str = "light",
        batch: Optional[int] = None,
    ) -> str:
        """Execute *workload*'s ``level`` notebook for the selected node and return the
        exported HTML. ``DATA_DIR`` is the node's directory: the campaign root
        (``campaign``), ``<root>/<config_name>`` (``config``), or
        ``<root>/<config_name>/<run_id>`` (``run``). The dir is resolved per transport
        (local disk / object-store fetch), so the same code serves both backends.
        ``theme`` (``'light'``/``'dark'``) drives the exported HTML's nbconvert theme so
        the render can match the web UI's colour scheme.

        A ``batch`` node is the exception: it has no directory of its own (a search
        campaign's configs are flat under the campaign root), so it gets the campaign root
        as ``DATA_DIR`` and *batch* is injected into the notebook as ``BATCH``. Passing
        *batch* for any other level is harmless but pointless."""

    # -- lifecycle ----------------------------------------------------------

    def shutdown(self) -> None:
        """Release resources when the service is stopping (Ctrl+C on ``vast serve``).

        Called once from the app's lifespan teardown. The default is a no-op;
        implementations that drive campaigns in-process (the local transport)
        override it to stop still-running campaigns so their containers don't
        outlive the process. Must not raise.
        """
