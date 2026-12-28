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

"""Build a campaign's tables from its recordings, for the runs and tables asked for.

A table is built for a run the first time something names it, and kept: the manifest records
which runs each table is built for, from which source bytes and by which decoder, so a later
request builds only what is missing -- a run that has grown since, a table not yet asked for,
or anything a different decoder version, or another data contract, wrote.

Where recordings live, relative to the campaign directory:

* a run's scenario recording: ``<config>/<run>/rosbag2/`` (the last attempt, when a recorder
  that restarted left several ``rosbag2*`` directories);
* a run's simulator recording: ``<config>/<run>/roqsim_bag/``, the one mcap roqsim writes,
  beside the scenario recording or -- for a stepped run with no ROS at all -- instead of it,
  never reset while it records (:class:`~robovast_decode.decode.SimulatorReset`);
* a job's wall-time infrastructure recording: ``_jobs/.../job-N/logs/rosout_bag/``, the job
  found through ``_transient/job_links.yaml``, which is written before a job starts (the
  ``job`` symlink beside a run appears only once it ends). A job of one run gives its rows
  to it; a job that held several runs one after another gives each the rows of its own
  trial window (:mod:`robovast_decode.run_slices`).

A run's own ``*.csv`` and ``*.jsonl`` files are tables too, named after the file
(:mod:`robovast_decode.authored`).

Every table carries ``campaign_id``, ``config_name`` and ``run_id`` in its own rows, so a set of
parquet files is a table without anything else to join it to.

A table a live session (:mod:`robovast_decode.live`) is writing in parts for a run that is
still recording is left to that session while its ``live`` stamp is fresh; once the stamp is
stale the session is gone, and the table is built here whole, replacing its parts. A derived
table a watcher rebuilds whole as the run goes carries the same stamp and is left alike.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import yaml

from . import ground_truth, run_slices
from .authored import RaggedFile, read_rows, run_files, to_arrow, with_yaw
from .decode import (SIDECAR_NAME, BagReport, channel_type, decode_bag, segments,
                     undecodable_tables)
from .derived import DERIVED, INPUTS, JobRun, derive_job
from .framing import (Channel, McapFormatError, McapTail, Message, has_footer,
                      summary_channels)
from .ground_truth import GROUND_TRUTH
from .handlers import HandlerError, Videos
from .layout import YAML_LOADER, job_links, run_dirs, runs_of_jobs
from .recording_topics import (UNREADABLE, BagClock, bridge_topics, decode_recording,
                               promised_topics)
from .registry import INFRA_BAG, ROQSIM_BAG, ROQSIM_TOPICS, SCENARIO_BAG, narrow, plan_for
from .tables import (CLEARED, FileCatalog, TableBuffer, fixed, live_owned, read_manifest,
                     record_run_absent, record_run_table, run_lock, run_table_path, write_table,
                     written_here)

#: The report of what a recording holds, as a table of its own.
RECORDING_TABLE = "_recording"

#: Tables written for the whole campaign by its campaign-end pass rather than built per run
#: here: the health checks' verdicts and the record of how each table was made.
CAMPAIGN_TABLES = frozenset({"run_health", "postprocessing_steps"})

#: Tables built from a campaign's records rather than read from a file of that name: a run's
#: data file claiming one is refused, since its rows and the built ones would be one table.
DERIVED_TABLES = frozenset({RECORDING_TABLE, "runs", GROUND_TRUTH, *CAMPAIGN_TABLES, *DERIVED})
RECORDING_FIELDS = ["recording", "topic", "type", "messages", "bytes", "table", "reason"]

_ATTEMPT = re.compile(r"^rosbag2(?:_\d{4}_\d{2}_\d{2}-\d{2}_\d{2}_\d{2})?$")

#: The file a closed rosbag2 recording has and an open one has not.
BAG_METADATA = "metadata.yaml"


@dataclass
class Run:
    config_name: str
    run_id: int
    path: str
    job_dir: Optional[str]
    #: ``True`` when other runs link the same job: they ran one after another in its one
    #: process, and its records are cut to this run's share rather than given whole -- from
    #: its window's start up to :attr:`claim_end_epoch`, the start of the run after it.
    shared_job: bool = False
    claim_end_epoch: Optional[float] = None

    @property
    def key(self) -> str:
        return f"{self.config_name}/{self.run_id}"


@dataclass
class BuildReport:
    built: Dict[str, List[str]] = field(default_factory=dict)      # table -> run keys
    skipped: Dict[str, List[str]] = field(default_factory=dict)    # table -> run keys current
    failed: Dict[str, Dict[str, str]] = field(default_factory=dict)  # table -> run -> reason
    #: Tables built with the rows from before a topic stopped decoding: table -> run -> why.
    incomplete: Dict[str, Dict[str, str]] = field(default_factory=dict)
    unknown: List[str] = field(default_factory=list)
    #: What a derivation could not do without failing: a container that recorded nothing, a
    #: run with no clock map. Findings about the records, reported with the build.
    notes: List[str] = field(default_factory=list)


def find_runs(campaign_dir: str, keys: Optional[Iterable[str]] = None,
              config_name: Optional[str] = None, job_mates: bool = False) -> List[Run]:
    """Every run directory of *campaign_dir*: ``<config>/<numeric run>``, with its job.

    *keys* (``config/run``) or *config_name* selects runs, and then only their directories
    are looked at, with those of the runs that share a job with them: what a query over one
    run costs does not grow with the campaign. A key without a run directory is left out.
    Those job-mates are returned too with *job_mates*, and otherwise only looked at.

    A job linked by several runs held them one after another (``execution.runs_per_job``);
    each is marked :attr:`Run.shared_job`, so its derivation takes its own share of the
    job's records and nothing of its neighbours'.
    """
    if keys is not None and config_name is not None:
        raise ValueError("find_runs selects by keys or by config_name, not both")
    links = job_links(campaign_dir)

    def job_of(config: str, run_id: int) -> Optional[str]:
        target = links.get(f"{config}/{run_id}/job")
        if not target:
            return None
        return os.path.normpath(os.path.join(campaign_dir, config, str(run_id), target))

    wanted: Optional[set] = None
    if keys is None and config_name is None:
        pairs = run_dirs(campaign_dir)
    else:
        if config_name is not None:
            selected = run_dirs(campaign_dir, config_name)
        else:
            selected = []
            for key in keys:
                config, _, run = key.partition("/")
                if run.isdigit() and os.path.isdir(os.path.join(campaign_dir, config, run)):
                    selected.append((config, int(run)))
        wanted = {f"{config}/{run_id}" for config, run_id in selected}
        # A shared job's share is decided against every run linked to it: they come too.
        linking = runs_of_jobs(campaign_dir)
        neighbours = [pair for config, run_id in selected
                      for pair in linking.get(job_of(config, run_id), ())]
        pairs = sorted({pair for pair in selected + neighbours
                        if os.path.isdir(os.path.join(campaign_dir, pair[0], str(pair[1])))})
    runs = []
    for config, run_id in pairs:
        path = os.path.join(campaign_dir, config, str(run_id))
        job = job_of(config, run_id)
        runs.append(Run(config, run_id, path, job if job and os.path.isdir(job) else None))
    linked: Dict[str, int] = {}
    for run in runs:
        if run.job_dir:
            linked[run.job_dir] = linked.get(run.job_dir, 0) + 1
    starts: Dict[str, List[tuple]] = {}
    for run in runs:
        run.shared_job = bool(run.job_dir) and linked[run.job_dir] > 1
        if run.shared_job:
            start, _ = run_slices.read_window(run.path)
            if start is not None:
                starts.setdefault(run.job_dir, []).append((start, run))
    for in_order in starts.values():
        in_order.sort(key=lambda pair: pair[0])
        for (_, run), (next_start, _) in zip(in_order, in_order[1:]):
            run.claim_end_epoch = next_start
    if wanted is not None and not job_mates:
        return [run for run in runs if run.key in wanted]
    return runs


def scenario_recording(run: Run) -> Optional[str]:
    """The run's scenario recording: its last attempt, by start time, then by name."""
    attempts = [os.path.join(run.path, d) for d in os.listdir(run.path)
                if _ATTEMPT.match(d) and os.path.isdir(os.path.join(run.path, d))]
    if not attempts:
        return None

    def start(path):
        try:
            return (0, bag_information(path)["starting_time"]["nanoseconds_since_epoch"], path)
        except (KeyError, TypeError):
            return (1, 0, path)
    return sorted(attempts, key=start)[-1]


