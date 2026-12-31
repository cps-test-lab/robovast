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

"""Persistent sqlite store for campaigns (search and batch).

A single writer records the campaign, so its scientific data is live-queryable
while it runs and the schema is the seam the service and web UI read it
through. This store is the source of truth for the campaign's **results data**
(the params/objectives/measures/results the GUI reads), *not* for its live
execution status: the run's phase/error/progress live in the controller's
:class:`~robovast.execution.control_server.Status` while a process drives it, and
its durable terminal record is ``_execution/outcome.json`` (which survives even a
crash that never creates this database). The one way to recover a Status when no
process is driving a campaign is
:func:`robovast.execution.status_recovery.reconstruct_status_from_disk`. The
schema is intentionally simple:

    campaign (1) --< batch (1) --< unit (one per param set / config)

A campaign runs one or more *batches*. ``campaign.mode`` is ``'search'`` or
``'batch'``; ``campaign.config_dir`` is the base directory against which
``evaluation.visualization`` notebooks (carried in ``config_json``) resolve.
Batch-mode campaigns have a single batch (``idx=0``) with one unit per
configuration; search campaigns have one batch per ask/tell round with one unit
per evaluated parameter set.

``unit`` holds the sampled params (JSON), the objective(s)/measures (JSON), a
status and the result path. ``campaign.strategy_state`` carries an opaque blob so
a strategy can persist enough to resume.

The canonical on-disk filename is :data:`STORE_FILENAME` (``campaign.db``),
written at each campaign's root directory.

The schema is versioned via sqlite's ``PRAGMA user_version`` (:data:`SCHEMA_VERSION`),
and defined in **two** places with distinct roles — both must be updated together:

* :data:`_SCHEMA` is the **full current layout**, applied to a *fresh* database in one
  step. It is what a reader consults to answer "what columns does ``run`` have?".
* :data:`_MIGRATIONS` upgrades an *existing* database whose ``user_version`` is lower.
  It is append-only: *add* an entry and bump :data:`SCHEMA_VERSION`, never edit one that
  has shipped, since some store on disk has already applied it.

Splitting them keeps ``_SCHEMA`` readable as the schema instead of a starting point that
must be mentally replayed through every migration. The two cannot drift silently:
``test_fresh_and_migrated_schemas_match`` builds a store both ways and compares the
resulting ``sqlite_master``.

Reads use ``SELECT *`` / explicit columns, so a store written by a *newer* robovast
(unknown extra columns/tables) is still read best-effort.
"""

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Sentinel for "caller gave no start time, stamp now" — distinct from an explicit
# ``None``, which records an unknown start time (see ``create_campaign``).
_STAMP_NOW = object()

# Canonical store filename, written at the root of every campaign directory
# (a batch ``campaign-<id>/`` or a ``search-<ts>/`` root).
STORE_FILENAME = "campaign.db"

