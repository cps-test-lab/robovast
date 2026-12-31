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

"""A campaign's export: its tables as files, its records and its recordings, in one tarball.

An export is built for one request (:class:`~robovast.service.interface.ExportRequest`) under
the campaign's ``.cache/exports/<export_id>/``: rebuildable, disposable, and counted and
cleared with the table cache. What it holds is decided by the request:

* **tables** -- the campaign's logical tables, one file per table, written by DuckDB from the
  same views a query reads (``COPY (SELECT * FROM <table>) TO ...``) after the engine built
  them for every run. ``runs`` is always written. Parquet is the tables as they are; CSV is
  the same rows as text.
* **bags** -- each run's ``rosbag2/`` and ``roqsim_bag/`` and each job's ``logs/rosout_bag/``.
  ``live`` copies them as recorded. ``mcap`` ships each run's *whole* bag: where a run's
  ``recording.config`` says its live bag left out topics the simulator's recording gives, that
  part is written from the recording by the service's bag writer -- in the run's own simulator
  image, on the cluster (``ServiceBase._bag_writer``) -- and merged with the live bag
  (:func:`robovast_decode.merge.merge_bags`); the status's ``bags`` follows it run by run, and a
  run that cannot be written ships its live bag and is named. ``sqlite3`` is ``mcap`` with
  every rosbag2 bag rewritten in rosbag2's sqlite3
  storage from the mcap records: the raw CDR bytes are written through
  ``rosbags``, with each topic's definition taken from the recording, its sidecar or the
  distro's types. A channel whose definition none of the three carry is refused, naming the
  topic and the type, rather than left out. roqsim's recording is not a rosbag2 and is
  copied as it is.
* **records** -- everything the archive carries except the recordings and ``.cache``:
  ``campaign.db``, ``_config/``, ``_execution/``, ``_transient/``, the metadata documents and
  every run's own files.

The tarball holds ``export.json`` (the request, the decoder version, the row count and file
of every table, the campaign id and when it was made), ``tables/`` and the campaign tree
under ``<campaign_id>/``. The same ``export.json`` is left beside the tarball, and is how a
status read after a service restart still answers; a failed export leaves ``error.json``
instead. The export builds on a thread of its own, so several exports of one campaign may
build at once, and while any does the campaign's tables are in use.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import shutil
import tarfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional

from robovast.common.query_limits import query_limits
from robovast.results_processing.campaign_tables import exports_root
from robovast.service.interface import ExportBags, ExportRef, ExportRequest, ExportStatus, Routes

logger = logging.getLogger(__name__)

#: Written when an export starts: the request and when. Its presence without either file
#: below is an export that was building when the service stopped.
REQUEST_FILE = "request.json"
#: Written when an export is done: what it holds. Also the tarball's first member.
EXPORT_FILE = "export.json"
#: Written when an export failed: why.
ERROR_FILE = "error.json"
#: Under the tarball's root: one file per table.
TABLES_MEMBER = "tables"

#: An export id: twelve hex characters, minted here and never taken from a path unchecked.
_EXPORT_ID = re.compile(r"^[0-9a-f]{12}$")

#: Directory names under a run or a job that hold a recording.
_ROSBAG2_DIR = re.compile(r"^rosbag2(?:_\d{4}_\d{2}_\d{2}-\d{2}_\d{2}_\d{2})?$")
_ROQSIM_BAG = "roqsim_bag"
_ROSOUT_BAG = "rosout_bag"

#: Read size for the download generator.
_CHUNK = 1024 * 1024

#: How long a finished export is kept after it finished. An export is built for one
#: request and downloaded once; what it holds is rebuilt on request, and a campaign's
#: exports would otherwise grow by the size of its tables every time one is asked for.
EXPORT_KEEP_S = 24 * 3600

#: The rosbag2 metadata version the rewritten bags are written in.
_ROSBAG2_VERSION = 9


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def export_dir(campaign_dir, export_id: str) -> Path:
    """The directory of one export. ``KeyError`` for an id that is not one."""
    if not _EXPORT_ID.match(export_id):
        raise KeyError(f"no export {export_id!r}")
    return exports_root(campaign_dir) / export_id


def export_file_name(campaign_id: str, export_id: str) -> str:
    """The name the export's tarball is written and served under."""
    return f"{campaign_id}-export-{export_id}.tar.gz"