def bag_information(bag_dir: str) -> Optional[dict]:
    """The ``rosbag2_bagfile_information`` of a closed recording's ``metadata.yaml``; ``None``
    while it has none or it cannot be read.

    rosbag2 writes the file once, when it closes the bag, so its size and modification time
    name its content: a listing reads each recording's once per process, however often it is
    asked, and a rewritten file is read again. Treat the answer as read-only; it is shared.
    """
    meta = os.path.join(bag_dir, BAG_METADATA)
    try:
        stat = os.stat(meta)
    except OSError:
        return None
    return _read_bag_information(meta, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=4096)
def _read_bag_information(meta: str, mtime_ns: int, size: int) -> Optional[dict]:
    del mtime_ns, size                    # the cache key: a changed file is a new entry
    try:
        with open(meta, encoding="utf-8") as fh:
            info = yaml.load(fh, Loader=YAML_LOADER)["rosbag2_bagfile_information"]
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        return None
    return info if isinstance(info, dict) else None


def roqsim_recording(run: Run) -> Optional[str]:
    """The run's simulator recording, ``<run>/roqsim_bag/``, when it has one."""
    path = os.path.join(run.path, ROQSIM_BAG)
    return path if os.path.isdir(path) else None


def recording_closed(role: str, bag_dir: str) -> bool:
    """Whether the recorder closed the recording and it will not grow.

    rosbag2 writes ``metadata.yaml`` when it closes a bag; roqsim's writer ends its one mcap
    with the footer and the closing magic, so the file's tail says whether it finished.
    """
    if role in (ROQSIM_BAG, ROQSIM_TOPICS):
        files = segments(bag_dir)
        return bool(files) and all(has_footer(p) for p in files)
    return os.path.isfile(os.path.join(bag_dir, BAG_METADATA))


def recorded_topics(bag_dir: str) -> Dict[str, str]:
    """``{topic: type}`` of a recording, from its ``metadata.yaml`` or its channel records:
    a finished file's summary, else every record of it."""
    info = bag_information(bag_dir)
    if info is not None:
        try:
            return {t["topic_metadata"]["name"]: t["topic_metadata"]["type"]
                    for t in info.get("topics_with_message_count", [])}
        except (KeyError, TypeError):
            pass
    topics: Dict[str, str] = {}
    for path in segments(bag_dir):
        summary = summary_channels(path)
        if summary is not None:
            schemas, channels = summary
            for _, channel in sorted(channels.items()):
                topics.setdefault(channel.topic, channel_type(channel, schemas))
            continue
        tail = McapTail(path)
        try:
            for record in tail.read():
                if isinstance(record, Channel):
                    topics.setdefault(record.topic, channel_type(record, tail.schemas))
        except McapFormatError:
            # Damaged past here: its topics up to the damage are planned, and reading them
            # fails their tables by name (decode_bag).
            continue
    return topics