#: The full current layout, applied to a fresh database. Mirrors the cumulative effect of
#: every entry in :data:`_MIGRATIONS`; see the module docstring for why both exist.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaign (
    id            INTEGER PRIMARY KEY,
    name          TEXT,
    mode          TEXT,
    config_dir    TEXT,
    config_json   TEXT,
    created_at    REAL,
    strategy_state BLOB,
    stop_kind     TEXT,           -- which criterion ended a search (batches/metric/…)
    stop_reason   TEXT,           -- human-readable explanation
    batches       INTEGER,        -- batches completed
    elapsed_s     REAL,           -- wall-clock seconds
    description   TEXT,           -- the launcher's "what is this run for?"
    -- Execution provenance, lifted from _execution/execution.yaml (see record_execution).
    -- Typed columns for the fields compared ACROSS campaigns; execution_json keeps the
    -- whole document so cluster_info/env/run_as_user stay reachable via json_extract.
    robovast_version     TEXT,
    execution_type       TEXT,    -- local | cluster
    image                TEXT,
    image_revision       TEXT,    -- repo@sha256:… the runs actually used
    execution_started_at TEXT,    -- ISO 8601; execution.yaml's misnamed "execution_time"
    execution_json       TEXT,
    -- Who said they started this. Self-declared and unverified: with one shared secret
    -- nobody can prove who they are, so this answers "who says they did?" and the UI
    -- labels it as such. NULL means nobody gave a name -- a different fact from
    -- somebody anonymous, and not one to paper over with a placeholder.
    created_by    TEXT,
    -- Which commit composed the campaign, and whether that commit describes it. Separate
    -- from robovast_version because that falls back to a package semver when the git lookup
    -- fails, so it can read as an answer while carrying no revision at all -- and "which
    -- commit do I check out to re-run this?" needs a real one. robovast_dirty is the honest
    -- half: a dirty checkout means the recorded revision does NOT describe the code that
    -- ran, and a re-run cannot be verified against it.
    robovast_revision        TEXT,
    robovast_revision_source TEXT,   -- git | baked; a baked value is short, not truncated
    robovast_dirty           INTEGER,  -- 0/1, NULL when it could not be determined
    -- Where the configuration came from. A RECORD, never a link: nothing reads these back,
    -- and a re-run still relaunches from the frozen _config/. The workspace named may have
    -- been renamed or deleted since -- or, for an ingested campaign, may never have existed
    -- on this deployment. Typed columns rather than a JSON blob by the same rule as the
    -- execution provenance above: each is compared ACROSS campaigns ("what else came from
    -- this workspace / ran this .vast / descends from this campaign"). Unlike execution_json
    -- there is no larger document behind them -- these columns ARE the record -- so a blob
    -- beside them would be a second source of truth rather than a home for the remainder.
    -- For a re-run the workspace columns name the ROOT of the chain, copied from the parent
    -- at launch, so lineage survives the parent's deletion and needs no walking.
    origin_kind           TEXT,   -- workspace | retrigger; open vocabulary
    origin_workspace_id   TEXT,
    origin_workspace_name TEXT,
    origin_config_path    TEXT,   -- workspace-relative; _config/ keeps only the basename
    origin_from_campaign  TEXT,   -- the immediate parent, for origin_kind='retrigger'
    -- Which config version a re-run read, and what the migration ladder did to get there. A
    -- re-run stages a copy of the parent's frozen .vast and migrates that copy, so two runs
    -- of "the same campaign" can read different config versions -- a difference a reader
    -- comparing their results has to see. origin_config_version_from is written on every
    -- re-run, so an empty step list means "read a current config" rather than "nobody
    -- looked"; NULL means the run recorded nothing about it.
    origin_config_version_from    INTEGER,
    origin_config_migration_steps TEXT   -- JSON ["1_to_2", ...]; NULL when none were applied
);
CREATE TABLE IF NOT EXISTS batch (
    id          INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaign(id),
    idx         INTEGER NOT NULL,
    dir         TEXT,
    created_at  REAL,
    asked       INTEGER,         -- parameter sets the strategy PROPOSED for this batch
    recalls_recorded INTEGER,    -- 1: its recalled cells have unit rows; NULL: written before they could
    complete    INTEGER,         -- 1: all its units are recorded; NULL: running or interrupted
    stage_id    INTEGER REFERENCES stage(id)  -- the search stage that proposed it; NULL in batch mode
);
CREATE TABLE IF NOT EXISTS unit (
    id            INTEGER PRIMARY KEY,
    batch_id      INTEGER NOT NULL REFERENCES batch(id),
    paramset_id   TEXT NOT NULL,
    config_name   TEXT,
    params_json   TEXT,
    objective     REAL,            -- the sole objective value (single-objective); NULL otherwise
    objectives_json TEXT,          -- all named objectives
    measures_json TEXT,            -- named quality-diversity measures
    n_samples     INTEGER,
    status        TEXT,
    result_dir    TEXT,
    created_at    REAL,
    n_reps        INTEGER,         -- repetitions ALLOCATED to this cell; n_samples is what came back
    channels_json TEXT,            -- {scenario, sim, sut}: what each variation channel resolved to
    recalled_from INTEGER REFERENCES unit(id)  -- status 'recalled': the unit that measured this cell
);
CREATE TABLE IF NOT EXISTS job (
    id           INTEGER PRIMARY KEY,
    campaign_id  INTEGER NOT NULL REFERENCES campaign(id),
    job_dir      TEXT,             -- campaign-relative, e.g. _jobs/batch-0/job-3
    sysinfo_json TEXT,             -- sysinfo.yaml verbatim: one host record per job
    created_at   REAL,
    node_label   TEXT              -- which machine; joins to node.node_label
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_job_dir ON job (campaign_id, job_dir);
CREATE TABLE IF NOT EXISTS node (
    id               INTEGER PRIMARY KEY,
    campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
    node_label       TEXT,            -- hash of the node's name; never the name itself
    cpu_name         TEXT,            -- /proc/cpuinfo model, which Kubernetes cannot report
    capacity_json    TEXT,            -- status.capacity: cpu, memory, gpu, ephemeral-storage
    allocatable_json TEXT,            -- status.allocatable: what the scheduler may hand out
    node_info_json   TEXT,            -- status.nodeInfo minus machineID/systemUUID
    labels_json      TEXT,            -- metadata.labels minus kubernetes.io/hostname
    first_seen       REAL,
    calibration_json TEXT             -- what this node's calibration measured and allocated
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_node_label ON node (campaign_id, node_label);
CREATE TABLE IF NOT EXISTS run (
    id              INTEGER PRIMARY KEY,
    unit_id         INTEGER NOT NULL REFERENCES unit(id),
    run_id          INTEGER NOT NULL,   -- numeric run index within the config dir
    status          TEXT,               -- passed / failed / error / killed / invalid / unknown
    passed          INTEGER,            -- 0/1
    errors          INTEGER,
    failures        INTEGER,
    tests           INTEGER,
    duration_s      REAL,
    start_time      TEXT,               -- ISO 8601
    failure_message TEXT,               -- NULL when passed
    created_at      REAL,
    job_id          INTEGER REFERENCES job(id)
);
CREATE INDEX IF NOT EXISTS idx_run_unit ON run (unit_id);
CREATE TABLE IF NOT EXISTS container_failure (
    id            INTEGER PRIMARY KEY,
    campaign_id   INTEGER NOT NULL REFERENCES campaign(id),
    detected_at   TEXT,               -- ISO 8601, when the runner saw the restart
    batch         TEXT,               -- the batch tag, e.g. batch-2
    job_name      TEXT,               -- the Kubernetes Job
    job_dir       TEXT,               -- campaign-relative, e.g. _jobs/batch-2/job-7
    runs_json     TEXT,               -- ["<config>/<run>", ...] this job was executing
    pod_name      TEXT,
    node_label    TEXT,               -- hashed, like node.node_label -- never a hostname
    container     TEXT,
    role          TEXT,               -- scenario / sut / simulation / <ad-hoc> / init
    image         TEXT,
    image_id      TEXT,               -- the digest that actually ran
    restart_count INTEGER,
    reason        TEXT,               -- last_state.terminated.reason
    exit_code     INTEGER,
    signal        INTEGER,
    signal_name   TEXT,               -- SIGBUS for 135; nobody should redo that by hand
    message       TEXT,
    started_at    TEXT,
    finished_at   TEXT,
    pod_phase     TEXT,
    cpu_limit     TEXT,               -- as declared; NULL means NO LIMIT, itself a finding
    memory_limit  TEXT,
    log_status    TEXT,               -- captured / gone / empty / unavailable[: <code>]
    log_lines     INTEGER,
    log_tail      TEXT                -- the dead container's own last words
);
CREATE INDEX IF NOT EXISTS idx_container_failure_campaign
    ON container_failure (campaign_id);
CREATE TABLE IF NOT EXISTS stage (
    id               INTEGER PRIMARY KEY,
    campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
    idx              INTEGER NOT NULL,      -- the stage's position in the file, from 0
    name             TEXT NOT NULL,
    over_json        TEXT,       -- JSON [dim, ...]: the dimensions it searched
    space_json       TEXT,       -- JSON {dim: domain}: them as searched, declared or a region read
    point_json       TEXT,       -- JSON {dim: value}: every other dimension it stood on
    within           TEXT,       -- the stage whose region it searched; NULL for the declared space
    region_from_json TEXT,       -- JSON: that region as read (its rule, cells and box)
    strategy         TEXT,
    objective        TEXT,       -- its sole objective; NULL with several
    direction        TEXT,
    definition_digest TEXT,      -- hash of its resolved definition and of the point it stood on
    started_at       REAL,
    ended_at         REAL,
    batches          INTEGER,
    evaluations      INTEGER,
    runs             INTEGER,
    stop_kind        TEXT,       -- what ended it: a criterion, exhausted, stage_condition, ...
    stop_reason      TEXT,
    answer_json      TEXT,       -- JSON {rule, unit_id, values, objective} or the rule and why it failed
    region_json      TEXT,       -- JSON {rule, cells, box} or the rule and why it failed
    outcome          TEXT        -- not_run | running | done | condition | stopped | error | unproductive
);
"""

# 0 -> 1: the initial schema, frozen as it shipped. This is deliberately NOT
# :data:`_SCHEMA`: that constant now carries the *current* layout, so reusing it here would
# jump a v0 store straight to the newest tables and the later ``ALTER TABLE ... ADD
# COLUMN`` steps would then fail on columns that already exist. A shipped migration is a
# historical record — it describes what version 1 was, not what the schema is now. Uses
# ``IF NOT EXISTS`` so a store created by a pre-versioning robovast (tables already
# present, ``user_version`` 0) adopts version 1 without modification.
_MIGRATION_INITIAL = """
CREATE TABLE IF NOT EXISTS campaign (
    id            INTEGER PRIMARY KEY,
    name          TEXT,
    mode          TEXT,
    config_dir    TEXT,
    config_json   TEXT,
    created_at    REAL,
    strategy_state BLOB,
    stop_kind     TEXT,
    stop_reason   TEXT,
    batches       INTEGER,
    elapsed_s     REAL
);
CREATE TABLE IF NOT EXISTS batch (
    id          INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaign(id),
    idx         INTEGER NOT NULL,
    dir         TEXT,
    created_at  REAL
);
CREATE TABLE IF NOT EXISTS unit (
    id            INTEGER PRIMARY KEY,
    batch_id      INTEGER NOT NULL REFERENCES batch(id),
    paramset_id   TEXT NOT NULL,
    config_name   TEXT,
    params_json   TEXT,
    objective     REAL,
    objectives_json TEXT,
    measures_json TEXT,
    n_samples     INTEGER,
    status        TEXT,
    result_dir    TEXT,
    created_at    REAL
);
"""

# 1 -> 2: per-run outcomes. ``unit`` stops one level short of the results tree —
# ``n_samples`` and ``status`` are lossy roll-ups of runs that had no row of their
# own. The ``run`` table completes ``campaign -> batch -> unit -> run`` and mirrors
# each run's ``test.xml`` (the runner's contract), so pass/fail is queryable live
# and the ``runs`` table can be built from it instead of re-parsing the XML.
_MIGRATION_ADD_RUN = """
CREATE TABLE IF NOT EXISTS run (
    id              INTEGER PRIMARY KEY,
    unit_id         INTEGER NOT NULL REFERENCES unit(id),
    run_id          INTEGER NOT NULL,   -- numeric run index within the config dir
    status          TEXT,               -- passed / failed / error / killed / unknown
    passed          INTEGER,            -- 0/1
    errors          INTEGER,
    failures        INTEGER,
    tests           INTEGER,
    duration_s      REAL,
    start_time      TEXT,               -- ISO 8601
    failure_message TEXT,               -- NULL when passed
    created_at      REAL
);
CREATE INDEX IF NOT EXISTS idx_run_unit ON run (unit_id);
"""

# 2 -> 3: the campaign's free-text description. ``name`` cannot carry it: it is an id
# fragment (sanitized, no spaces — see ``campaign_id_for``), whereas this is the
# launch-time "what is this run for?" a caller passes to ``start_campaign``. Stored
# beside the campaign it describes, so it survives a service restart and travels with a
# downloaded results tree instead of living only in the launcher's memory.
_MIGRATION_ADD_DESCRIPTION = """
ALTER TABLE campaign ADD COLUMN description TEXT;
"""

# 3 -> 4: the execution job, and the campaign's own provenance.
#
# ``job`` is its own table rather than columns on ``run`` because ``sysinfo.yaml`` is
# written by the *job*, the unit that ran on a host, and reached from its run through the
# run dir's ``job`` symlink.
#
# The ``campaign`` columns lift ``_execution/execution.yaml`` into the row it describes.
# They are the fields compared ACROSS campaigns ("which of these ran which image?"), and
# the SQL interface can attach several campaigns at once, so keeping them in a YAML file
# meant that join could not be written. ``execution_json`` retains the whole document;
# the typed columns follow the convention ``unit.objective`` already sets by lifting the
# scalar out of ``objectives_json``.
_MIGRATION_ADD_JOB_AND_PROVENANCE = """
CREATE TABLE IF NOT EXISTS job (
    id           INTEGER PRIMARY KEY,
    campaign_id  INTEGER NOT NULL REFERENCES campaign(id),
    job_dir      TEXT,
    sysinfo_json TEXT,
    created_at   REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_job_dir ON job (campaign_id, job_dir);
ALTER TABLE run ADD COLUMN job_id INTEGER REFERENCES job(id);
ALTER TABLE campaign ADD COLUMN robovast_version TEXT;
ALTER TABLE campaign ADD COLUMN execution_type TEXT;
ALTER TABLE campaign ADD COLUMN image TEXT;
ALTER TABLE campaign ADD COLUMN image_revision TEXT;
ALTER TABLE campaign ADD COLUMN execution_started_at TEXT;
ALTER TABLE campaign ADD COLUMN execution_json TEXT;
"""

# 4 -> 5: who says they started the campaign.
#
# Nullable and never backfilled: campaigns that ran before anyone could give a name
# genuinely have none, and inventing one would make the column lie about the past.
_MIGRATION_ADD_CREATED_BY = """
ALTER TABLE campaign ADD COLUMN created_by TEXT;
"""

# 5 -> 6: which commit composed the campaign.
#
# Queried across campaigns ("what else ran at this revision?", "which results came from a
# dirty tree?"), so typed columns rather than json_extract from execution_json. Nullable and
# never backfilled: a campaign recorded before this existed genuinely has no revision, and
# `robovast_version` cannot be promoted into one -- it may hold a semver.
_MIGRATION_ADD_CODE_REVISION = """
ALTER TABLE campaign ADD COLUMN robovast_revision TEXT;
ALTER TABLE campaign ADD COLUMN robovast_revision_source TEXT;
ALTER TABLE campaign ADD COLUMN robovast_dirty INTEGER;
"""

# 6 -> 7: where the campaign's configuration came from.
#
# Typed rather than a JSON document because each column answers a cross-campaign question;
# see the comment on the columns in _SCHEMA for why there is no origin_json beside them.
# Nullable and never backfilled, for the same reason as created_by: a campaign recorded
# before this existed genuinely has no origin, and the .vast basename recoverable from its
# _config/ is not one -- it says nothing about which workspace, and inventing the rest would
# make the column lie about the past.
_MIGRATION_ADD_ORIGIN = """
ALTER TABLE campaign ADD COLUMN origin_kind           TEXT;
ALTER TABLE campaign ADD COLUMN origin_workspace_id   TEXT;
ALTER TABLE campaign ADD COLUMN origin_workspace_name TEXT;
ALTER TABLE campaign ADD COLUMN origin_config_path    TEXT;
ALTER TABLE campaign ADD COLUMN origin_from_campaign  TEXT;
"""

# 7 -> 8: what a container died of, when the kubelet restarted it under a running trial.
# Its own table rather than columns on ``run`` because the grain is the JOB: one container
# death invalidates every run the job was carrying, so one row records one fact once
# instead of duplicating a log tail per run. And because it must be writable when there are
# no ``run`` rows at all -- a campaign that dies mid-batch never records any, which is
# precisely the campaign whose evidence went missing.
_MIGRATION_ADD_CONTAINER_FAILURE = """
CREATE TABLE IF NOT EXISTS container_failure (
    id            INTEGER PRIMARY KEY,
    campaign_id   INTEGER NOT NULL REFERENCES campaign(id),
    detected_at   TEXT,               -- ISO 8601, when the runner saw the restart
    batch         TEXT,               -- the batch tag, e.g. batch-2
    job_name      TEXT,               -- the Kubernetes Job
    job_dir       TEXT,               -- campaign-relative, e.g. _jobs/batch-2/job-7
    runs_json     TEXT,               -- ["<config>/<run>", ...] this job was executing
    pod_name      TEXT,
    node_name     TEXT,
    container     TEXT,
    role          TEXT,               -- scenario / sut / simulation / <ad-hoc> / init
    image         TEXT,
    image_id      TEXT,               -- the digest that actually ran
    restart_count INTEGER,
    reason        TEXT,               -- last_state.terminated.reason
    exit_code     INTEGER,
    signal        INTEGER,
    signal_name   TEXT,               -- SIGBUS for 135; nobody should redo that by hand
    message       TEXT,
    started_at    TEXT,
    finished_at   TEXT,
    pod_phase     TEXT,
    cpu_limit     TEXT,               -- as declared; NULL means NO LIMIT, itself a finding
    memory_limit  TEXT,
    log_status    TEXT,               -- captured / gone / empty / unavailable[: <code>]
    log_lines     INTEGER,
    log_tail      TEXT                -- the dead container's own last words
);
CREATE INDEX IF NOT EXISTS idx_container_failure_campaign
    ON container_failure (campaign_id);
"""

# 8 -> 9: which MACHINE a job ran on, and what that machine is.
#
# A run could say what CPU model it saw but not which of several identical-looking nodes it
# landed on, so on a mixed cluster a slower machine was indistinguishable from run-to-run
# variance. ``node`` holds one row per machine a campaign actually USED -- not per cluster
# node, which would describe mostly machines the campaign never touched and would go stale
# between batches.
#
# Keyed by ``node_label``, a hash of the node's name (see ``collect_sysinfo.node_label``),
# because campaign data is published: a name would ship in every archive. The rename of
# ``container_failure.node_name`` is part of the same change -- that column held a raw
# hostname, and leaving it under a name that now means something else would be worse than
# either.
#
# Existing rows are NOT backfilled: these migrations are executed as plain SQL and SQLite
# has no sha256, so a hostname already stored stays stored. This makes new campaigns clean;
# it does not retroactively clean old ones.
_MIGRATION_ADD_NODE = """
CREATE TABLE IF NOT EXISTS node (
    id               INTEGER PRIMARY KEY,
    campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
    node_label       TEXT,
    cpu_name         TEXT,
    capacity_json    TEXT,
    allocatable_json TEXT,
    node_info_json   TEXT,
    labels_json      TEXT,
    first_seen       REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_node_label ON node (campaign_id, node_label);
ALTER TABLE job ADD COLUMN node_label TEXT;
ALTER TABLE container_failure RENAME COLUMN node_name TO node_label;
"""

# 9 -> 10: how many parameter sets a batch PROPOSED, which is not how many it recorded.
#
# `search.history.recorded_batches` counted the unit rows and called that the ask size,
# because until now every draw left one. A repeated draw does not: two draws with the same
# values are one cell (`ParamSet.id` is derived from them, and results are addressed by
# it), so the batch composes and records it once. Derived from the rows, the replay would
# then ask for fewer than the original did and every parameter set after it would differ.
#
# NULL on a store written before this, where the row count IS the ask size -- no draw was
# ever collapsed there, because a repeated one aborted the campaign instead.
_MIGRATION_ADD_BATCH_ASKED = """
ALTER TABLE batch ADD COLUMN asked INTEGER;
"""

# 10 -> 11: how many repetitions a cell was ALLOCATED, which `n_samples` does not say.
#
# `n_samples` counts what came back -- the runs that produced a trustworthy result. What a
# cell was GIVEN is a different number, and under `search.repetitions` it differs per cell
# by design. The live loop counts a batch's cost from the allocation, because that is what
# a `runs` budget caps; on a resume there was nothing to read it from, so every cell was
# recounted at `execution.runs` and an unevenly-spent campaign was recounted as an evenly
# spent one -- the one thing an adaptive policy exists not to be.
#
# NULL on a store written before this, where `execution.runs` IS what every cell got: a
# per-cell allocation could not be recorded, so none was used.
_MIGRATION_ADD_UNIT_N_REPS = """
ALTER TABLE unit ADD COLUMN n_reps INTEGER;
"""

# 11 -> 12: what each variation channel resolved to, for every cell.
#
# `params_json` is the SCENARIO channel only: on a grid campaign it is the configuration's
# `config` block, and on a search campaign it is the parameter set the strategy proposed --
# which the replay feeds back to the strategy, so it cannot carry anything else. A factor
# written on the `sim:` or `sut:` channel therefore reached the results tree as a file and
# the ``runs`` table not at all, and two factors on adjacent lines of one .vast were not equally
# analysable.
#
# Kept beside `params_json` rather than merged into it for that reason: the two answer
# different questions, and a search resume must keep seeing only what it proposed.
#
# NULL on a store written before this. The blocks are recorded per configuration on disk,
# so `campaign_index.rebuild` fills it in for a campaign whose store is reconstructed.
_MIGRATION_ADD_UNIT_CHANNELS = """
ALTER TABLE unit ADD COLUMN channels_json TEXT;
"""

# 12 -> 13: which config version a re-run read, and how it was brought forward.
#
# Nullable and never backfilled, like the origin columns themselves: a re-run recorded before
# this existed did not keep which version it read, and its parent's frozen config no longer
# answers it -- the parent may have been re-run again since, and the version the ladder would
# produce today is not the one that ran.
_MIGRATION_ADD_ORIGIN_CONFIG_VERSION = """
ALTER TABLE campaign ADD COLUMN origin_config_version_from    INTEGER;
ALTER TABLE campaign ADD COLUMN origin_config_migration_steps TEXT;
"""

# 13 -> 14: the cells a search batch RECALLED rather than ran.
#
# A cell an earlier batch measured is not run again; the strategy is told what it scored
# then, and the replay on a resume tells it the same. A recalled cell is a ``unit`` row with
# status ``'recalled'`` and ``recalled_from`` naming the unit that measured it, carrying no
# objectives of its own.
#
# ``batch.recalls_recorded`` separates a batch that recalled nothing from one written before
# a recall had a row: NULL on every batch recorded before this step, whose replay reads its
# recalls off the proposals it re-asks (``search.history.RecordedBatch.with_recalls``).
_MIGRATION_ADD_RECALLED = """
ALTER TABLE batch ADD COLUMN recalls_recorded INTEGER;
ALTER TABLE unit ADD COLUMN recalled_from INTEGER REFERENCES unit(id);
"""

# 14 -> 15: whether a batch recorded all of its units.
#
# A batch row is opened before its cells run and its units are recorded as they are scored,
# so an interrupted batch leaves a row with some of its units. ``complete`` is set once the
# last one -- recalled cells included -- is recorded; a resume replays only complete batches
# and finishes the one that is not (``search.history.unfinished_batch``).
#
# Backfilled where the record decides it: a batch that is not its campaign's last was
# followed by another, which the loop opens only after telling the strategy this one, and a
# batch the campaign's recorded ``batches`` count covers was finished by that count's
# definition. A last batch neither covers stays NULL; a resume re-asks it and runs whatever
# cells it lacks, none if it had them all.
#
# ``_BATCH_COMPLETE_BEFORE_15`` is that rule as a condition on a ``batch`` row, shared with
# :func:`read_batch_objectives`, which reads a store without migrating it.
_BATCH_COMPLETE_BEFORE_15 = (
    "(batch.idx < (SELECT MAX(later.idx) FROM batch later "
    "WHERE later.campaign_id = batch.campaign_id) "
    "OR batch.idx < COALESCE((SELECT c.batches FROM campaign c "
    "WHERE c.id = batch.campaign_id), 0))")
_MIGRATION_ADD_BATCH_COMPLETE = f"""
ALTER TABLE batch ADD COLUMN complete INTEGER;
UPDATE batch SET complete = 1 WHERE {_BATCH_COMPLETE_BEFORE_15};
"""

# 15 -> 16: what a node's calibration measured and what it allocated.
#
# Under ``sizing: calibrated`` every run on a node is sized from that node's probe, so the
# figures decide how much CPU and memory each run's containers had -- a condition of the run as
# much as the machine is. Kept on the machine's own row, where every run already joins
# (``run.job_id -> job.node_label -> node``): the figures are frozen once set, so one row per
# node is one record per run. NULL where the node was not calibrated.
_MIGRATION_ADD_NODE_CALIBRATION = """
ALTER TABLE node ADD COLUMN calibration_json TEXT;
"""

# 16 -> 17: a search runs in stages, and each batch belongs to one.
#
# A search campaign recorded before stages ran in one, over its whole search space, so the
# step gives it that stage: named ``search``, over every declared dimension, ended the way the
# campaign row says the search ended, and holding every batch. Every reader then reads one
# shape. A batch-mode campaign has no stage and its batch keeps ``stage_id`` NULL.
_MIGRATION_ADD_STAGE = """
CREATE TABLE IF NOT EXISTS stage (
    id               INTEGER PRIMARY KEY,
    campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
    idx              INTEGER NOT NULL,      -- the stage's position in the file, from 0
    name             TEXT NOT NULL,
    over_json        TEXT,       -- JSON [dim, ...]: the dimensions it searched
    space_json       TEXT,       -- JSON {dim: domain}: them as searched, declared or a region read
    point_json       TEXT,       -- JSON {dim: value}: every other dimension it stood on
    within           TEXT,       -- the stage whose region it searched; NULL for the declared space
    region_from_json TEXT,       -- JSON: that region as read (its rule, cells and box)
    strategy         TEXT,
    objective        TEXT,       -- its sole objective; NULL with several
    direction        TEXT,
    definition_digest TEXT,      -- hash of its resolved definition and of the point it stood on
    started_at       REAL,
    ended_at         REAL,
    batches          INTEGER,
    evaluations      INTEGER,
    runs             INTEGER,
    stop_kind        TEXT,       -- what ended it: a criterion, exhausted, stage_condition, ...
    stop_reason      TEXT,
    answer_json      TEXT,       -- JSON {rule, unit_id, values, objective} or the rule and why it failed
    region_json      TEXT,       -- JSON {rule, cells, box} or the rule and why it failed
    outcome          TEXT        -- not_run | running | done | condition | stopped | error | unproductive
);
ALTER TABLE batch ADD COLUMN stage_id INTEGER REFERENCES stage(id);
INSERT INTO stage (campaign_id, idx, name, over_json, space_json, point_json, strategy,
                   objective, direction, started_at, batches, stop_kind, stop_reason, outcome)
SELECT c.id, 0, 'search',
       (SELECT json_group_array(key)
          FROM json_each(json_extract(c.config_json, '$.search.search_space'))),
       json_extract(c.config_json, '$.search.search_space'),
       '{}',
       json_extract(c.config_json, '$.search.strategy'),
       CASE WHEN json_array_length(json_extract(c.config_json, '$.search.objectives')) = 1
            THEN json_extract(c.config_json, '$.search.objectives[0].name') END,
       CASE WHEN json_array_length(json_extract(c.config_json, '$.search.objectives')) = 1
            THEN COALESCE(json_extract(c.config_json, '$.search.objectives[0].direction'),
                          'maximize') END,
       c.created_at, c.batches, c.stop_kind, c.stop_reason,
       CASE WHEN c.stop_kind IS NULL THEN 'running'
            WHEN c.stop_kind IN ('stopped', 'error', 'unproductive') THEN c.stop_kind
            ELSE 'done' END
  FROM campaign c WHERE c.mode = 'search';
UPDATE batch SET stage_id = (SELECT s.id FROM stage s
                              WHERE s.campaign_id = batch.campaign_id AND s.idx = 0)
 WHERE stage_id IS NULL;
"""

# Current schema version, stored in the database as ``PRAGMA user_version``.
SCHEMA_VERSION = 17

# Ordered, append-only migrations: ``_MIGRATIONS[i]`` is the SQL that upgrades a
# database from ``user_version == i`` to ``user_version == i + 1``. To change the
# layout, append a migration (``ALTER TABLE ... ADD COLUMN``, ``CREATE TABLE``, a
# backfill ``UPDATE`` ...), mirror it into :data:`_SCHEMA` **in the same column order**,
# and bump :data:`SCHEMA_VERSION`; never edit an existing entry. This lets a store
# written by any older robovast migrate forward on open, while ``_SCHEMA`` stays
# readable as the current layout.
_MIGRATIONS = [
    _MIGRATION_INITIAL,
    _MIGRATION_ADD_RUN,
    _MIGRATION_ADD_DESCRIPTION,
    _MIGRATION_ADD_JOB_AND_PROVENANCE,
    _MIGRATION_ADD_CREATED_BY,
    _MIGRATION_ADD_CODE_REVISION,
    _MIGRATION_ADD_ORIGIN,
    _MIGRATION_ADD_CONTAINER_FAILURE,
    _MIGRATION_ADD_NODE,
    _MIGRATION_ADD_BATCH_ASKED,
    _MIGRATION_ADD_UNIT_N_REPS,
    _MIGRATION_ADD_UNIT_CHANNELS,
    _MIGRATION_ADD_ORIGIN_CONFIG_VERSION,
    _MIGRATION_ADD_RECALLED,
    _MIGRATION_ADD_BATCH_COMPLETE,
    _MIGRATION_ADD_NODE_CALIBRATION,
    _MIGRATION_ADD_STAGE,
]

assert len(_MIGRATIONS) == SCHEMA_VERSION  # one migration per version step

#: Each origin column and the ``CampaignOrigin`` field it carries, in the order
#: :meth:`CampaignStore.create_campaign` binds them and :func:`read_campaign_origin` reads
#: them back. One mapping so the INSERT, the SELECT and the round trip cannot drift apart.
_ORIGIN_COLUMNS = {
    "origin_kind": "kind",
    "origin_workspace_id": "workspace_id",
    "origin_workspace_name": "workspace_name",
    "origin_config_path": "config_path",
    "origin_from_campaign": "from_campaign",
    "origin_config_version_from": "config_version_from",
    "origin_config_migration_steps": "config_migration_steps",
}

#: Origin fields stored as a JSON document rather than a scalar, decoded on the way back.
_ORIGIN_JSON_FIELDS = ("config_migration_steps",)


def _json_or_none(value) -> Optional[str]:
    """JSON for a value worth storing, or ``None`` -- so an absent fact stays NULL.

    An empty mapping is ``None`` too: "the API returned nothing for this" and "the node
    genuinely has no labels" are not worth distinguishing in a provenance record, and
    ``{}`` would read as the second while usually meaning the first.
    """
    if not value:
        return None
    return json.dumps(value, default=str, sort_keys=True)


def _origin_row(origin) -> tuple:
    """The :data:`_ORIGIN_COLUMNS` values for *origin*, all NULL when there is none.

    Empty is stored as NULL, by the same rule as ``created_by``: "not recorded" and "recorded
    as empty" are different facts. ``config_version_from`` is an integer and is written as it
    stands -- emptiness is not a thing a version has, and ``or None`` would turn a version 0
    into "nobody looked".
    """
    if origin is None:
        return (None,) * len(_ORIGIN_COLUMNS)
    return (origin.kind or None, origin.workspace_id or None, origin.workspace_name or None,
            origin.config_path or None, origin.from_campaign or None,
            origin.config_version_from, _json_or_none(origin.config_migration_steps))


def _run_tallies(by_status: dict, composition_failed: int, no_sample: int) -> dict[str, int]:
    """The run tallies both :meth:`CampaignStore.run_counts` and :func:`read_run_counts` return.

    One definition, so the live reader and the read-only one cannot report different keys
    for the same store.
    """
    return {
        "num_runs": sum(by_status.values()),
        "num_passed": by_status.get("passed", 0),
        "num_failed": by_status.get("failed", 0),
        "num_errors": by_status.get("error", 0),
        "num_killed": by_status.get("killed", 0),
        "num_invalid": by_status.get("invalid", 0),
        "num_composition_failed": composition_failed,
        "num_no_sample": no_sample,
    }


class CampaignStore:
    """Thin sqlite wrapper for recording a search campaign."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._migrate()
        # Set by whoever has a cluster to ask (see :meth:`set_node_facts_resolver`).
        # Absent by default so this module keeps no Kubernetes dependency and every
        # caller that has no cluster -- a re-index, an import -- works
        # unchanged.
        self._node_facts: Optional[Callable[[str], Optional[dict]]] = None

    def set_node_facts_resolver(
            self, resolver: Optional[Callable[[str], Optional[dict]]]) -> None:
        """Install what turns a node label into that machine's hardware facts.

        The store learns a machine's LABEL from the run's own sysinfo, but the facts
        behind it -- cores, memory, kernel -- live in the cluster API, which a storage
        module has no business dialling. So the driver, which has both, hands the lookup
        in. Without one the ``node`` rows still appear, carrying the label and the CPU
        model the run itself reported; only the API-side facts are missing, which is the
        honest result of nobody being able to ask.
        """
        self._node_facts = resolver

    def _migrate(self) -> None:
        """Bring the store up to :data:`SCHEMA_VERSION`.

        A brand-new database gets :data:`_SCHEMA` in one step — the current layout,
        applied directly rather than reconstructed by replaying every migration. An
        existing database (lower ``user_version``, or 0 for the pre-versioning schema) is
        upgraded in place through the pending :data:`_MIGRATIONS`. One written by a
        *newer* robovast (higher ``user_version``) is left untouched and read
        best-effort: our queries use ``SELECT *`` / explicit columns, so unknown
        columns and tables are simply ignored.
        """
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            if version > SCHEMA_VERSION:
                logger.warning(
                    "Campaign store %s is schema v%d but this robovast supports "
                    "v%d; reading best-effort.", self.db_path, version, SCHEMA_VERSION)
            return
        if version == 0 and not self._has_tables():
            # Fresh database: apply the current layout wholesale. Distinguished from a
            # pre-versioning store (``user_version`` 0 *with* tables), which must go
            # through the ladder so its existing rows keep their columns.
            self._conn.executescript(_SCHEMA)
        else:
            for v in range(version, SCHEMA_VERSION):
                self._migrate_one(v)
        # PRAGMA can't be parameterized; SCHEMA_VERSION is a constant we control.
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.commit()

    def _migrate_one(self, version: int) -> None:
        """Apply the step from *version* to the next in one transaction, with its stamp.

        Either the whole step lands and ``user_version`` says so, or nothing of it does: a step
        that fails part-way -- a statement this sqlite cannot run -- leaves the store at
        *version*, readable as it was and migrated again on the next open, rather than half
        upgraded under a number that names neither layout.
        """
        try:
            self._conn.executescript(
                f"BEGIN;\n{_MIGRATIONS[version]}\nPRAGMA user_version = {version + 1};\nCOMMIT;")
        except sqlite3.Error:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    def _has_tables(self) -> bool:
        """True when this database already holds a campaign schema."""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'").fetchone()
        return bool(row[0])

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "CampaignStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def create_campaign(self, name: str, config: dict, mode: str = "search",
                        config_dir: str = "", created_at: Any = _STAMP_NOW,
                        description: str = "", created_by: str = "",
                        origin=None) -> int:
        """Insert the campaign row. ``created_at`` is the campaign's START time.

        Omitting it stamps now, which is correct for the live path: the controller calls
        this as the campaign begins, in both modes. A caller building a store *after the
        fact* (:func:`robovast.common.campaign_index.build_campaign_store`, for local
        batch runs whose store cannot be written live) must pass the start time it
        recovered from the results tree — "now" would mean indexing time, and the whole
        service reads this column as the campaign's start (listing order, ``started_at``
        in the UI). Passing ``None`` explicitly records NULL: an unknown start time,
        which is the honest answer when the results tree has no record of it.

        ``description`` is the launcher's free text about *this* run (empty when none
        was given); it is recorded verbatim and never derived from the config.

        ``created_by`` is the name the launcher gave for themselves, which with a shared
        secret is a claim rather than a fact. Empty is stored as NULL, because "nobody
        said" and "somebody called themselves X" are different answers and the UI shows
        them differently.

        ``origin`` is a :class:`robovast.service.interface.CampaignOrigin` recording where
        the configuration came from, or ``None`` when the caller does not know -- a campaign
        rebuilt after the fact by :mod:`robovast.common.campaign_index` cannot know, and
        stores NULL rather than a guess. Empty fields are stored as NULL by the same rule as
        ``created_by``. Nothing reads these back to run anything; see the class.

        **Idempotent by ``name``.** A campaign whose row already exists re-opens it and is
        left exactly as it was, rather than gaining a second row. This is what lets a
        controller be re-entered for a campaign already under way -- the store it is handed
        may carry the rows of an earlier life -- and the first write is the one kept on
        purpose: the row records how the campaign was *started*, which a later re-entry did
        not do and must not restate.
        """
        existing = self._conn.execute(
            "SELECT id FROM campaign WHERE name = ?", (name,)).fetchone()
        if existing is not None:
            return existing[0]
        origin_values = _origin_row(origin)
        cur = self._conn.execute(
            "INSERT INTO campaign (name, mode, config_dir, config_json, created_at, "
            f"description, created_by, {', '.join(_ORIGIN_COLUMNS)}) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?, {', '.join('?' * len(_ORIGIN_COLUMNS))})",
            (name, mode, config_dir, json.dumps(config, default=str),
             time.time() if created_at is _STAMP_NOW else created_at,
             description or None, created_by or None, *origin_values),
        )
        self._conn.commit()
        return cur.lastrowid

    def declare_stages(self, campaign_id: int, stages: list[dict]) -> list[int]:
        """Write a row for every stage of a search, ``not_run``, and return their ids in order.

        *stages* is one ``{name, over, strategy, objective, direction}`` per stage, in the
        file's order. Every stage has its row from the start, so a campaign that ends before
        its last stage records which stages never ran. **Idempotent**: a campaign re-entered
        after a restart already has its rows, which are returned as they are.
        """
        existing = self.stages(campaign_id)
        if existing:
            return [row["id"] for row in existing]
        ids = []
        for idx, st in enumerate(stages):
            cur = self._conn.execute(
                "INSERT INTO stage (campaign_id, idx, name, over_json, strategy, objective, "
                "direction, outcome) VALUES (?, ?, ?, ?, ?, ?, ?, 'not_run')",
                (campaign_id, idx, st["name"], json.dumps(st["over"]), st.get("strategy"),
                 st.get("objective"), st.get("direction")))
            ids.append(cur.lastrowid)
        self._conn.commit()
        return ids

    def open_stage(self, stage_id: int, *, space: dict, point: dict, within=None,
                   region_from=None, definition_digest: str = "") -> None:
        """Mark *stage_id* running, with the space it searches and the point it stands on."""
        self._conn.execute(
            "UPDATE stage SET outcome = 'running', started_at = ?, space_json = ?, "
            "point_json = ?, within = ?, region_from_json = ?, definition_digest = ? "
            "WHERE id = ?",
            (time.time(), json.dumps(space, default=str), json.dumps(point, default=str),
             within, _json_or_none(region_from), definition_digest or None, stage_id))
        self._conn.commit()

    def resume_stage(self, stage_id: int) -> None:
        """Mark *stage_id* running again: a campaign re-entered after a restart carries it on.

        Its start time, space and point stay those it was opened with, so a ``time`` budget
        is measured from when the stage really began.
        """
        self._conn.execute("UPDATE stage SET outcome = 'running' WHERE id = ?", (stage_id,))
        self._conn.commit()

    def close_stage(self, stage_id: int, *, outcome: str, stop_kind: str, stop_reason: str,
                    batches: int, evaluations: int, runs: int, answer=None,
                    region=None) -> None:
        """Record how *stage_id* ended: its outcome, its stop, its spend, its answer and region."""
        self._conn.execute(
            "UPDATE stage SET outcome = ?, ended_at = ?, stop_kind = ?, stop_reason = ?, "
            "batches = ?, evaluations = ?, runs = ?, answer_json = ?, region_json = ? "
            "WHERE id = ?",
            (outcome, time.time(), stop_kind, stop_reason, batches, evaluations, runs,
             _json_or_none(answer), _json_or_none(region), stage_id))
        self._conn.commit()

    def stages(self, campaign_id: int) -> list[sqlite3.Row]:
        """The stages of a search campaign, in the file's order (idx ascending)."""
        return list(self._conn.execute(
            "SELECT * FROM stage WHERE campaign_id = ? ORDER BY idx", (campaign_id,)
        ).fetchall())

    def open_batch(self, campaign_id: int, idx: int, batch_dir: str,
                   asked: Optional[int] = None, stage_id: Optional[int] = None) -> int:
        """Open a batch row. ``asked`` is how many parameter sets the strategy PROPOSED.

        Recorded because it is not always the number of ``unit`` rows that follow: two
        draws with the same values are one cell, composed and recorded once, and a replay
        that asked for the rows would rewind the strategy's stream (see
        :func:`robovast.search.history.recorded_batches`).

        Every batch opened here records its recalled cells (:meth:`record_recall`), so it is
        stamped ``recalls_recorded``: that is what tells a replay it has the whole batch.
        """
        cur = self._conn.execute(
            "INSERT INTO batch (campaign_id, idx, dir, created_at, asked, recalls_recorded, "
            "stage_id) VALUES (?, ?, ?, ?, ?, 1, ?)",
            (campaign_id, idx, batch_dir, time.time(), asked, stage_id),
        )
        self._conn.commit()
        return cur.lastrowid

    def complete_batch(self, batch_id: int) -> None:
        """Mark *batch_id* complete: every unit it will have is recorded.

        That includes its recalled cells, so it is stamped ``recalls_recorded`` too, which
        matters for a batch opened before schema 14 and finished by a resume. A search batch
        is marked before its strategy is told it.
        """
        self._conn.execute(
            "UPDATE batch SET complete = 1, recalls_recorded = 1 WHERE id = ?", (batch_id,))
        self._conn.commit()

    def record_unit(
        self,
        batch_id: int,
        paramset_id: str,
        config_name: str,
        params: dict,
        objectives: dict,
        measures: dict,
        status: str,
        result_dir: str,
        n_samples: Optional[int] = None,
        n_reps: Optional[int] = None,
        channels: Optional[dict] = None,
        objective_name: Optional[str] = None,
    ) -> int:
        """Record one parameter set's outcome.

        ``n_samples`` is what came BACK -- the runs that produced a trustworthy result.
        ``n_reps`` is what the cell was ALLOCATED, which under ``search.repetitions``
        differs per cell and is what a ``runs`` budget counts. ``None`` means the
        campaign's ``execution.runs``.

        ``channels`` is what each variation channel resolved to for this cell
        (``{"scenario": ..., "sim": ..., "sut": ...}``), kept beside ``params`` and never
        merged into it: ``params`` is what a search proposed and is replayed back to the
        strategy, while ``channels`` is what the cell was actually configured with.
        """
        # Surface the sole objective as a queryable REAL column for the common
        # single-objective case; keep the full dict in JSON regardless. A cell of a search in
        # stages is scored on every stage's objectives, and the column is the one of the stage
        # that proposed it (``objective_name``).
        if objective_name is not None:
            objective_scalar = objectives.get(objective_name)
        else:
            objective_scalar = next(iter(objectives.values())) if len(objectives) == 1 else None
        cur = self._conn.execute(
            "INSERT INTO unit (batch_id, paramset_id, config_name, params_json, "
            "objective, objectives_json, measures_json, n_samples, status, result_dir, "
            "created_at, n_reps, channels_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id, paramset_id, config_name,
                json.dumps(params, default=str),
                objective_scalar,
                json.dumps(objectives, default=str),
                json.dumps(measures, default=str),
                n_samples,
                status, result_dir, time.time(),
                n_reps,
                json.dumps(channels, default=str) if channels else None,
            ),
        )
        self._conn.commit()
        return cur.lastrowid

    def record_recall(self, batch_id: int, paramset_id: str, params: dict) -> int:
        """Record that *batch_id* re-proposed a cell an earlier batch measured.

        The row points at the unit that measured the cell -- the first ``evaluated`` one of
        this campaign with that ``paramset_id``, which is the evaluation the loop recalls --
        and carries nothing of its outcome: no config name, result directory, objectives or
        runs, and ``n_reps`` 0 because the batch allocated it nothing. Readers that count
        cells, runs or objectives therefore pass over it, and the replay reads the answer
        from the unit it names.

        Raises ``LookupError`` when the campaign has no such unit: a recall of a cell nobody
        measured would tell a replay an answer that does not exist.
        """
        source = self._conn.execute(
            "SELECT u.id FROM unit u JOIN batch b ON u.batch_id = b.id "
            "WHERE b.campaign_id = (SELECT campaign_id FROM batch WHERE id = ?) "
            "AND u.paramset_id = ? AND u.status = 'evaluated' ORDER BY u.id LIMIT 1",
            (batch_id, paramset_id)).fetchone()
        if source is None:
            raise LookupError(
                f"batch {batch_id} recalls parameter set {paramset_id!r}, but no unit of its "
                f"campaign evaluated it")
        cur = self._conn.execute(
            "INSERT INTO unit (batch_id, paramset_id, config_name, params_json, "
            "objectives_json, measures_json, n_samples, status, result_dir, created_at, "
            "n_reps, recalled_from) "
            "VALUES (?, ?, '', ?, '{}', '{}', 0, 'recalled', '', ?, 0, ?)",
            (batch_id, paramset_id, json.dumps(params, default=str), time.time(),
             source[0]),
        )
        self._conn.commit()
        return cur.lastrowid

    def upsert_node(self, campaign_id: int, label: str,
                    cpu_name: Optional[str] = None,
                    facts: Optional[dict] = None) -> None:
        """Record the machine *label* names, idempotently per campaign.

        One row per machine a campaign actually USED -- not per cluster node. A campaign
        that ran on two of a cluster's forty gets two rows, so the record scales with the
        campaign rather than the cluster and cannot go stale describing machines it never
        touched.

        *facts* is what only the Kubernetes API can say (capacity, allocatable, nodeInfo,
        labels), and the campaign's calibration of the machine where it had one; ``None``
        means nobody could ask -- an unreadable node, or
        a re-index with no cluster in reach. The row is still written, because *which*
        machine a run used is worth recording even when its hardware is not available.
        *cpu_name* comes the other way, from the run's own ``/proc/cpuinfo``: Kubernetes
        reports no CPU model at all, so it is the one hardware fact the API cannot supply.
        """
        if not label:
            return
        row = self._conn.execute(
            "SELECT id, cpu_name, capacity_json, allocatable_json, node_info_json, "
            "labels_json, calibration_json FROM node WHERE campaign_id = ? AND node_label = ?",
            (campaign_id, label)).fetchone()
        facts = facts or {}
        cols = {
            "cpu_name": cpu_name,
            "capacity_json": _json_or_none(facts.get("capacity")),
            "allocatable_json": _json_or_none(facts.get("allocatable")),
            "node_info_json": _json_or_none(facts.get("node_info")),
            "labels_json": _json_or_none(facts.get("labels")),
            "calibration_json": _json_or_none(facts.get("calibration")),
        }
        if row is None:
            self._conn.execute(
                "INSERT INTO node (campaign_id, node_label, cpu_name, capacity_json, "
                "allocatable_json, node_info_json, labels_json, first_seen, calibration_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (campaign_id, label, cols["cpu_name"], cols["capacity_json"],
                 cols["allocatable_json"], cols["node_info_json"], cols["labels_json"],
                 time.time(), cols["calibration_json"]))
            self._conn.commit()
            return
        # Fill gaps only. The first writer wins, so a later job on the same machine cannot
        # rewrite the record -- and a job that could not reach the API cannot blank out
        # facts an earlier one did record.
        missing = {k: v for k, v in cols.items() if v is not None and row[k] is None}
        if missing:
            assignments = ", ".join(f"{k} = ?" for k in missing)
            self._conn.execute(f"UPDATE node SET {assignments} WHERE id = ?",
                               (*missing.values(), row["id"]))
            self._conn.commit()

    def upsert_job(self, campaign_id: int, job_dir: str,
                   sysinfo: Optional[dict],
                   node_facts: Optional[Callable[[str], Optional[dict]]] = None
                   ) -> Optional[int]:
        """Record the execution job at *job_dir*, returning its row id.

        Idempotent on ``(campaign_id, job_dir)``: a second call for the same job resolves
        to the existing row instead of duplicating it.

        ``sysinfo`` may be ``None`` — a job whose ``sysinfo.yaml`` never appeared still
        gets a row, because *which* job a run belonged to is worth recording even when the
        host record is missing. Returns ``None`` for an empty ``job_dir`` (a run with no
        resolvable job), so the caller stores a NULL ``run.job_id`` rather than inventing
        a job.
        """
        if not job_dir:
            return None
        row = self._conn.execute(
            "SELECT id, sysinfo_json FROM job WHERE campaign_id = ? AND job_dir = ?",
            (campaign_id, job_dir)).fetchone()
        sysinfo_json = json.dumps(sysinfo, default=str) if sysinfo else None
        # Already hashed when it was written: the pod recorded the label, never the name
        # (``collect_sysinfo.node_label``). Nothing here can un-hash it, which is the point.
        label = (sysinfo or {}).get("node_label") or None
        if label:
            self.upsert_node(campaign_id, label, (sysinfo or {}).get("cpu_name"),
                             node_facts(label) if node_facts else None)
        if row is not None:
            # Fill in a host record that was absent when the job row was first created
            # (the first run seen may have preceded sysinfo.yaml being written).
            if sysinfo_json and not row["sysinfo_json"]:
                self._conn.execute(
                    "UPDATE job SET sysinfo_json = ?, node_label = ? WHERE id = ?",
                    (sysinfo_json, label, row["id"]))
                self._conn.commit()
            return row["id"]
        cur = self._conn.execute(
            "INSERT INTO job (campaign_id, job_dir, sysinfo_json, created_at, node_label) "
            "VALUES (?, ?, ?, ?, ?)",
            (campaign_id, job_dir, sysinfo_json, time.time(), label))
        self._conn.commit()
        return cur.lastrowid

    def record_runs(self, unit_id: int, runs: list[dict]) -> None:
        """Record per-run outcomes for a unit (one ``run`` row per run).

        Each dict is a :func:`robovast.common.campaign_data.read_run_outcome`
        result: ``run_id``, ``status``, ``passed``, ``errors``, ``failures``,
        ``tests``, ``duration_s``, ``start_time``, ``failure_message``.

        When those dicts also carry ``job_dir`` / ``sysinfo`` (i.e. the caller passed a
        campaign root to ``read_run_outcome``), the corresponding ``job`` rows are
        upserted here and each run gets its ``job_id``. The owning campaign is looked up
        from *unit_id* rather than taken as an argument, so it cannot be passed
        inconsistently with the unit.
        """
        if not runs:
            return
        job_ids: dict[str, Optional[int]] = {}
        if any(r.get("job_dir") for r in runs):
            row = self._conn.execute(
                "SELECT b.campaign_id AS cid FROM unit u JOIN batch b ON u.batch_id = b.id "
                "WHERE u.id = ?", (unit_id,)).fetchone()
            if row is not None:
                for r in runs:
                    job_dir = r.get("job_dir")
                    if job_dir and job_dir not in job_ids:
                        job_ids[job_dir] = self.upsert_job(
                            row["cid"], job_dir, r.get("sysinfo"), self._node_facts)
        for r in runs:
            r["job_id"] = job_ids.get(r.get("job_dir") or "")
        now = time.time()
        self._conn.executemany(
            "INSERT INTO run (unit_id, run_id, status, passed, errors, failures, "
            "tests, duration_s, start_time, failure_message, created_at, job_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (unit_id, r["run_id"], r["status"], r["passed"], r["errors"],
                 r["failures"], r["tests"], r["duration_s"], r["start_time"],
                 r["failure_message"], now, r.get("job_id"))
                for r in runs
            ],
        )
        self._conn.commit()

    def record_outcome(self, campaign_id: int, *, stop_kind: str, stop_reason: str,
                       batches: int, elapsed_s: float) -> None:
        """Persist how/why a search ended (queryable from the ``campaign`` row)."""
        self._conn.execute(
            "UPDATE campaign SET stop_kind = ?, stop_reason = ?, batches = ?, "
            "elapsed_s = ? WHERE id = ?",
            (stop_kind, stop_reason, batches, elapsed_s, campaign_id),
        )
        self._conn.commit()

    def record_execution(self, campaign_id: int, execution: dict) -> None:
        """Lift ``_execution/execution.yaml`` onto the campaign row.

        Called once the backend has produced that file — which is *after* campaign
        creation, so it cannot be folded into
        :meth:`create_campaign`.

        The typed columns are the fields compared across campaigns; ``execution_json``
        keeps the whole document so ``cluster_info`` / ``env`` / ``run_as_user`` stay
        reachable. Note ``execution_time`` in the YAML is a *start timestamp*, not a
        duration (``datetime.now()`` at execution start), hence the honest column name
        ``execution_started_at``; the elapsed wall clock is ``elapsed_s``.
        """
        if not execution:
            return
        # `dirty` stays None when the YAML has no such key -- a campaign recorded before the
        # field existed did not have a clean tree, it had an unknown one, and storing 0 would
        # assert something nobody checked.
        dirty = execution.get("robovast_dirty")
        self._conn.execute(
            "UPDATE campaign SET robovast_version = ?, execution_type = ?, image = ?, "
            "image_revision = ?, execution_started_at = ?, execution_json = ?, "
            "robovast_revision = ?, robovast_revision_source = ?, robovast_dirty = ? "
            "WHERE id = ?",
            (execution.get("robovast_version"), execution.get("execution_type"),
             execution.get("image"), execution.get("image_revision"),
             execution.get("execution_time"),
             json.dumps(execution, default=str),
             execution.get("robovast_revision"),
             execution.get("robovast_revision_source"),
             None if dirty is None else int(bool(dirty)),
             campaign_id),
        )
        self._conn.commit()

    #: The ``container_failure`` columns a record supplies, in insert order.
    _CONTAINER_FAILURE_COLUMNS = (
        "detected_at", "batch", "job_name", "job_dir", "runs_json", "pod_name",
        "node_label", "container", "role", "image", "image_id", "restart_count", "reason",
        "exit_code", "signal", "signal_name", "message", "started_at", "finished_at",
        "pod_phase", "cpu_limit", "memory_limit", "log_status", "log_lines", "log_tail",
    )

    def record_container_failures(self, campaign_id: int, records) -> None:
        """Record what containers died of, from ``_execution/container_failures.json``.

        Idempotent on ``(job_name, container, detected_at)``: the file is the durable
        record and this table is an index into it, so re-ingesting a campaign -- which
        :mod:`campaign_index` does whenever a store is rebuilt from disk -- must not
        multiply its incidents.

        ``runs`` arrives as a list and is stored as JSON so one row can name every run the
        job was carrying, which is the honest grain: they shared the container that died.
        """
        for record in records or ():
            row = dict(record)
            row["runs_json"] = json.dumps(row.get("runs") or [])
            existing = self._conn.execute(
                "SELECT 1 FROM container_failure WHERE campaign_id = ? AND job_name IS ? "
                "AND container IS ? AND detected_at IS ?",
                (campaign_id, row.get("job_name"), row.get("container"),
                 row.get("detected_at"))).fetchone()
            if existing:
                continue
            columns = ("campaign_id",) + self._CONTAINER_FAILURE_COLUMNS
            values = (campaign_id,) + tuple(row.get(c) for c
                                            in self._CONTAINER_FAILURE_COLUMNS)
            self._conn.execute(
                f"INSERT INTO container_failure ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})", values)
        self._conn.commit()

    def record_elapsed(self, campaign_id: int, elapsed_s: float) -> None:
        """Record the campaign's wall-clock duration.

        Batch mode has no ``record_outcome`` (there is no search criterion that stopped
        it), so without this its ``elapsed_s`` stayed NULL and "how long did this
        campaign take" was unanswerable from the store for every batch campaign.
        """
        self._conn.execute("UPDATE campaign SET elapsed_s = ? WHERE id = ?",
                           (elapsed_s, campaign_id))
        self._conn.commit()

    def save_strategy_state(self, campaign_id: int, state: bytes) -> None:
        self._conn.execute(
            "UPDATE campaign SET strategy_state = ? WHERE id = ?", (state, campaign_id)
        )
        self._conn.commit()

    def load_strategy_state(self, campaign_id: int) -> Optional[bytes]:
        row = self._conn.execute(
            "SELECT strategy_state FROM campaign WHERE id = ?", (campaign_id,)
        ).fetchone()
        return row["strategy_state"] if row else None

    # -- read helpers (used by the results GUI / readers) --------------------

    def list_campaigns(self) -> list[sqlite3.Row]:
        """All campaigns in this store, newest first."""
        return list(self._conn.execute(
            "SELECT * FROM campaign ORDER BY created_at DESC"
        ).fetchall())

    def batches(self, campaign_id: int) -> list[sqlite3.Row]:
        """Batches of a campaign, in execution order (idx ascending)."""
        return list(self._conn.execute(
            "SELECT * FROM batch WHERE campaign_id = ? ORDER BY idx", (campaign_id,)
        ).fetchall())

    def units(self, batch_id: int) -> list[sqlite3.Row]:
        """Units (param sets / configs) of a batch, in insertion order."""
        return list(self._conn.execute(
            "SELECT * FROM unit WHERE batch_id = ? ORDER BY id", (batch_id,)
        ).fetchall())

    def runs(self, unit_id: int) -> list[sqlite3.Row]:
        """Per-run outcome rows of a unit, in run-index order."""
        return list(self._conn.execute(
            "SELECT * FROM run WHERE unit_id = ? ORDER BY run_id", (unit_id,)
        ).fetchall())

    def run_counts(self, campaign_id: int) -> dict[str, int]:
        """Pass/fail tallies for a campaign, from one ``GROUP BY`` over ``run``.

        Returns ``num_runs`` (all rows), ``num_passed``, ``num_failed`` (status
        ``failed`` only), ``num_errors`` (status ``error``), ``num_killed`` (a job an
        operator stopped by hand) and ``num_invalid`` (a trial the runner threw away). An
        ``unknown`` run counts toward ``num_runs`` but none of the others, so the five may
        sum to < ``num_runs``.

        ``num_killed`` is reported apart from ``num_failed`` on purpose: a run somebody
        stopped says nothing about the system under test, and folding it into the failures
        would put a human intervention into the campaign's measured outcome.

        ``num_composition_failed`` counts *units* rather than runs (a search draw
        that could not be composed never produced one), so it is reported beside
        the run tallies rather than folded into them: ``num_runs`` keeps meaning
        "runs that happened".

        ``num_no_sample`` counts units too, but for the opposite reason: the cell DID
        run and its runs ARE in ``num_runs`` — nothing they produced was measurable, so
        the search recorded the cell and moved on instead of scoring a fabricated value
        or aborting. A campaign with a non-zero count here still has a valid objective;
        what it has lost is coverage of those cells, which is why the number is reported
        rather than absorbed.
        """
        rows = self._conn.execute(
            "SELECT r.status AS status, COUNT(*) AS n FROM run r "
            "JOIN unit u ON r.unit_id = u.id "
            "JOIN batch b ON u.batch_id = b.id "
            "WHERE b.campaign_id = ? GROUP BY r.status", (campaign_id,)
        ).fetchall()
        composition_failed = self._conn.execute(
            "SELECT COUNT(*) FROM unit u JOIN batch b ON u.batch_id = b.id "
            "WHERE b.campaign_id = ? AND u.status = 'composition_failed'",
            (campaign_id,)).fetchone()[0]
        no_sample = self._conn.execute(
            "SELECT COUNT(*) FROM unit u JOIN batch b ON u.batch_id = b.id "
            "WHERE b.campaign_id = ? AND u.status = 'no_sample'",
            (campaign_id,)).fetchone()[0]
        return _run_tallies({row["status"]: row["n"] for row in rows},
                            composition_failed, no_sample)