# -- what is on disk --------------------------------------------------------------------------

def read_status(campaign_dir, export_id: str) -> ExportStatus:
    """An export's status from its directory alone.

    Done when ``export.json`` is there, failed when ``error.json`` is; an export with only
    its request on disk was building when the process that built it stopped, and reads as
    failed for that reason. ``KeyError`` for an id the campaign has no directory for.
    """
    path = export_dir(campaign_dir, export_id)
    if not path.is_dir() or _expired(path):
        raise KeyError(f"no export {export_id!r} of this campaign")
    if (path / EXPORT_FILE).is_file():
        with open(path / EXPORT_FILE, encoding="utf-8") as fh:
            manifest = json.load(fh)
        bags = manifest.get("bags_whole")
        return ExportStatus(export_id=export_id, done=True, bytes=manifest.get("bytes", 0),
                            tables={name: entry["rows"]
                                    for name, entry in manifest.get("tables", {}).items()},
                            bags=ExportBags(**bags) if bags else None,
                            started_at=manifest.get("started_at"),
                            finished_at=manifest.get("created_at"))
    started = None
    if (path / REQUEST_FILE).is_file():
        with open(path / REQUEST_FILE, encoding="utf-8") as fh:
            started = json.load(fh).get("started_at")
    if (path / ERROR_FILE).is_file():
        with open(path / ERROR_FILE, encoding="utf-8") as fh:
            failure = json.load(fh)
        return ExportStatus(export_id=export_id, done=True, error=failure.get("error", ""),
                            started_at=started, finished_at=failure.get("finished_at"))
    return ExportStatus(export_id=export_id, done=True, started_at=started,
                        error="the export was still building when the service stopped; "
                              "start it again")


def export_file(campaign_dir, campaign_id: str, export_id: str) -> Path:
    """The finished tarball. ``KeyError`` until it is done, ``RuntimeError`` once it failed.

    Decided from the export's files alone, so the data plane answers it without knowing
    whether the process building the export is still at it: an export with neither its
    manifest nor its error on disk is not done, whatever became of its builder.
    """
    path = export_dir(campaign_dir, export_id)
    if not path.is_dir() or _expired(path):
        raise KeyError(f"no export {export_id!r} of {campaign_id}")
    if (path / ERROR_FILE).is_file():
        with open(path / ERROR_FILE, encoding="utf-8") as fh:
            reason = json.load(fh).get("error", "")
        raise RuntimeError(f"export {export_id} of {campaign_id} failed: {reason}")
    file = path / export_file_name(campaign_id, export_id)
    if not (path / EXPORT_FILE).is_file() or not file.is_file():
        raise KeyError(f"export {export_id} of {campaign_id} is not done yet")
    return file


def _finished_at(path: Path) -> Optional[str]:
    """When the export at *path* finished, done or failed; ``None`` while it has no outcome
    on disk (building, or lost with the process that built it)."""
    for name, key in ((EXPORT_FILE, "created_at"), (ERROR_FILE, "finished_at")):
        if (path / name).is_file():
            with open(path / name, encoding="utf-8") as fh:
                return json.load(fh).get(key)
    return None


def _older_than_kept(stamp: Optional[str], now: Optional[datetime] = None,
                     keep_for_s: float = EXPORT_KEEP_S) -> bool:
    """Whether the time *stamp* names lies more than *keep_for_s* before *now*."""
    if stamp is None:
        return False
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    return ((now or datetime.now(timezone.utc)) - at).total_seconds() > keep_for_s