def topics_of(role: str, bag_dir: str, promised: Optional[Dict[str, str]] = None
              ) -> Dict[str, str]:
    """``{topic: type}`` a recording gives in *role*: its channels, or for
    :data:`~.registry.ROQSIM_TOPICS` the ROS 2 topics roqsim's recording keeps the bridge's
    messages of, and the *promised* ones (:func:`~.recording_topics.promised_topics`) the
    live bag left out to it: a recording that does not give one, or cannot be read, fails its
    table by name rather than leaving the run without it."""
    if role == ROQSIM_TOPICS:
        return {**(promised or {}), **bridge_topics(bag_dir)}
    return recorded_topics(bag_dir)


def run_clock(run: Run, roqsim_dir: str) -> Optional[BagClock]:
    """The clock of *run*'s scenario recording against the simulator's (:class:`BagClock`):
    the span the tables of the simulator's topics read from *roqsim_dir* are cut to, and the
    time base their rows are given on. ``None`` without a scenario recording; a
    :class:`HandlerError` while that recording is still open, its span not known yet."""
    live = scenario_recording(run)
    if live is None:
        return None
    return bag_clock(live, roqsim_dir)


def bag_clock(live_dir: str, roqsim_dir: str) -> BagClock:
    """The clock of the live bag at *live_dir* against the simulator's, whose recording is
    *roqsim_dir* (:class:`BagClock`); a :class:`HandlerError` while the bag is still open, its
    span not known yet."""
    info = bag_information(live_dir)
    if info is None:
        raise HandlerError(f"the run's bag {os.path.basename(os.path.normpath(live_dir))} is not "
                           f"closed (no {BAG_METADATA}), so the span the simulator's topics are "
                           "cut to is not known yet")
    return BagClock(info, pairs=lambda: recording_clock(roqsim_dir))


def recording_clock(roqsim_dir: str) -> list:
    """``[(wall, sim), ...]`` of roqsim's recording, from its ``clock`` channel."""
    pairs = []
    for path in segments(roqsim_dir):
        tail = McapTail(path)
        clock = None
        for record in tail.read():
            if isinstance(record, Channel) and record.topic == "clock":
                clock = record.id
            elif isinstance(record, Message) and record.channel_id == clock:
                doc = json.loads(record.data)
                pairs.append((float(doc["wall_ts"]), float(doc["sim_ts"])))
    return sorted(pairs)


def source_size(bag_dir: str) -> int:
    """What a recording's tables are current against: the bytes of its segments and of its
    definitions sidecar.

    The sidecar counts because it decides what decodes: one written, or rewritten, after a
    table was built can define a type the table was built without.
    """
    size = sum(os.path.getsize(p) for p in segments(bag_dir))
    sidecar = os.path.join(bag_dir, SIDECAR_NAME)
    return size + (os.path.getsize(sidecar) if os.path.isfile(sidecar) else 0)


def recordings_closed(run: Run) -> bool:
    """Whether every recording *run* has is closed (:func:`recording_closed`)."""
    return all(recording_closed(role, bag_dir) for role, bag_dir in _sources(run))


def _complete(run: Run, role: str, bag_dir: str) -> bool:
    """A run's table is final once the run wrote its verdict and the recorder closed the bag."""
    return (os.path.isfile(os.path.join(run.path, "test.xml"))
            and recording_closed(role, bag_dir))


def plugin_groups(config: Optional[dict]) -> Dict[str, list]:
    return {g["bag_dir"]: list(g.get("plugins") or []) for g in (config or {}).get("groups", [])}


def build(campaign_dir: str, tables: Optional[Iterable[str]] = None,
          runs: Optional[Iterable[str]] = None, config: Optional[dict] = None,
          force: bool = False) -> BuildReport:
    """Build *tables* (every one the recordings can give, for ``None``) for *runs*.

    *runs* are ``config/run`` keys (every run, for ``None``); *config* is the campaign's
    decoder configuration (``{"groups": [...]}``). A table already built for a run from the
    same source bytes by this decoder version is left alone unless *force*.

    Each run's entries are read and recorded through a
    :class:`~robovast_decode.tables.FileCatalog`, one segment committed per run.
    """
    campaign_dir = os.path.abspath(campaign_dir)
    catalog = FileCatalog(campaign_dir)
    campaign_id = os.path.basename(campaign_dir)
    wanted_runs = set(runs) if runs is not None else None
    derived_wanted = [t for t in DERIVED if tables is None or t in tables]
    truth = (ground_truth.source_of(config)
             if tables is None or GROUND_TRUTH in tables else None)
    wanted_tables = None
    # Tables built only because the ground truth reads them: not the caller's to be told of.
    truth_inputs: List[str] = []
    if tables is not None:
        # The derived tables are built after the recordings, from the job's inputs, and the
        # ground truth after them, from the pose table its source names.
        wanted_tables = [t for t in tables if t not in DERIVED and t != GROUND_TRUTH]
        if derived_wanted:
            wanted_tables += [t for t in INPUTS if t not in wanted_tables]
        if truth is not None:
            truth_inputs = [t for t in ground_truth.inputs(truth) if t not in wanted_tables]
            wanted_tables += truth_inputs
    groups = plugin_groups(config)
    report = BuildReport()
    selected = find_runs(campaign_dir, keys=wanted_runs)
    if wanted_runs is not None:
        missing = wanted_runs - {r.key for r in selected}
        if missing:
            raise KeyError(f"no such run in {campaign_id}: {', '.join(sorted(missing))}")

    known_tables: set = set()
    # Each run whole under its lock -- its recordings, its derived tables, its ground truth
    # -- and what it recorded committed before the lock is let go, so a second build of the
    # run finds it current.
    for run in selected:
        with run_lock(campaign_dir, run.key):
            catalog.focus(run.key)
            try:
                _build_run(campaign_dir, campaign_id, run, groups, wanted_tables, force,
                           report, known_tables, catalog)
                if derived_wanted:
                    _derive_run(campaign_dir, campaign_id, run, derived_wanted,
                                (config or {}).get("containers"), force, report, catalog)
                if truth is not None:
                    _build_ground_truth(campaign_dir, campaign_id, run, truth, force, report,
                                        catalog, demanded=tables is not None)
            finally:
                if not catalog.commit():
                    # Cleared under it: what it built is not there, and is not reported so.
                    for table, keys in list(report.built.items()):
                        if run.key in keys:
                            keys.remove(run.key)
                            report.failed.setdefault(table, {})[run.key] = CLEARED
                    report.built = {t: k for t, k in report.built.items() if k}
    if wanted_tables is not None:
        report.unknown = [t for t in wanted_tables
                          if t not in known_tables and t not in truth_inputs]
    return report