def read_campaign_mode(campaign_dir: str | Path) -> Optional[str]:
    """Best-effort read of ``campaign.mode`` ('search'/'batch') from ``campaign.db``.

    Returns ``None`` when the store is absent or unreadable. A read-only helper for
    status reconstruction (see
    :func:`robovast.execution.status_recovery.reconstruct_status_from_disk`), so it
    never creates or migrates the store — it opens it read-only or gives up.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT mode FROM campaign LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def read_search_ended(campaign_dir: str | Path) -> Optional[bool]:
    """Whether the search in ``campaign.db`` recorded its ending, read-only and best-effort.

    ``campaign.stop_kind`` is written once, when the search ends however it ends, so a
    search row without one is a search that was still running. ``None`` when there is no
    search to ask: no store, an unreadable one, or a batch campaign.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT mode, stop_kind FROM campaign LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] != "search":
        return None
    return row[1] is not None


def read_campaign_created_at(campaign_dir: str | Path) -> Optional[str]:
    """Best-effort read of the campaign's start time as an ISO-8601 UTC string.

    Reads ``campaign.created_at`` — recorded when the campaign begins, in both modes
    (see :meth:`CampaignStore.create_campaign`). Opened **read-only**, like the other
    readers here, so listing never migrates or locks a store a running campaign is
    still writing.

    Returns ``None`` when the store is absent, unreadable, or the column is NULL: a
    genuinely unknown start time, not a swallowed error. Callers order such campaigns
    last rather than substituting a directory mtime — a guessed start time would be
    indistinguishable from a recorded one.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            row = conn.execute(
                "SELECT created_at FROM campaign ORDER BY created_at LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if not row or row[0] is None:
        return None
    return datetime.fromtimestamp(row[0], tz=timezone.utc).isoformat()


def read_campaign_description(campaign_dir: str | Path) -> Optional[str]:
    """Best-effort read of the campaign's free-text description from ``campaign.db``.

    Opened **read-only**, like the other readers here, so listing never migrates or
    locks a store a running campaign is still writing — which also means a store
    written before the ``description`` column existed (schema < 3) is *not* migrated
    on read: the ``sqlite3.Error`` for the unknown column is caught and reported as
    "no description", the same as a campaign launched without one.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT description FROM campaign LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def read_campaign_created_by(campaign_dir: str | Path) -> Optional[str]:
    """Best-effort read of who *said* they launched the campaign, or ``None``.

    Read-only, like its neighbours, so listing never migrates or locks a store a running
    campaign is still writing. A store written before this column existed (schema < 5)
    therefore reports ``None`` — the same answer as a campaign launched without a name,
    which is correct: neither knows who ran it.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT created_by FROM campaign LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def read_campaign_origin(campaign_dir: str | Path):
    """Best-effort read of where the campaign's configuration came from, or ``None``.

    Returns a :class:`robovast.service.interface.CampaignOrigin`. ``None`` means the origin
    is **not recorded** -- a store written before schema 7, or one whose columns are all
    empty -- which is deliberately the same answer either way: neither knows where the
    campaign came from, and there is nothing to show for it.

    Only the columns the store actually has are selected, so a store written before a later
    origin column existed still reports everything it does know, and the field that column
    carries keeps its "not recorded" default. Selecting all of them would cost such a store
    its whole origin over one column nobody could have written.

    Read-only, like its neighbours, so listing never migrates or locks a store a running
    campaign is still writing. That is also why a pre-7 store must not raise here: the
    ``sqlite3.Error`` for the unknown column is the expected path for an old campaign, not a
    failure.
    """
    from robovast.service.interface import CampaignOrigin
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            present = {r[1] for r in conn.execute("PRAGMA table_info(campaign)")}
            columns = [c for c in _ORIGIN_COLUMNS if c in present]
            if not columns:
                return None
            row = conn.execute(
                f"SELECT {', '.join(columns)} FROM campaign LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if not row or not any(row):
        return None
    recorded = {}
    for column, value in zip(columns, row):
        if value is None:
            continue
        field = _ORIGIN_COLUMNS[column]
        recorded[field] = json.loads(value) if field in _ORIGIN_JSON_FIELDS else value
    return CampaignOrigin(**recorded)


def read_run_counts(campaign_dir: str | Path) -> Optional[dict[str, int]]:
    """Best-effort read of per-run pass/fail tallies from ``campaign.db``.

    Aggregates the ``run`` table (each ``campaign.db`` holds one campaign). Read
    only — it never creates or migrates the store — so it is safe on the summary
    hot path. Returns ``None`` when the store is absent, pre-``run``-table (schema
    v1), or unreadable, letting the caller fall back to a disk walk; the returned
    keys match :meth:`CampaignStore.run_counts`.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM run GROUP BY status").fetchall()
            # Counts units, not runs: a search draw that could not be composed never
            # produced one. Reported beside the run tallies rather than inside them, so
            # ``num_runs`` keeps meaning "runs that happened" -- while the draw itself
            # stops being invisible in every summary that reads these counts. Its own
            # try: a store without a ``unit`` table still has usable run tallies, and
            # losing them to a missing column would be the worse failure.
            # ``no_sample`` is the same kind of unit-level fact: the cell ran, but nothing
            # it produced was measurable, so it has runs AND belongs beside these counts.
            try:
                composition_failed = conn.execute(
                    "SELECT COUNT(*) FROM unit WHERE status = 'composition_failed'"
                ).fetchone()[0]
                no_sample = conn.execute(
                    "SELECT COUNT(*) FROM unit WHERE status = 'no_sample'"
                ).fetchone()[0]
            except sqlite3.Error:
                composition_failed = 0
                no_sample = 0
    except sqlite3.Error:
        return None  # no ``run`` table (v1) or unreadable store
    return _run_tallies({r[0]: r[1] for r in rows}, composition_failed, no_sample)