def _expired(path: Path) -> bool:
    """Whether the export at *path* finished more than :data:`EXPORT_KEEP_S` ago.

    Checked where an export is read and served, so an export past its keep answers as one
    that never was whether or not a sweep has removed it yet.
    """
    return _older_than_kept(_finished_at(path))


def sweep_exports(campaign_dir, running: "set[str]", keep_for_s: float = EXPORT_KEEP_S,
                  now: Optional[datetime] = None) -> List[str]:
    """Remove the campaign's exports that finished more than *keep_for_s* ago; their ids.

    *running* are the ids this process is building, left alone whatever their age. An export
    whose builder stopped with the service has no finishing time and is removed once its
    request is that old. A download already reading a removed tarball keeps its open file.
    """
    root = exports_root(campaign_dir)
    if not root.is_dir():
        return []
    removed = []
    for path in sorted(root.iterdir()):
        if not path.is_dir() or not _EXPORT_ID.match(path.name) or path.name in running:
            continue
        stamp = _finished_at(path)
        if stamp is None and (path / REQUEST_FILE).is_file():
            with open(path / REQUEST_FILE, encoding="utf-8") as fh:
                stamp = json.load(fh).get("started_at")
        if _older_than_kept(stamp, now, keep_for_s):
            shutil.rmtree(path, ignore_errors=True)
            removed.append(path.name)
    return removed


def iter_file(path, chunk_size: int = _CHUNK) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                return
            yield block


# -- the tables ---------------------------------------------------------------------------------

def plan_tables(catalog: Dict[str, dict], requested: Optional[List[str]]) -> List[str]:
    """The tables an export writes, checked against the campaign's *catalog*.

    *requested* ``None`` is every table of the catalog that is built from the campaign's
    records or its record (``kind == "table"``); a list is those names, each of which the
    catalog must have -- a view or a record table may be named. ``runs`` is always first.
    """
    if requested is None:
        names = [name for name, entry in catalog.items() if entry["kind"] == "table"]
    else:
        unknown = sorted(set(requested) - set(catalog))
        if unknown:
            raise ValueError(f"no table {', '.join(repr(n) for n in unknown)} in this "
                             f"campaign; it has: {', '.join(sorted(catalog))}")
        names = list(dict.fromkeys(requested))
    names = [n for n in names if n != "runs"]
    return ["runs"] + sorted(names)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _qualified(name: str) -> str:
    schema, _, table = name.rpartition(".")
    return f"{_quote(schema)}.{_quote(table)}" if schema else _quote(table)


def write_tables(engine, tables: List[str], fmt: str, out_dir: Path,
                 written: Callable[[str, int, str], None]) -> None:
    """Build *tables* for every run in *engine*'s scope, then write each to *out_dir*.

    One ``COPY`` per table from the connection the engine defines for them, into
    *out_dir*, the one directory outside the table cache that connection may write to.
    *written* is called with the table's name, its row count and its file as each lands.
    """
    problems = engine.ensure(engine.tables_for(tables))
    for problem in problems[:50]:
        logger.warning("  %s", problem)
    if len(problems) > 50:
        logger.warning("  ... %d more", len(problems) - 50)
    out_dir.mkdir(parents=True, exist_ok=True)
    extension = "parquet" if fmt == "parquet" else "csv"
    options = ("FORMAT PARQUET, COMPRESSION ZSTD" if fmt == "parquet"
               else "FORMAT CSV, HEADER")
    con = engine.connect(tables, writable=str(out_dir))
    try:
        for table in tables:
            file = f"{table}.{extension}"
            target = str(out_dir / file).replace("'", "''")
            rows = con.execute(f"COPY (SELECT * FROM {_qualified(table)}) TO '{target}' "
                               f"({options})").fetchone()[0]
            written(table, int(rows), file)
    finally:
        con.close()


# -- the recordings -----------------------------------------------------------------------------

#: Where the bag writer delivers each run's whole bag, under the export's scratch.
WHOLE_BAGS = "bags-whole"

#: How a failed run's reason ends: what the user does to have every run's bag as recorded.
AS_RECORDED = " (an export with bags live ships every run's bag as recorded)"