def _build_run(campaign_dir: str, campaign_id: str, run: Run, groups: Dict[str, list],
               wanted_tables: Optional[List[str]], force: bool, report: BuildReport,
               known_tables: set, catalog) -> None:
    """One run's tables from its recordings and its own files; the caller holds its lock."""
    sources = _sources(run)
    manifest = catalog.read()
    sizes = {os.path.relpath(b, campaign_dir): source_size(b) for _, b in sources}
    report_current = not force and _is_current(manifest, RECORDING_TABLE, run.key,
                                               sum(sizes.values()))
    recording_rows = TableBuffer(RECORDING_TABLE)
    run_bag_tables: set = set()
    run_key = run.key
    # {table: role} of what an earlier recording of the run already gives, so a later one
    # does not fill the same table.
    claimed: Dict[str, str] = {}
    # {table: role} of the tables an earlier recording fills from topics it holds: the
    # simulator's topics read from roqsim's recording fill only the others.
    held: Dict[str, str] = {}
    # {table: sources} of each bag table: the one recording it comes from, which is what
    # its entry is current against, rows or none.
    bag_sources: Dict[str, dict] = {}
    promised = promised_topics(campaign_dir, run.config_name)
    for role, bag_dir in sources:
        recorded = topics_of(role, bag_dir, promised)
        plan = plan_for(role, recorded, groups.get(role),
                        taken=held if role == ROQSIM_TOPICS else claimed)
        claimed.update({t: role for t in plan.tables})
        held.update(_held(role, plan, recorded))
        rel_bag = os.path.relpath(bag_dir, campaign_dir)
        # What the role's tables are current against: its recording, and for the simulator's
        # topics read from roqsim's recording also the live bag, whose span cuts them.
        role_sources = {rel_bag: sizes[rel_bag]}
        live = scenario_recording(run) if role == ROQSIM_TOPICS else None
        if live is not None:
            rel_live = os.path.relpath(live, campaign_dir)
            # With its metadata.yaml, which the recorder writes when it closes the bag: a table
            # failed while the bag was open is built again once it is closed.
            meta = os.path.join(live, BAG_METADATA)
            role_sources[rel_live] = (sizes.get(rel_live, source_size(live))
                                      + (os.path.getsize(meta) if os.path.isfile(meta) else 0))
        bag_sources.update({t: dict(role_sources) for t in plan.tables})
        known_tables.update(plan.tables)
        run_bag_tables.update(plan.tables)
        handlers, _unknown = narrow(plan, wanted_tables)
        for handler in handlers:
            if isinstance(handler, Videos):
                handler.output_dir = run.path
                handler.bag_name = os.path.basename(bag_dir)
        size = sum(role_sources.values())
        todo = []
        for handler in handlers:
            current = [t for t in handler.tables()
                       if not force and _is_current(manifest, t, run_key, size)]
            for table in current:
                report.skipped.setdefault(table, []).append(run_key)
            if len(current) < len(handler.tables()):
                todo.append(handler)
        # The recording report covers every topic, so a recording whose tables are all
        # current is still framed -- cheaply, nothing is deserialized -- when it is stale.
        if not (todo or not report_current):
            decoded = None
        elif role == ROQSIM_TOPICS:
            decoded = _decode_recording_topics(run, bag_dir, todo)
        else:
            decoded = decode_bag(bag_dir, todo)
        complete = _complete(run, role, bag_dir) and (
            live is None or recording_closed(SCENARIO_BAG, live))
        written = []
        types = {topic: stats.type for topic, stats in decoded.topics.items()} if decoded else {}
        for handler in todo:
            if handler in decoded.failed:
                for table in handler.tables():
                    if wanted_tables is None or table in wanted_tables:
                        report.failed.setdefault(table, {})[run_key] = decoded.failed[handler]
                continue
            partial = undecodable_tables([handler], decoded.undecodable, types)
            for table, buf in handler.buffers.items():
                if wanted_tables is not None and table not in wanted_tables:
                    continue
                arrow = with_yaw(buf.to_arrow(handler.orders.get(table), context={
                    "campaign_id": campaign_id, "config_name": run.config_name,
                    "run_id": run.run_id}))
                rel = run_table_path(campaign_dir, table, run.config_name, run.run_id)
                write_table(campaign_dir, rel, arrow)
                written.append((table, rel, arrow, partial.get(table)))
                if table in partial:
                    report.incomplete.setdefault(table, {})[run_key] = partial[table]
            # A table the topic gave no row for before it stopped decoding: absent, with why.
            for table, reason in partial.items():
                if table not in handler.buffers and (wanted_tables is None
                                                     or table in wanted_tables):
                    report.failed.setdefault(table, {})[run_key] = reason
        if decoded and not report_current:
            _recording_rows(recording_rows, role, decoded, plan)
        superseded = []
        with catalog.update() as fresh:
            for table, rel, arrow, reason in written:
                superseded += record_run_table(
                    fresh, table, run_key, files=[rel], rows=arrow.num_rows,
                    schema=arrow.schema,
                    sources=dict(role_sources),
                    complete=complete, reason=reason)
                report.built.setdefault(table, []).append(run_key)
        # The parts an abandoned live session left: named by no manifest now.
        catalog.discard(superseded)
    if not report_current and sources:
        _write_recording(campaign_dir, campaign_id, run, recording_rows, sizes, catalog)
        report.built.setdefault(RECORDING_TABLE, []).append(run.key)
    elif sources:
        report.skipped.setdefault(RECORDING_TABLE, []).append(run.key)
    file_tables = _build_files(campaign_dir, campaign_id, run, wanted_tables, force,
                               report, known_tables,
                               reserved=run_bag_tables | DERIVED_TABLES, catalog=catalog)
    # A whole build names no table, and what failed still replaces what an earlier build wrote.
    absent = (wanted_tables if wanted_tables is not None
              else [t for t, failed in report.failed.items() if run_key in failed])
    if absent:
        _record_absent(campaign_dir, run, absent, report, sizes, bag_sources,
                       known=run_bag_tables | file_tables | {RECORDING_TABLE},
                       catalog=catalog)