def read_batch_objectives(campaign_dir: str | Path) -> Optional[dict]:
    """Best-effort read of a search's per-batch objective trajectory from ``campaign.db``.

    One row per batch, aggregated in SQLite: the wire cost tracks the number of *batches*,
    not the number of runs, which is what lets this answer a live campaign cheaply enough
    to sit behind a panel and an MCP field.

    Read-only and never migrating, exactly like :func:`read_run_counts`, so it is safe
    against a store the controller is writing right now — which is the point. A batch's
    objectives are committed per unit as the batch is evaluated, so this is readable the
    instant a round finishes rather than after postprocessing, and it is the only path to
    that data on the cluster (a SQL query there reads a snapshot from the object
    store, which the campaign publishes only once, at the end).

    **Per stage.** A search runs in one or more stages, each with its own objective, and
    ``unit.objective`` is the proposing stage's; so every batch names its stage, and
    ``best_so_far`` -- the one figure that depends on the objective's *direction* -- starts again
    with each stage, in that stage's direction. ``stages`` lists every stage of the file, those
    not run included, with how each ended and what it selected. A store from before stages were
    recorded reads as one stage, ``search``, over the whole space.

    ``status = 'evaluated'`` is required, not tidiness: a ``no_sample`` unit ran but
    produced nothing measurable and a ``composition_failed`` one never ran at all, and both
    carry empty objectives. Averaging them in would score cells that were never measured.
    A batch where every unit is one of those comes back with ``n_scored = 0`` and ``None``
    statistics — a gap, which a reader must not confuse with a batch that scored zero.

    ``complete`` is false for a batch still running or interrupted: its counts are what it
    has recorded so far, not what it ended with.

    Returns ``None`` when there is no store to read, and a dict with ``unavailable`` set
    when there is one but no trajectory in it:

    * ``batch_mode`` — not a search, so its single batch is not a trajectory;
    * ``no_store`` — the ``batch``/``unit`` tables predate this schema.

    A stage with several objectives has ``unit.objective`` NULL (see
    :meth:`CampaignStore.record_unit`) and says ``unavailable: multi_objective`` on its own
    entry; the values are in ``objectives_json``.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    empty = {"stages": [], "batches": []}
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT id, mode, config_json, stop_kind, stop_reason "
                               "FROM campaign LIMIT 1").fetchone()
            if row is None:
                return {**empty, "unavailable": "no_store"}
            if (row["mode"] or "") != "search":
                return {**empty, "unavailable": "batch_mode"}
            stages = _stage_rows(conn, row)
            batch_columns = {c[1] for c in conn.execute("PRAGMA table_info(batch)")}
            stage_of = "b.stage_id" if "stage_id" in batch_columns else "NULL"
            rows = conn.execute(
                # The 'evaluated' filter is a conditional AGGREGATE, not a join condition, and
                # the difference is the whole point of reporting two counts. In the join it also
                # removed the unmeasured units from `n_units`, so n_scored == n_units always and
                # the coverage loss this exists to surface could never be seen. Here `n_units`
                # is every cell the batch had and `n_scored` only the ones that yielded the
                # objective, so `7/8` reads as what it is: one cell that produced nothing. A
                # recalled cell is not one the batch had: an earlier batch measured it, and
                # counting it here would report a shortfall where nothing was lost.
                f"SELECT b.idx AS idx, {stage_of} AS stage_id, "
                "COUNT(CASE WHEN u.status IS NOT 'recalled' THEN u.id END) AS n_units, "
                "COUNT(CASE WHEN u.status = 'evaluated' THEN u.objective END) AS n_scored, "
                "MIN(CASE WHEN u.status = 'evaluated' THEN u.objective END) AS lo, "
                "MAX(CASE WHEN u.status = 'evaluated' THEN u.objective END) AS hi, "
                "AVG(CASE WHEN u.status = 'evaluated' THEN u.objective END) AS mean "
                "FROM batch b LEFT JOIN unit u ON u.batch_id = b.id "
                "GROUP BY b.idx ORDER BY b.idx").fetchall()
            complete = "batch.complete" if "complete" in batch_columns \
                else _BATCH_COMPLETE_BEFORE_15
            complete_by_idx = dict(conn.execute(
                f"SELECT batch.idx, {complete} FROM batch").fetchall())
    except sqlite3.Error:
        return {**empty, "unavailable": "no_store"}  # pre-batch/unit schema, or unreadable

    by_id = {st["_id"]: st for st in stages}
    only = stages[0] if len(stages) == 1 else None
    batches, best, current = [], None, None
    for r in rows:
        stage = by_id.get(r["stage_id"], only)
        if stage is not current:
            current, best = stage, None
        maximize = ((stage or {}).get("direction") or "maximize") != "minimize"
        scored = r["n_scored"] or 0
        if scored:
            reached = r["hi"] if maximize else r["lo"]
            best = reached if best is None else (
                max(best, reached) if maximize else min(best, reached))
        batches.append({
            "idx": r["idx"], "n_units": r["n_units"] or 0, "n_scored": scored,
            # Raw and direction-free. `best_so_far` carries the direction, and it carries
            # forward across a scoreless batch rather than resetting: the best found so far
            # is still the best found so far when a round measures nothing.
            "min": r["lo"] if scored else None,
            "max": r["hi"] if scored else None,
            "mean": r["mean"] if scored else None,
            "best_so_far": best,
            "complete": bool(complete_by_idx.get(r["idx"])),
            "stage": stage["name"] if stage else None,
        })
    for st in stages:
        del st["_id"]
    return {"stages": stages, "batches": batches, "unavailable": None}


def _outcome_of_stop(stop_kind: Optional[str]) -> str:
    """The outcome of the one stage of a search recorded before stages, from how it stopped."""
    if stop_kind is None:
        return "running"
    return stop_kind if stop_kind in ("stopped", "error", "unproductive") else "done"


def _stage_rows(conn, campaign) -> list[dict]:
    """The stages of *campaign* as a search history lists them, each with its row's ``_id``.

    A store without stage rows recorded its search as one stage over the whole space, and is
    read as that.
    """
    def _loads(text):
        return json.loads(text) if text else None

    try:
        rows = conn.execute("SELECT * FROM stage WHERE campaign_id = ? ORDER BY idx",
                            (campaign["id"],)).fetchall()
    except sqlite3.OperationalError:     # a store from before stages were recorded
        rows = []
    config = json.loads(campaign["config_json"] or "{}").get("search") or {}
    objectives = config.get("objectives") or []
    if not rows:
        single = objectives[0] if len(objectives) == 1 else None
        return [{"_id": None, "idx": 0, "name": "search",
                 "over": list(config.get("search_space") or {}),
                 "objective_name": single.get("name") if single else None,
                 "direction": (single.get("direction") or "maximize") if single else None,
                 # Ended as the campaign row says the search ended, by the rule the 16 -> 17
                 # step applies to the stage it writes for such a campaign.
                 "outcome": _outcome_of_stop(campaign["stop_kind"]),
                 "stop_kind": campaign["stop_kind"], "stop_reason": campaign["stop_reason"],
                 "answer": None, "region": None,
                 "unavailable": None if single else "multi_objective"}]
    by_name = {st.get("name"): st for st in config.get("stages") or []}
    out = []
    for r in rows:
        declared = (by_name.get(r["name"]) or {}).get("objectives") or objectives
        out.append({
            "_id": r["id"], "idx": r["idx"], "name": r["name"],
            "over": _loads(r["over_json"]) or [],
            "objective_name": r["objective"],
            "direction": r["direction"] or ("maximize" if r["objective"] else None),
            "outcome": r["outcome"], "stop_kind": r["stop_kind"],
            "stop_reason": r["stop_reason"], "answer": _loads(r["answer_json"]),
            "region": _loads(r["region_json"]),
            "unavailable": "multi_objective" if len(declared) > 1 else None})
    return out


#: The outcomes with which a stage ends the whole campaign, not only itself.
_CAMPAIGN_ENDING_OUTCOMES = ("condition", "stopped", "error", "unproductive")


def read_stage_end(campaign_dir: str | Path) -> Optional[dict]:
    """Where a search that ended before its last stage ended, or ``None``.

    ``{stage, idx, of, rule, reason, not_run}``: the stage that ended the campaign, its place in
    the line, the rule that ended it (``answer`` or ``region`` for a stage whose condition found
    nothing, else how it ended: ``stopped``, ``error``, ``unproductive``), the stage's own reason,
    and the stages after it that never ran. ``None`` unless a stage did not run: for a campaign
    that reached its last stage (a search without stages always has), one still running, a batch
    campaign, and a store without stages. Read-only and never migrating,
    like :func:`read_batch_objectives`, so every surface reads the one record.
    """
    db = Path(campaign_dir) / STORE_FILENAME
    if not db.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT idx, name, outcome, stop_reason, answer_json, region_json FROM stage "
                "WHERE campaign_id = (SELECT id FROM campaign LIMIT 1) ORDER BY idx").fetchall()
    except sqlite3.Error:
        return None
    ended = next((r for r in rows if r["outcome"] in _CAMPAIGN_ENDING_OUTCOMES), None)
    if ended is None:
        return None
    not_run = [r["name"] for r in rows if r["idx"] > ended["idx"] and r["outcome"] == "not_run"]
    if not not_run:
        # The last stage ended the search, so the line ran to its end: a stop, an error or an
        # unproductive end of the search itself, which its own stop reports. A search without
        # stages is that one stage, and never shows a stage end.
        return None
    if ended["outcome"] == "condition":
        region = json.loads(ended["region_json"]) if ended["region_json"] else {}
        rule = "region" if "failed" in region else "answer"
    else:
        rule = ended["outcome"]
    return {"stage": ended["name"], "idx": ended["idx"], "of": len(rows), "rule": rule,
            "reason": ended["stop_reason"], "not_run": not_run}