@dataclass
class RunBag:
    """One run whose whole bag is written: its live bag, the simulator's recording, and the
    topics the live bag left out that the recording gives."""
    run_key: str
    config_name: str
    live: Path
    #: ``None`` when the run has none; its ``problem`` says so.
    recording: Optional[Path]
    topics: List[str]
    #: ``{topic: stored | rebuilt | on_demand}``, from the run's ``recording.config``.
    given_as: Dict[str, str]
    #: The live bag's span in sim seconds, which the written part is cut to.
    window: Optional[tuple]
    #: Why the run's whole bag cannot be written, found while planning; ``""`` when it can.
    problem: str = ""


def select_runs(campaign_dir, runs: Optional[List[str]]):
    """The campaign's runs, or those of *runs* (``config/run``); ``KeyError`` naming any it
    does not have."""
    from robovast_decode.build import find_runs  # pylint: disable=import-outside-toplevel
    found = find_runs(str(campaign_dir))
    if runs is None:
        return found
    by_key = {run.key: run for run in found}
    unknown = [key for key in runs if key not in by_key]
    if unknown:
        raise KeyError(f"no run {', '.join(repr(k) for k in unknown)} in this campaign")
    return [by_key[key] for key in dict.fromkeys(runs)]


def plan_run_bags(campaign_dir, runs: Optional[List[str]]) -> List[RunBag]:
    """The selected runs whose whole bag needs a part written from the simulator's recording:
    a live bag and a ``recording.config`` naming what the live bag left out; a run without
    its recording is planned with its ``problem`` set, so it is named rather than shipped as
    if whole.

    Called while the request is answered, so it reads no recording: the span each part is cut
    to is found as the export runs (:func:`span_run_bags`)."""
    from robovast_decode.build import (  # pylint: disable=import-outside-toplevel
        roqsim_recording, scenario_recording)
    from robovast_decode.recording_topics import \
        left_out  # pylint: disable=import-outside-toplevel
    plans = []
    for run in select_runs(campaign_dir, runs):
        live, recording = scenario_recording(run), roqsim_recording(run)
        given = left_out(campaign_dir, run.config_name)
        if not (live and given):
            continue
        if not recording:
            # The live bag left topics out to a recording the run does not have: it ships as
            # recorded, named, rather than as if it were whole.
            plans.append(RunBag(run.key, run.config_name, Path(live), None, sorted(given),
                                given, None, problem="the run has no simulator recording to "
                                "write the topics its live bag left out from" + AS_RECORDED))
            continue
        plans.append(RunBag(run.key, run.config_name, Path(live), Path(recording),
                            sorted(given), given, None))
    return plans


def span_run_bags(plans: List[RunBag]) -> None:
    """Set each plan's ``window``, the live bag's span on the simulator's clock, or its
    ``problem`` when the span is not known. A bag recorded on wall time is mapped through the
    recording's clock, which reads the recording: done as the export runs, not in the
    request."""
    from robovast_decode.build import bag_clock  # pylint: disable=import-outside-toplevel
    from robovast_decode.handlers import HandlerError  # pylint: disable=import-outside-toplevel
    from robovast_decode.recording_topics import \
        UNREADABLE  # pylint: disable=import-outside-toplevel
    for plan in plans:
        if plan.problem:
            continue
        try:
            plan.window = bag_clock(str(plan.live), str(plan.recording)).window
        except HandlerError as exc:
            plan.problem = f"the span to write is not known: {exc}{AS_RECORDED}"
        except UNREADABLE as exc:
            plan.problem = (f"the span to write is not known: {plan.recording.name}/roqsim.mcap "
                            f"cannot be read: {type(exc).__name__}: {exc}{AS_RECORDED}")


@dataclass
class _Bag:
    """One recording of the campaign: where it is, and where it goes in the export."""
    path: Path
    rel: str
    rosbag2: bool