def _held(role: str, plan, recorded: Dict[str, str]) -> Dict[str, str]:
    """``{table: role}`` of the tables *plan* fills from topics its recording holds: a handler
    the campaign configured for a topic this recording lacks holds nothing, so the recording
    that has the topic fills its table."""
    return {table: role for topic, table in plan.topic_table.items() if topic in recorded}


def _decode_recording_topics(run: Run, bag_dir: str, handlers):
    """:func:`decode_recording` over *handlers*, on the scenario recording's clock."""
    try:
        if not recording_closed(ROQSIM_TOPICS, bag_dir):
            raise HandlerError(
                f"roqsim's recording of the run ({os.path.basename(bag_dir)}) was not closed "
                "(no footer: the run was stopped while it recorded, or it still runs), so the "
                "simulator topics its live bag left out to it cannot be read")
        clock = run_clock(run, bag_dir)
    except HandlerError as exc:
        report = BagReport(bag_dir)
        report.failed = {h: f"HandlerError: {exc}" for h in handlers}
        return report
    except UNREADABLE as exc:       # a wall-time live bag maps through the recording's clock
        report = BagReport(bag_dir)
        report.failed = {h: f"{os.path.basename(bag_dir)}/roqsim.mcap: {type(exc).__name__}: {exc}"
                         for h in handlers}
        return report
    return decode_recording(bag_dir, handlers, clock)


def _sources(run: Run) -> List[Tuple[str, str]]:
    """``[(role, bag_dir)]`` of the recordings *run*'s tables are built from, in the order
    they are planned: the scenario recording, the infrastructure recording of the job that
    ran it (when the job ran it alone), then the simulator's own recording, which fills only
    the tables the earlier ones do not."""
    sources = [(SCENARIO_BAG, scenario_recording(run))]
    # A job of several runs records its infrastructure bag once for all of them, so it is
    # no one run's: decoded under one run's key, its rosout would be every run's.
    if run.job_dir and not run.shared_job:
        infra = os.path.join(run.job_dir, INFRA_BAG)
        sources.append((INFRA_BAG, infra if os.path.isdir(infra) else None))
    sources.append((ROQSIM_BAG, roqsim_recording(run)))
    # The bridge's topics the scenario recording does not hold, from the same recording.
    sources.append((ROQSIM_TOPICS, roqsim_recording(run)))
    return [(role, bag_dir) for role, bag_dir in sources if bag_dir]


def derived_sources(campaign_dir: str, run: Run, manifest: dict) -> Dict[str, int]:
    """What a run's derived tables are built from, as ``{source: size or rows}``.

    A live derivation (:class:`~robovast_decode.live.Watcher`) records the same shape, so
    its finalised entry is what a build would have written and a later build leaves it.
    """
    sources: Dict[str, int] = {}
    paths = []
    job_dir = run.job_dir
    if job_dir and os.path.isdir(job_dir):
        paths += [os.path.join(job_dir, n) for n in os.listdir(job_dir)
                  if n.startswith(("resource_usage_", "system_usage_")) and n.endswith(".csv")]
        logs = os.path.join(job_dir, "logs")
        if os.path.isdir(logs):
            paths += [os.path.join(logs, n) for n in os.listdir(logs)
                      if run_slices.container_of(n) is not None and n.endswith(".log")]
    paths += [os.path.join(run.path, n) for n in os.listdir(run.path) if n == "test.xml"]
    for path in sorted(paths):
        sources[os.path.relpath(path, campaign_dir)] = os.path.getsize(path)
    # The run's input rows, whichever of its recordings gave them: a clock map from its
    # simulator's own recording is filed under the run's key as the job's /clock is.
    for table in INPUTS:
        entry = manifest.get("tables", {}).get(table, {}).get("runs", {}).get(run.key) or {}
        sources[f"table:{table}"] = entry.get("rows", 0)
    return sources


def _derive_run(campaign_dir: str, campaign_id: str, run: Run, tables: List[str],
                containers, force: bool, report: BuildReport, catalog) -> None:
    """One run's derived tables, from its job's records; the caller holds its lock."""
    manifest = catalog.read()
    sources = derived_sources(campaign_dir, run, manifest)
    entries = {t: manifest.get("tables", {}).get(t, {}).get("runs", {}) for t in tables}
    # Current: the same sources by this decoder, or a live derivation's whose stamp is
    # fresh (a watcher rebuilds it whole as the run goes and finalises it); one whose
    # stamp went stale is the abandoned watcher's, whatever it was built from.
    if not force and all(_entry_current(entries[t].get(run.key), sources) for t in tables):
        for table in tables:
            report.skipped.setdefault(table, []).append(run.key)
        return
    derivation = derive_job(campaign_dir, campaign_id, run.job_dir,
                            JobRun(run.key, run.config_name, run.run_id, run.path,
                                   shared=run.shared_job,
                                   claim_end_epoch=run.claim_end_epoch),
                            tables, manifest, containers)
    report.notes.extend(derivation.notes)
    # Final once nothing it reads is still being written: the job's logs and its wall-time
    # recording go on after the verdict, through the containers' shutdown.
    complete = (os.path.isfile(os.path.join(run.path, "test.xml"))
                and recordings_closed(run))
    written = []
    for table in tables:
        rows = derivation.tables.get(table)
        if rows is None:
            continue
        rel = run_table_path(campaign_dir, table, run.config_name, run.run_id)
        write_table(campaign_dir, rel, rows)
        written.append((table, rel, rows))
    with catalog.update() as fresh:
        done = set()
        for table, rel, rows in written:
            catalog.discard(record_run_table(
                fresh, table, run.key, files=[rel], rows=rows.num_rows, schema=rows.schema,
                sources=sources, complete=complete))
            report.built.setdefault(table, []).append(run.key)
            done.add(table)
        for table in tables:
            if table not in done:
                # A run with no verdict line has no scenario_timestamps row: a table
                # it has, and that came out empty.
                catalog.discard(record_run_absent(fresh, table, run.key, sources=sources,
                                                  complete=complete, known=True))


def _build_ground_truth(campaign_dir: str, campaign_id: str, run: Run, source: dict,
                        force: bool, report: BuildReport, catalog, demanded: bool) -> None:
    """One run's ``ground_truth_poses`` from the table *source* names; the caller holds its
    lock. Current against its inputs' entries, and final once they are.

    Unless *demanded*, a run whose records do not give the source table has none, as
    :func:`available_tables` lists it.
    """
    manifest = catalog.read()
    runs = {t: manifest.get("tables", {}).get(t, {}).get("runs", {}).get(run.key) or {}
            for t in ground_truth.inputs(source)}
    if not demanded and not runs[source["table"]]:
        return
    sources = {f"table:{t}": entry.get("rows", 0) for t, entry in runs.items()}
    # The source itself, so an entry built from another source is not current.
    sources[_source_key(source)] = 0
    entry = manifest.get("tables", {}).get(GROUND_TRUTH, {}).get("runs", {}).get(run.key)
    if not force and _entry_current(entry, sources) and entry.get("complete"):
        report.skipped.setdefault(GROUND_TRUTH, []).append(run.key)
        return
    complete = all(e.get("complete") for e in runs.values())
    rows, reason = ground_truth.derive(
        campaign_dir, manifest, run.key, source,
        {"campaign_id": campaign_id, "config_name": run.config_name, "run_id": run.run_id})
    if rows is not None:
        rel = run_table_path(campaign_dir, GROUND_TRUTH, run.config_name, run.run_id)
        write_table(campaign_dir, rel, rows)
    with catalog.update() as fresh:
        if rows is not None:
            catalog.discard(record_run_table(
                fresh, GROUND_TRUTH, run.key, files=[rel], rows=rows.num_rows,
                schema=rows.schema, sources=sources, complete=complete))
            report.built.setdefault(GROUND_TRUTH, []).append(run.key)
        else:
            catalog.discard(record_run_absent(
                fresh, GROUND_TRUTH, run.key, sources=sources, complete=complete,
                reason=reason, known=True))
            report.failed.setdefault(GROUND_TRUTH, {})[run.key] = reason


def _build_files(campaign_dir: str, campaign_id: str, run: Run, wanted_tables, force: bool,
                 report: BuildReport, known_tables: set, reserved, catalog) -> set:
    """The run's own ``*.csv``/``*.jsonl`` files as tables (:mod:`robovast_decode.authored`);
    the tables its files are, built or refused."""
    files = run_files(run.path, reserved=reserved)
    for table, reason in files.refused.items():
        known_tables.add(table)
        if wanted_tables is None or table in wanted_tables:
            report.failed.setdefault(table, {})[run.key] = reason
    manifest = catalog.read()
    columns = {"campaign_id": campaign_id, "config_name": run.config_name,
               "run_id": run.run_id}
    complete = os.path.isfile(os.path.join(run.path, "test.xml"))
    written = []
    for table, path in files.tables.items():
        known_tables.add(table)
        if wanted_tables is not None and table not in wanted_tables:
            continue
        size = os.path.getsize(path)
        if not force and _is_current(manifest, table, run.key, size):
            report.skipped.setdefault(table, []).append(run.key)
            continue
        try:
            rows = read_rows(path, table)
        except (RaggedFile, OSError, ValueError) as exc:
            report.failed.setdefault(table, {})[run.key] = (
                f"{os.path.relpath(path, run.path)}: {exc}")
            continue
        if not rows:
            continue
        arrow = to_arrow(rows, context=columns)
        rel = run_table_path(campaign_dir, table, run.config_name, run.run_id)
        write_table(campaign_dir, rel, arrow)
        written.append((table, rel, arrow, os.path.relpath(path, campaign_dir), size))
    if written:
        with catalog.update() as fresh:
            for table, rel, arrow, source, size in written:
                catalog.discard(record_run_table(
                    fresh, table, run.key, files=[rel], rows=arrow.num_rows,
                    schema=arrow.schema, sources={source: size}, complete=complete))
                report.built.setdefault(table, []).append(run.key)
    return set(files.tables) | set(files.refused)