def campaign_bags(campaign_dir, runs: Optional[List[str]] = None) -> List[_Bag]:
    """Every recording the export ships, campaign-relative, each job's once: of every run, or
    of those of *runs*."""
    from robovast_decode.build import (  # pylint: disable=import-outside-toplevel
        roqsim_recording, scenario_recording)
    root = Path(campaign_dir)
    bags: Dict[str, _Bag] = {}

    def add(path, rosbag2):
        if path is None:
            return
        rel = os.path.relpath(path, root)
        bags.setdefault(rel, _Bag(Path(path), rel, rosbag2))

    for run in select_runs(root, runs):
        add(scenario_recording(run), True)
        add(roqsim_recording(run), False)
        if run.job_dir:
            rosout = os.path.join(run.job_dir, "logs", _ROSOUT_BAG)
            if os.path.isdir(rosout):
                add(rosout, True)
    return [bags[k] for k in sorted(bags)]


def rewrite_sqlite3(bag_dir: Path, out_dir: Path) -> int:
    """Write the rosbag2 bag at *bag_dir* into *out_dir* in sqlite3 storage; the messages.

    Each channel's connection carries the definition the recording holds for its type, or
    the sidecar's, or the distro's; a type none of them defines is refused by topic and
    type, since a bag missing a topic would read as a recording that never had it.
    """
    from rosbags.rosbag2 import StoragePlugin, Writer  # pylint: disable=import-outside-toplevel

    from robovast_decode.decode import segments  # pylint: disable=import-outside-toplevel
    from robovast_decode.definitions import (  # pylint: disable=import-outside-toplevel
        SIDECAR_NAME, catalog_for)
    from robovast_decode.framing import (  # pylint: disable=import-outside-toplevel
        McapTail, Message)

    files = segments(str(bag_dir))
    if not files:
        raise RuntimeError(f"{bag_dir} holds no mcap file to rewrite")
    sidecar = {}
    if (bag_dir / SIDECAR_NAME).is_file():
        with open(bag_dir / SIDECAR_NAME, encoding="utf-8") as fh:
            sidecar = json.load(fh)
    count = 0
    with Writer(out_dir, version=_ROSBAG2_VERSION, storage_plugin=StoragePlugin.SQLITE3) as w:
        connections: Dict[str, object] = {}
        for file in files:
            tail = McapTail(file)
            catalog = None
            for record in tail.read():
                if not isinstance(record, Message):
                    continue
                channel = tail.channels[record.channel_id]
                connection = connections.get(channel.topic)
                if connection is None:
                    if catalog is None:
                        catalog = catalog_for(tail.schemas.values(), str(bag_dir))
                    schema = tail.schemas[channel.schema_id]
                    if not catalog.ensure(schema.name, channel.message_encoding):
                        raise RuntimeError(
                            f"{bag_dir}: topic {channel.topic} of type {schema.name} has no "
                            f"message definition in the recording, its sidecar or the "
                            f"distro's types, so it cannot be written as sqlite3")
                    text = schema.data.decode("utf-8") if schema.data else sidecar.get(schema.name)
                    if not text:
                        text, _ = catalog.store.generate_msgdef(schema.name, ros_version=2)
                    connection = connections[channel.topic] = w.add_connection(
                        channel.topic, schema.name, msgdef=text,
                        rihs01=catalog.store.hash_rihs01(schema.name),
                        serialization_format=channel.message_encoding)
                w.write(connection, record.log_time, record.data)
                count += 1
    if sidecar:
        shutil.copy2(bag_dir / SIDECAR_NAME, out_dir / SIDECAR_NAME)
    return count


def write_whole_bags(campaign_dir, request: ExportRequest, plans: List[RunBag],
                     bag_writer: Optional[Callable], out_dir: Path,
                     on_bags: Optional[Callable[[ExportBags], None]]):
    """Have *bag_writer* write the whole bag of each run of *plans*; ``({live bag rel: whole
    bag dir}, ExportBags)``, or ``({}, None)`` when the export writes none.

    The writer delivers each run's bag under *out_dir* and answers ``{run: {"bag": dir or
    None, "failed": why, "incomplete": what is missing}}``, calling its *report* argument with
    the same shape for each run as it finishes, so the status moves while it works. A run it
    gives no bag ships its live bag, named in ``failed``.
    """
    if request.bags not in ("mcap", "sqlite3") or not plans:
        return {}, None
    progress = ExportBags(runs=len(plans), stage="rebuilding")
    if on_bags:
        on_bags(progress)

    seen = set()

    def report(update: dict) -> None:
        for key, result in update.items():
            if key in seen:
                continue
            seen.add(key)
            if result.get("failed"):
                progress.failed[key] = result["failed"]
            else:
                progress.written += 1
            if result.get("incomplete"):
                progress.incomplete[key] = result["incomplete"]
        if on_bags:
            on_bags(progress)

    span_run_bags(plans)
    report({plan.run_key: {"failed": plan.problem} for plan in plans if plan.problem})
    plans = [plan for plan in plans if not plan.problem]
    if plans and bag_writer is None:
        raise RuntimeError("this export writes whole bags and was started without a writer")
    results = bag_writer(plans, out_dir, report) if plans else {}
    whole = {}
    root = Path(campaign_dir)
    for plan in plans:
        result = dict(results.get(plan.run_key) or {})
        if not result.get("bag") and not result.get("failed"):
            result["failed"] = "the bag writer gave no bag for this run" + AS_RECORDED
        report({plan.run_key: result})
        if result.get("bag"):
            whole[os.path.relpath(plan.live, root)] = Path(result["bag"])
    progress.stage = "done"
    if on_bags:
        on_bags(progress)
    return whole, progress


# -- the tarball ------------------------------------------------------------------------------

def _is_bag_dir(name: str) -> bool:
    return bool(_ROSBAG2_DIR.match(name)) or name in (_ROQSIM_BAG, _ROSOUT_BAG)


def add_records(tar: tarfile.TarFile, campaign_dir, campaign_id: str) -> int:
    """Add the campaign's records under ``<campaign_id>/``; how many files.

    Everything but the recordings and ``.cache``. Symlinks -- the ``job`` links beside the
    runs -- are symlink members, as the archive carries them.
    """
    from robovast_decode.tables import CACHE_DIR  # pylint: disable=import-outside-toplevel
    root = Path(campaign_dir)
    count = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        rel = os.path.relpath(current, root)
        links = [n for n in sorted(os.listdir(current)) if os.path.islink(os.path.join(current, n))]
        dirs[:] = sorted(d for d in dirs if d not in links
                         and not (rel == "." and d == CACHE_DIR) and not _is_bag_dir(d))
        for name in [f for f in sorted(files) if f not in links] + links:
            path = os.path.join(current, name)
            arc = f"{campaign_id}/{name}" if rel == "." else f"{campaign_id}/{rel}/{name}"
            tar.add(path, arcname=arc, recursive=False)
            count += 1
    return count