def _record_absent(campaign_dir: str, run: Run, wanted_tables, report: BuildReport,
                   sizes: dict, bag_sources: Dict[str, dict], known: set, catalog) -> None:
    """Enter the asked-for tables *run* has no rows for, and why where a build failed.

    A bag table's entry records the one recording it comes from (*bag_sources*), as an entry
    with rows does, so the next build finds it current; any other records every recording
    of the run (*sizes*). *known* are the tables the run's records can give at all: a table
    outside it is one this run never had, which is a different answer from one it had and
    came out empty.
    """
    have = {t for t, keys in report.built.items() if run.key in keys}
    have |= {t for t, keys in report.skipped.items() if run.key in keys}
    missing = [t for t in wanted_tables if t not in have]
    if not missing:
        return
    # A recording still open can yet give a table it has no row for now.
    complete = (os.path.isfile(os.path.join(run.path, "test.xml"))
                and recordings_closed(run))
    with catalog.update() as manifest:
        for table in missing:
            reason = report.failed.get(table, {}).get(run.key)
            catalog.discard(record_run_absent(
                manifest, table, run.key, sources=bag_sources.get(table, sizes),
                complete=complete, reason=reason, known=table in known))


def _is_current(manifest: dict, table: str, run_key: str, size: int) -> bool:
    """Whether the entry needs no build: same bytes by this decoder under this contract, or
    a live session's."""
    entry = manifest.get("tables", {}).get(table, {}).get("runs", {}).get(run_key)
    if not written_here(entry):
        return False
    if entry.get("live") is not None:
        return live_owned(entry)
    if not entry.get("files") and entry.get("known") is False:
        return False                # an entry of no file, whatever its sources' bytes come to
    return sum(entry.get("sources", {}).values()) == size


class FilesOfRuns:
    """The tables the files below each run's directory claim, looked at once per run: what one
    pass over a campaign's entries hands to :func:`settled`."""

    def __init__(self, campaign_dir: str):
        self._campaign_dir = campaign_dir
        self._tables: Dict[str, set] = {}

    def __call__(self, run_key: str) -> set:
        if run_key not in self._tables:
            files = run_files(os.path.join(self._campaign_dir, run_key))
            self._tables[run_key] = set(files.tables) | set(files.refused)
        return self._tables[run_key]


def settled(campaign_dir: str, table: str, entry: Optional[dict],
            manifest: Optional[dict] = None, run_key: Optional[str] = None, *,
            config: Optional[dict] = None,
            files: Optional[Callable[[str], set]] = None) -> bool:
    """Whether a reader may take *entry* as it is, without asking for a build.

    It may when this decoder wrote it under this contract and it is final (``complete``), or a
    live session's whose stamp is fresh. A final entry that carries a reason, and the
    recording report, are measured against their sources once more: the run's container
    writes the definitions sidecar after its verdict, so a sidecar can come after the entry
    was final and decode what it could not. A source that is a file is measured on disk; one
    that is another of the run's tables (``table:<name>``), as a derived table's are, against
    the rows *manifest* holds for *run_key* -- so a run that cannot give a derived table is
    told so once, not built again at every read; the derivation's own configuration
    (``source:...``) is measured against *config*, the decoder's.

    An entry that says the run never had the table holds as long as no file of the run gives
    it (*files*, the run's :class:`FilesOfRuns`): a postprocessing step writes such a file
    after the run's tables were first built.
    """
    if not written_here(entry):
        return False
    if not entry.get("complete"):
        return live_owned(entry)
    if run_key is not None and not entry.get("files") and entry.get("known") is False:
        return table not in (files or FilesOfRuns(campaign_dir))(run_key)
    if not (entry.get("reason") or table == RECORDING_TABLE):
        return True
    for rel, size in entry.get("sources", {}).items():
        if rel.startswith("source:"):
            if rel != _source_key(ground_truth.source_of(config)):
                return False
            continue
        if rel.startswith("table:"):
            if manifest is None or run_key is None:
                return False
            held = (manifest.get("tables", {}).get(rel[len("table:"):], {}).get("runs", {})
                    .get(run_key) or {})
            if held.get("rows", 0) != size:
                return False
            continue
        path = os.path.join(campaign_dir, rel)
        now = (source_size(path) if os.path.isdir(path)
               else os.path.getsize(path) if os.path.isfile(path) else None)
        if now != size:
            return False
    return True


def _source_key(source: dict) -> str:
    """The key of a ground truth entry's sources that names the *source* it was derived by."""
    return "source:" + json.dumps(source, sort_keys=True)


def _entry_current(entry: Optional[dict], sources: dict) -> bool:
    """Whether a derived entry needs no build: the same *sources* by this decoder under this
    contract, or a watcher's whose stamp is fresh."""
    if not written_here(entry):
        return False
    if entry.get("live") is not None:
        return live_owned(entry)
    return entry.get("sources") == sources


def _recording_rows(buf: TableBuffer, role: str, decoded, plan) -> None:
    for topic, stats in sorted(decoded.topics.items()):
        table = plan.topic_table.get(topic)
        reason = stats.undecodable or plan.untabulated.get(topic)
        buf.add({"recording": role, "topic": topic, "type": stats.type,
                 "messages": stats.messages, "bytes": stats.bytes,
                 "table": None if reason else table, "reason": reason})


def _write_recording(campaign_dir: str, campaign_id: str, run: Run, buf: TableBuffer,
                     sizes: dict, catalog) -> None:
    arrow = buf.to_arrow(fixed(RECORDING_FIELDS),
                         context={"campaign_id": campaign_id, "config_name": run.config_name,
                                  "run_id": run.run_id})
    rel = run_table_path(campaign_dir, RECORDING_TABLE, run.config_name, run.run_id)
    write_table(campaign_dir, rel, arrow)
    with catalog.update() as manifest:
        catalog.discard(record_run_table(
            manifest, RECORDING_TABLE, run.key, files=[rel], rows=arrow.num_rows,
            schema=arrow.schema, sources=sizes, complete=True))


def _bag_tables(campaign_dir: str, run: Run, groups: Dict[str, list]) -> set:
    """The tables *run*'s recordings give."""
    tables = set()
    held: Dict[str, str] = {}
    promised = promised_topics(campaign_dir, run.config_name)
    for role, bag_dir in _sources(run):
        recorded = topics_of(role, bag_dir, promised)
        plan = plan_for(role, recorded, groups.get(role),
                        taken=held if role == ROQSIM_TOPICS else None)
        held.update(_held(role, plan, recorded))
        tables.update(plan.tables)
    return tables


def recorded_tables(campaign_dir: str, config: Optional[dict] = None,
                    runs: Optional[Iterable[str]] = None) -> Dict[str, set]:
    """``{table: {run key}}`` of the tables the runs' recordings give, building nothing: a
    file of that name in a run's directory is not read as the run's table."""
    groups = plugin_groups(config)
    keys: Dict[str, set] = {}
    for run in find_runs(os.path.abspath(campaign_dir),
                         keys=list(runs) if runs is not None else None):
        for table in _bag_tables(campaign_dir, run, groups):
            keys.setdefault(table, set()).add(run.key)
    return keys


def _tables_of_runs(campaign_dir: str, config: Optional[dict],
                    runs: Optional[List[str]]) -> Dict[str, set]:
    """``{table: {run key}}`` of the tables each run's records can give, building nothing."""
    groups = plugin_groups(config)
    truth = ground_truth.source_of(config)
    keys: Dict[str, set] = {}
    for run in find_runs(campaign_dir, keys=runs):
        bag_tables = _bag_tables(campaign_dir, run, groups)
        for table in bag_tables:
            keys.setdefault(table, set()).add(run.key)
        for table in run_files(run.path, reserved=bag_tables | DERIVED_TABLES).tables:
            keys.setdefault(table, set()).add(run.key)
        for table in DERIVED:
            keys.setdefault(table, set()).add(run.key)
        if run.key in keys.get(truth["table"], ()):
            keys.setdefault(GROUND_TRUTH, set()).add(run.key)
    return keys


def unsettled(campaign_dir: str, runs: Iterable[str], tables: Optional[Iterable[str]] = None,
              config: Optional[dict] = None) -> List[str]:
    """The runs among *runs* (``config/run`` keys) that some of *tables* is not settled for
    (:func:`settled`) -- every table the run's records can give, for ``None``: what a build of
    those runs would do something for. Costs what those runs cost."""
    campaign_dir = os.path.abspath(campaign_dir)
    runs = sorted(set(runs))
    manifest = read_manifest(campaign_dir, keys=runs)
    if tables is None:
        wanted = {key: set() for key in runs}
        for table, keys in _tables_of_runs(campaign_dir, config, runs).items():
            for key in keys:
                wanted[key].add(table)
    else:
        names = set(tables) - CAMPAIGN_TABLES
        wanted = {key: names for key in runs}
    out = []
    files = FilesOfRuns(campaign_dir)
    for key in runs:
        for table in sorted(wanted[key]):
            entry = manifest.get("tables", {}).get(table, {}).get("runs", {}).get(key)
            if not settled(campaign_dir, table, entry, manifest, key, config=config, files=files):
                out.append(key)
                break
    return out


def available_tables(campaign_dir: str, config: Optional[dict] = None,
                     runs: Optional[Iterable[str]] = None) -> Dict[str, dict]:
    """``{table: {"runs": n, "built": n, "failed": {run: reason}}}`` without building anything.

    ``runs`` counts the runs whose records can yield the table, ``built`` those it is built
    for. ``failed`` names the runs it has no rows for and why, and those whose rows stop
    where a topic stopped decoding -- built, and incomplete. *runs* limits all three to those
    ``config/run`` keys.
    """
    campaign_dir = os.path.abspath(campaign_dir)
    runs = list(runs) if runs is not None else None
    manifest = read_manifest(campaign_dir, keys=runs)
    keys = _tables_of_runs(campaign_dir, config, runs)
    out: Dict[str, dict] = {}
    for table, table_keys in keys.items():
        entries = manifest.get("tables", {}).get(table, {}).get("runs", {})
        # An entry of another decoder or contract is neither: the next build replaces it.
        current = {k: entries[k] for k in table_keys if written_here(entries.get(k))}
        built = [k for k, e in current.items() if e.get("files") or not e.get("reason")]
        failed = {k: e["reason"] for k, e in current.items() if e.get("reason")}
        out[table] = {"runs": len(table_keys), "built": len(built), "failed": failed}
    return out


__all__ = ["BAG_METADATA", "BuildReport", "CAMPAIGN_TABLES", "DERIVED_TABLES", "FilesOfRuns",
           "RECORDING_TABLE",
           "Run", "available_tables", "bag_clock", "bag_information", "build",
           "derived_sources", "find_runs", "recorded_tables", "recorded_topics",
           "recording_clock",
           "recording_closed", "run_clock", "topics_of",
           "recordings_closed",
           "roqsim_recording", "scenario_recording", "settled", "source_size", "unsettled"]