def add_tree(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    tar.add(str(path), arcname=arcname, recursive=True)


def _add_bytes(tar: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(payload)
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    tar.addfile(info, io.BytesIO(payload))


# -- the build ----------------------------------------------------------------------------------

@dataclass
class _Running:
    status: ExportStatus
    campaign_id: str
    thread: Optional[threading.Thread] = None
    tables: Dict[str, dict] = field(default_factory=dict)


class ExportStore:
    """The exports this process is building, and the status of every export on disk.

    In memory only while an export builds; once it is done its directory says everything a
    status read needs, so a restart forgets nothing that finished.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._running: Dict[tuple, _Running] = {}

    def running(self, campaign_id: str) -> bool:
        """Whether an export of *campaign_id* is building now."""
        with self._lock:
            return any(key[0] == campaign_id for key in self._running)

    def status(self, campaign_dir, campaign_id: str, export_id: str) -> ExportStatus:
        with self._lock:
            live = self._running.get((campaign_id, export_id))
            if live is not None:
                return live.status.model_copy(deep=True)
        return read_status(campaign_dir, export_id)

    def start(self, campaign_dir, campaign_id: str, request: ExportRequest,
              tables: List[str], bag_plans: Optional[List[RunBag]] = None,
              bag_writer: Optional[Callable] = None) -> ExportRef:
        """Start building an export of *campaign_dir* as *request* asks; returns its handle.

        *tables* is the plan :func:`plan_tables` made from the request, so what is written
        was checked against the catalog before this is called. *bag_plans* are the runs whose
        whole bag is written (:func:`plan_run_bags`) and *bag_writer* what writes them: the
        service's, ``(plans, out_dir, on_progress) -> {run: result}``.
        """
        export_id = secrets.token_hex(6)
        with self._lock:
            running = {key[1] for key in self._running if key[0] == campaign_id}
        for gone in sweep_exports(campaign_dir, running):
            logger.info("Removed export %s of %s: kept %d h after it finished",
                        gone, campaign_id, EXPORT_KEEP_S // 3600)
        path = export_dir(campaign_dir, export_id)
        path.mkdir(parents=True, exist_ok=False)
        started_at = _now()
        with open(path / REQUEST_FILE, "w", encoding="utf-8") as fh:
            json.dump({"export_id": export_id, "campaign_id": campaign_id,
                       "request": request.model_dump(), "tables": tables,
                       "started_at": started_at}, fh, indent=2)
        entry = _Running(status=ExportStatus(
            export_id=export_id, started_at=started_at,
            bags=ExportBags(runs=len(bag_plans), stage="queued") if bag_plans else None),
            campaign_id=campaign_id)
        with self._lock:
            self._running[(campaign_id, export_id)] = entry
        entry.thread = threading.Thread(
            target=self._build, name=f"export-{export_id}", daemon=True,
            args=(Path(campaign_dir), campaign_id, export_id, request, tables, entry,
                  bag_plans or [], bag_writer))
        entry.thread.start()
        return ExportRef(export_id=export_id,
                         url=Routes.campaign_export_download(campaign_id, export_id))

    def wait(self, campaign_id: str, export_id: str, timeout: Optional[float] = None) -> None:
        """Block until the export is over; for a caller in the same process."""
        with self._lock:
            live = self._running.get((campaign_id, export_id))
        if live is not None and live.thread is not None:
            live.thread.join(timeout)

    def _build(self, campaign_dir: Path, campaign_id: str, export_id: str,
               request: ExportRequest, tables: List[str], entry: _Running,
               bag_plans: List[RunBag], bag_writer: Optional[Callable]) -> None:
        path = export_dir(campaign_dir, export_id)
        try:
            manifest = build_export(campaign_dir, campaign_id, export_id, request, tables,
                                    on_table=lambda name, rows, file: self._table_done(
                                        entry, name, rows, file),
                                    bag_plans=bag_plans, bag_writer=bag_writer,
                                    on_bags=lambda bags: self._bags_progress(entry, bags))
            with self._lock:
                entry.status.done = True
                entry.status.bytes = manifest["bytes"]
                entry.status.finished_at = manifest["created_at"]
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Export %s of %s failed", export_id, campaign_id)
            finished = _now()
            with open(path / ERROR_FILE, "w", encoding="utf-8") as fh:
                json.dump({"error": str(exc), "finished_at": finished}, fh, indent=2)
            with self._lock:
                entry.status.done = True
                entry.status.error = str(exc)
                entry.status.finished_at = finished
        finally:
            with self._lock:
                self._running.pop((campaign_id, export_id), None)

    def _bags_progress(self, entry: _Running, bags: ExportBags) -> None:
        with self._lock:
            entry.status.bags = bags.model_copy(deep=True)

    def _table_done(self, entry: _Running, name: str, rows: int, file: str) -> None:
        with self._lock:
            entry.status.tables[name] = rows
            entry.tables[name] = {"rows": rows, "file": file}


def build_export(campaign_dir: Path, campaign_id: str, export_id: str, request: ExportRequest,
                 tables: List[str], on_table: Callable[[str, int, str], None],
                 bag_plans: Optional[List[RunBag]] = None,
                 bag_writer: Optional[Callable] = None,
                 on_bags: Optional[Callable[[ExportBags], None]] = None) -> dict:
    """Build one export in its directory; the ``export.json`` it wrote.

    The tables are written first, then the tarball is assembled in one pass -- the manifest,
    the table files, the records, the recordings -- and the scratch beside it removed, so
    what stays under the export's directory is the tarball and its manifest.
    """
    from robovast_data import Engine, Scope  # pylint: disable=import-outside-toplevel
    from robovast_decode import DATA_CONTRACT  # pylint: disable=import-outside-toplevel
    from robovast_decode import __version__ as decoder_version  # pylint: disable=import-outside-toplevel

    path = export_dir(campaign_dir, export_id)
    started_at = None
    with open(path / REQUEST_FILE, encoding="utf-8") as fh:
        started_at = json.load(fh).get("started_at")
    scratch = path / "scratch"
    shutil.rmtree(scratch, ignore_errors=True)
    written: Dict[str, dict] = {}

    def table_written(name, rows, file):
        written[name] = {"rows": rows, "file": f"{TABLES_MEMBER}/{file}"}
        on_table(name, rows, file)

    write_tables(Engine([Scope(str(campaign_dir))], **query_limits()), tables, request.format,
                 scratch / TABLES_MEMBER, table_written)
    bags = campaign_bags(campaign_dir, request.runs) if request.bags != "none" else []
    whole, progress = write_whole_bags(campaign_dir, request, bag_plans or [], bag_writer,
                                       scratch / WHOLE_BAGS, on_bags)
    if request.bags == "sqlite3":
        for bag in bags:
            if bag.rosbag2:
                out = scratch / "bags" / bag.rel
                out.parent.mkdir(parents=True, exist_ok=True)
                rewrite_sqlite3(whole.get(bag.rel, bag.path), out)
    manifest = {
        "campaign_id": campaign_id,
        "export_id": export_id,
        "request": request.model_dump(),
        "decoder": decoder_version,
        "data_contract": DATA_CONTRACT,
        "tables": written,
        "bags": [b.rel for b in bags],
        "bags_whole": progress.model_dump() if progress is not None else None,
        "records": request.records,
        "started_at": started_at,
        "created_at": _now(),
    }
    payload = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    name = export_file_name(campaign_id, export_id)
    tmp = path / (name + ".incoming")

    def members(tar: tarfile.TarFile) -> None:
        _add_bytes(tar, EXPORT_FILE, payload)
        for entry in written.values():
            tar.add(str(scratch / entry["file"]), arcname=entry["file"], recursive=False)
        if request.records:
            add_records(tar, campaign_dir, campaign_id)
        for bag in bags:
            source = (scratch / "bags" / bag.rel if request.bags == "sqlite3" and bag.rosbag2
                      else whole.get(bag.rel, bag.path))
            add_tree(tar, source, f"{campaign_id}/{bag.rel}")

    # Through the archive's pigz pipe, on every core: a CSV export can be gigabytes of text.
    from robovast.execution.campaign_archive import iter_tar  # pylint: disable=import-outside-toplevel
    with open(tmp, "wb") as fh:
        for chunk in iter_tar(members):
            fh.write(chunk)
    os.replace(tmp, path / name)
    shutil.rmtree(scratch, ignore_errors=True)
    manifest["bytes"] = os.path.getsize(path / name)
    with open(path / EXPORT_FILE, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
    return manifest


__all__ = ["AS_RECORDED", "ERROR_FILE", "EXPORT_FILE", "REQUEST_FILE", "WHOLE_BAGS",
           "ExportStore", "RunBag",
           "build_export", "campaign_bags", "export_dir", "export_file", "export_file_name",
           "iter_file", "plan_run_bags", "plan_tables", "read_status",
           "rewrite_sqlite3", "select_runs", "span_run_bags", "write_tables", "write_whole_bags"]
