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

"""Rows into columns, columns into parquet, and the catalog that says what exists.

**A table is built column-wise from its first row on.** The row's keys fix the table's column
plan, and every later row appends to the plan's lists; a key the plan has not seen extends it
and backfills ``None``. Building a dict per row and deciding columns at the end is where a
decoder spends its time -- measured, it is ten times the cost of deserialising -- so this is
the part of the pipeline that is shaped for speed.

**The catalog says what exists, in segments written once.** Per table and run it names
exactly the files that make up that table, their schema, and the version of the decoder that
wrote them. It is kept under ``.cache/`` as segments: a build adds one with the entries it
recorded and never changes one that exists, so adding a run's tables costs what the run's
entries cost, whatever the campaign holds, and takes no lock on the campaign. For one table
and run the newest segment wins. Each run is marked with the segments that hold it, so a
reader of one run reads those and the few that hold campaign-wide entries -- not every run's.
Schemas are stored once by content. Readers build their views from the catalog and never from
a directory listing of tables, so a reader that arrives while a table is being rewritten sees
the old set or the new one, never a mixture: files are written first, then the segment that
names them is renamed into place. Compaction commits a table's file in a campaign-wide segment
and each run's entries in a segment of the run's own, then drops those nothing is read from any
more (:func:`drop_superseded`).

**A table being written while its run records** is a list of parts. A session following the
recording appends a part per batch and stamps the entry ``live``, in a file of that run's own
that only the session writes; a reader reads every file
the entry names, so a query during a run sees what has been decoded so far. When the run
ends the parts are merged into the run's one file, committed as a segment without the stamp,
``complete``. A derived table a watcher rebuilds whole as the run goes is one file, replaced
on each derivation, under the same stamp. A stamp older than :data:`LIVE_STALE_S` means the
session died, and the entry is rebuilt whole like any incomplete one.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

from . import DATA_CONTRACT, __version__

#: The campaign-level directory every derived file lives under. RoboVAST treats a ``.cache``
#: directory as rebuildable: a share and an export leave it out, and a download carries only
#: the catalog and the table files of the top-level one.
CACHE_DIR = ".cache"
TABLES_DIR = "tables"
#: The catalog: segments, the schemas they name, and the marks that say which segments hold
#: a run and which hold a campaign-wide entry.
SEGMENTS_DIR = "segments"
SCHEMAS_DIR = "schemas"
RUNS_DIR = "runs"
CAMPAIGN_MARKS_DIR = "campaign"
CATALOG_DIRS = (SEGMENTS_DIR, SCHEMAS_DIR, RUNS_DIR, CAMPAIGN_MARKS_DIR)
#: The entries a live session holds for its run, one file per run.
LIVE_DIR = "live"
CATALOG_VERSION = 2
#: The one manifest an earlier decoder kept; a cache that has it is rebuilt.
LEGACY_MANIFEST = "MANIFEST.json"

_LOG = logging.getLogger(__name__)

#: Columns that say which run a row belongs to, first in every table.
CONTEXT_COLUMNS = ("campaign_id", "config_name", "run_id")

#: A run's entry whose ``live`` stamp is older than this many seconds has been abandoned by
#: the session that was writing it in parts: a builder rebuilds it whole. Younger, the
#: session owns it and a builder leaves it alone.
LIVE_STALE_S = 30.0


class TableBuffer:
    """One table's rows, accumulated column-wise.

    *types* names the Arrow type of each column the table declares; a column with one is
    written in that type, so a list column with no element in any row is still a list and
    two runs' files share one schema. A column without one is typed from its values.
    """

    def __init__(self, name: str, types: Optional[Dict[str, pa.DataType]] = None):
        self.name = name
        self.types: Dict[str, pa.DataType] = dict(types or {})
        self.columns: Dict[str, list] = {}
        self.count = 0
        self._plan: tuple = ()
        self._lists: tuple = ()

    def add(self, row: dict) -> None:
        if tuple(row) == self._plan:
            for column, value in zip(self._lists, row.values()):
                column.append(value)
        else:
            columns = self.columns
            for key, value in row.items():
                column = columns.get(key)
                if column is None:
                    column = columns[key] = [None] * self.count
                column.append(value)
            for key, column in columns.items():
                if len(column) == self.count:
                    column.append(None)
            if len(row) == len(columns):
                self._plan = tuple(row)
                self._lists = tuple(columns[k] for k in self._plan)
        self.count += 1

    def to_arrow(self, order: Optional[Callable[[List[str]], List[str]]] = None,
                 context: Optional[dict] = None) -> pa.Table:
        for name in getattr(order, "fieldnames", ()):
            self.columns.setdefault(name, [None] * self.count)
        names = list(self.columns)
        if order is not None:
            names = order(names)
        arrays = {}
        if context:
            for key in CONTEXT_COLUMNS:
                if key in context:
                    arrays[key] = pa.array([context[key]] * self.count)
        for name in names:
            arrays[name] = _column_array(self.columns[name], self.types.get(name))
        return pa.table(arrays)


def _column_array(values: list, type_: Optional[pa.DataType] = None) -> pa.Array:
    """One column as an Arrow array: in its declared type, else typed from its values, and
    a column mixing types falls back to text."""
    if type_ is not None:
        return pa.array(values, type=type_)
    try:
        return pa.array(values)
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        return pa.array([None if v is None else str(v) for v in values], type=pa.string())


def leading_then_sorted(*leading: str) -> Callable[[List[str]], List[str]]:
    """An order: *leading* first (those present), every other column sorted."""
    def order(names: List[str]) -> List[str]:
        first = [n for n in leading if n in names]
        return first + sorted(n for n in names if n not in first)
    return order


def fixed(fieldnames: Iterable[str]) -> Callable[[List[str]], List[str]]:
    """An order: exactly *fieldnames*, in that order, then anything else sorted.

    A table with a fixed schema has those columns even when it has no rows.
    """
    fieldnames = list(fieldnames)

    def order(names: List[str]) -> List[str]:
        first = [n for n in fieldnames if n in names]
        return first + sorted(n for n in names if n not in first)
    order.fieldnames = fieldnames
    return order


# -- where things live ------------------------------------------------------------------------

def cache_root(campaign_dir: str) -> str:
    return os.path.join(campaign_dir, CACHE_DIR)


def run_table_path(campaign_dir: str, table: str, config_name: str, run_id) -> str:
    """A new file for a run's finished table, relative to the cache root.

    Every build of a run writes a file of its own name, so nothing that removes the file an
    earlier build of the run wrote -- the build that supersedes it, or a compaction that
    folded it -- can remove the file a later build is about to commit.
    """
    return os.path.join(TABLES_DIR, table, config_name,
                        f"{run_id}-{uuid.uuid4().hex[:12]}.parquet")


def run_part_path(campaign_dir: str, table: str, config_name: str, run_id, index: int) -> str:
    """One part of a run's table while it is being written, relative to the cache root.

    Parts are numbered in the order they were written; the catalog names the ones that
    make up the table, and :func:`run_table_path` is where they end up merged.
    """
    return os.path.join(TABLES_DIR, table, config_name, str(run_id), f"part-{index:04d}.parquet")


def _incoming(path: str) -> str:
    """A temporary name beside *path* that no other writer of *path* shares.

    Two requests can build the same table at once; each writes its own file and the last
    rename wins, where one shared name would let one writer rename away the other's file.
    """
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                               prefix=os.path.basename(path) + ".", suffix=".incoming")
    os.close(fd)
    return tmp


def write_table(campaign_dir: str, rel_path: str, table: pa.Table) -> int:
    """Write *table* to *rel_path* under the cache root, atomically; its size in bytes."""
    path = os.path.join(cache_root(campaign_dir), rel_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = _incoming(path)
    try:
        pq.write_table(table, tmp, compression="zstd")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return os.path.getsize(path)


def remove_files(campaign_dir: str, rel_paths: Iterable[str]) -> None:
    """Delete table files the catalog no longer names, and the part directories left empty.

    Called after the segment that dropped them is committed, so a reader that arrives now
    never names a file that is gone; a reader that has one open keeps its handle.
    """
    for rel in rel_paths:
        path = os.path.join(cache_root(campaign_dir), rel)
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        parent = os.path.dirname(path)
        if os.path.basename(path).startswith("part-") and not os.listdir(parent):
            os.rmdir(parent)


# -- the catalog -----------------------------------------------------------------------------

def _new_seq(above: Iterable[str] = ()) -> str:
    """A segment's name: when it was committed, then enough randomness that two committers
    never share one. Names sort in commit order.

    It sorts above every name in *above* -- the segments that already hold what it is about
    to supersede -- whatever the clock says: a clock stepped back, or a host behind the one
    that wrote the earlier segment, still orders a rebuild above the entry it replaces.
    """
    stamp = time.time_ns()
    for seq in above:
        stamp = max(stamp, int(seq.split("-", 1)[0]) + 1)
    return f"{stamp:020d}-{uuid.uuid4().hex[:8]}"


def _seq_time(seq: str) -> float:
    """The epoch second *seq* was committed at."""
    return int(seq.split("-", 1)[0]) / 1e9


def _empty() -> dict:
    return {"version": CATALOG_VERSION, "schemas": {}, "tables": {}}


def _write_json(path: str, data: dict) -> None:
    """*data* at *path*, whole or not at all."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = _incoming(path)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"), sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def _check_version(path: str, data: dict) -> dict:
    if data.get("version") != CATALOG_VERSION:
        raise ValueError(
            f"{path} is catalog version {data.get('version')}, this decoder reads "
            f"{CATALOG_VERSION}; clear the campaign's table cache and it is rebuilt")
    return data


@contextmanager
def manifest_lock(campaign_dir: str):
    """Serialise the few writers that change the catalog as a whole -- compaction, merging
    parts, clearing it -- across processes. A build never takes it."""
    root = cache_root(campaign_dir)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _lock_path(campaign_dir: str, run_key: str, suffix: str) -> str:
    root = os.path.join(cache_root(campaign_dir), ".locks")
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, run_key.replace(os.sep, "__") + suffix)


@contextmanager
def _flocked(path: str):
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def run_lock(campaign_dir: str, run_key: str):
    """Serialise the builds of one run's tables, across threads and processes.

    Two requests that name the same run -- a run view opens several panels at once -- would
    otherwise both decode its recordings and both write its tables. Holding this, the second
    finds what the first committed current and reads it. Runs lock separately, so building
    one run does not wait for another.
    """
    with _flocked(_lock_path(campaign_dir, run_key, ".lock")):
        yield


def retire_earlier_cache(campaign_dir: str) -> None:
    """Remove a table cache an earlier decoder laid out as one manifest, by name.

    Its tables are not read as current here: they are built again from the records as they
    are asked for. The removal is logged, so a rebuild is never a surprise.
    """
    root = cache_root(campaign_dir)
    legacy = os.path.join(root, LEGACY_MANIFEST)
    if not os.path.exists(legacy):
        return
    # A lock of its own, not the catalog's: a caller holding manifest_lock reads, and reading
    # retires an earlier cache.
    with _flocked(os.path.join(root, ".retire.lock")):
        if not os.path.exists(legacy):
            return
        _LOG.warning("%s: the table cache an earlier decoder wrote was removed; its tables are "
                     "built again from the records", campaign_dir)
        for name in CATALOG_DIRS + (TABLES_DIR, LIVE_DIR):
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
        os.unlink(legacy)


# Segments and schemas never change once written, so a process keeps what it has read.
_HELD_LOCK = threading.Lock()
_SEGMENTS: "OrderedDict[str, dict]" = OrderedDict()
_SCHEMAS: Dict[str, list] = {}
_VIEWS: Dict[str, tuple] = {}
#: How many segments a process keeps parsed.
HELD_SEGMENTS = 4096


def _segment(root: str, seq: str) -> Optional[dict]:
    """The segment *seq* under the cache *root*; ``None`` once compaction removed it."""
    path = os.path.join(root, SEGMENTS_DIR, seq + ".json")
    with _HELD_LOCK:
        held = _SEGMENTS.get(path)
        if held is not None:
            _SEGMENTS.move_to_end(path)
    if held is not None:
        # Kept, but only while it exists: one compaction dropped is not read from memory.
        if os.path.exists(path):
            return held
        with _HELD_LOCK:
            _SEGMENTS.pop(path, None)
        return None
    data = _read_json(path)
    if data is None:
        return None
    _check_version(path, data)
    with _HELD_LOCK:
        _SEGMENTS[path] = data
        while len(_SEGMENTS) > HELD_SEGMENTS:
            _SEGMENTS.popitem(last=False)
    return data


def _schema(root: str, schema_id: str) -> list:
    path = os.path.join(root, SCHEMAS_DIR, schema_id + ".json")
    with _HELD_LOCK:
        held = _SCHEMAS.get(path)
    if held is not None:
        return held
    data = _read_json(path)
    if data is None:
        raise FileNotFoundError(f"the table cache names schema {schema_id}, which is not in "
                                f"{os.path.dirname(path)}; clear the campaign's table cache")
    with _HELD_LOCK:
        _SCHEMAS[path] = data["fields"]
    return data["fields"]


def _listing(directory: str) -> List[str]:
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    return sorted(n[:-len(".json")] if n.endswith(".json") else n
                  for n in names if not n.startswith(".") and not n.endswith(".incoming"))


def _run_marks(root: str, run_key: str) -> str:
    config_name, _, run_id = run_key.rpartition("/")
    return os.path.join(root, RUNS_DIR, config_name, run_id)


def _live_path(root: str, run_key: str) -> str:
    config_name, _, run_id = run_key.rpartition("/")
    return os.path.join(root, LIVE_DIR, config_name, run_id + ".json")


def _live_keys(root: str) -> List[str]:
    keys = []
    base = os.path.join(root, LIVE_DIR)
    for config_name in _listing(base):
        for run_id in _listing(os.path.join(base, config_name)):
            keys.append(f"{config_name}/{run_id}")
    return keys


#: How often a reader lists the catalog again when a segment it listed is gone.
_RELISTS = 20


class _Relist(Exception):
    """A segment listed a moment ago is gone: compaction dropped it after committing what
    replaces it, so a new listing finds that."""


def _assemble(root: str, keys: Optional[Iterable[str]]) -> Tuple[dict, dict]:
    """The catalog under *root* as one manifest, and which segment each entry came from.

    *keys* ``None`` is every run; else only those runs' entries, with every campaign-wide
    entry. For one table and run the newest segment wins, and a live run's own entry wins
    over a segment committed before the session's last write. A listed segment that is gone
    by the time it is read is never skipped: the catalog is listed again. A mark that names it
    on that next listing too names nothing -- its segment was dropped before the mark was made,
    and the committer that made it commits again -- and is removed.
    """
    keys = None if keys is None else list(keys)
    gone = None
    for _attempt in range(_RELISTS):
        try:
            return _assemble_once(root, keys)
        except _Relist as relist:
            seq = relist.args[0]
            if seq == gone:
                for key in keys or []:
                    _unlink(os.path.join(_run_marks(root, key), seq))
                _unlink(os.path.join(root, CAMPAIGN_MARKS_DIR, seq))
            gone = seq
    raise RuntimeError(f"the table catalog under {root} kept changing while it was read; "
                       "read it again")


def _assemble_once(root: str, keys: Optional[List[str]]) -> Tuple[dict, dict]:
    if keys is None:
        seqs = _listing(os.path.join(root, SEGMENTS_DIR))
        wanted = None
        live_keys = _live_keys(root)
    else:
        wanted = set(keys)
        seqs = set(_listing(os.path.join(root, CAMPAIGN_MARKS_DIR)))
        for key in wanted:
            seqs.update(_listing(_run_marks(root, key)))
        seqs = sorted(seqs)
        live_keys = sorted(wanted)
    view = _empty()
    origin: Dict[tuple, str] = {}
    for seq in seqs:
        segment = _segment(root, seq)
        if segment is None:
            raise _Relist(seq)
        for table, entry in segment.get("tables", {}).items():
            for key, run in entry.get("runs", {}).items():
                if wanted is None or key in wanted:
                    view["tables"].setdefault(table, {"runs": {}})["runs"][key] = run
                    origin[(table, key)] = seq
            if "campaign" in entry:
                view["tables"].setdefault(table, {"runs": {}})["campaign"] = entry["campaign"]
                origin[(table, None)] = seq
    live_schemas = {}
    for key in live_keys:
        live = _read_json(_live_path(root, key))
        if live is None:
            continue
        for table, entry in live.get("tables", {}).items():
            run = entry.get("runs", {}).get(key)
            if run is None:
                continue
            seq = origin.get((table, key))
            if seq is None or (run.get("live") or 0) >= _seq_time(seq):
                view["tables"].setdefault(table, {"runs": {}})["runs"][key] = run
                origin[(table, key)] = LIVE_DIR
        live_schemas.update(live.get("schemas", {}))
    ids = set()
    for entry in view["tables"].values():
        ids.update(run["schema"] for run in entry["runs"].values() if run.get("schema"))
        if entry.get("campaign", {}).get("schema"):
            ids.add(entry["campaign"]["schema"])
    view["schemas"] = {i: live_schemas[i] if i in live_schemas else _schema(root, i)
                       for i in ids}
    return view, origin


def read_manifest(campaign_dir: str, keys: Optional[Iterable[str]] = None) -> dict:
    """The campaign's catalog as one manifest: per table and run, the files, their schema,
    the reason a run has none. *keys* (``config/run``) reads only those runs' entries, and
    what that costs is the runs', not the campaign's.

    The view returned is shared and must not be changed: a writer records into its own
    (:class:`FileCatalog`).
    """
    retire_earlier_cache(campaign_dir)
    root = cache_root(campaign_dir)
    if keys is not None:
        return _assemble(root, keys)[0]
    version = (tuple(_listing(os.path.join(root, SEGMENTS_DIR))),
               tuple(_stat(_live_path(root, key)) for key in _live_keys(root)))
    with _HELD_LOCK:
        held = _VIEWS.get(root)
        if held is not None and held[0] == version:
            return held[1]
    view = _assemble(root, None)[0]
    with _HELD_LOCK:
        _VIEWS[root] = (version, view)
    return view


def read_manifest_with_origin(campaign_dir: str) -> Tuple[dict, Dict[tuple, str]]:
    """The whole catalog (:func:`read_manifest`) and the segment each entry came from:
    ``{(table, run key): segment}``, ``(table, None)`` for a campaign-wide entry."""
    retire_earlier_cache(campaign_dir)
    return _assemble(cache_root(campaign_dir), None)


def entries_after(campaign_dir: str, table: str, since: Dict[str, str],
                  skip: Dict[str, str]) -> Dict[str, Tuple[str, dict]]:
    """``{run key: (segment, entry)}`` of the newest entry of *table* each run of *since*
    (``{run key: segment its entry came from}``) got in a segment committed after that one,
    other than the run's segment in *skip*: what a build committed meanwhile."""
    root = cache_root(campaign_dir)
    out: Dict[str, Tuple[str, dict]] = {}
    for key, then in since.items():
        for seq in reversed(_listing(_run_marks(root, key))):
            if seq == skip.get(key) or seq <= then:
                continue
            entry = ((_segment(root, seq) or {}).get("tables", {}).get(table, {})
                     .get("runs", {}).get(key))
            if entry is not None:
                out[key] = (seq, entry)
                break
    return out


def read_cache(root: str) -> dict:
    """The catalog of a cache directory other than a campaign's own -- a part's delivery."""
    return _assemble(root, None)[0]


def _stat(path: str) -> tuple:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return (path, None)
    return (path, st.st_ino, st.st_size, st.st_mtime_ns)


def _touch(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8"):
        pass


#: What a clear of the catalog writes anew: a commit started against an earlier one is of
#: tables the clear removed.
GENERATION = ".generation"


def generation(campaign_dir: str) -> str:
    """Which clearing of the campaign's catalog this is: a build reads it before it writes
    and commits only if it is still the same."""
    try:
        with open(os.path.join(cache_root(campaign_dir), GENERATION), encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""


@contextmanager
def _clear_guard(campaign_dir: str, exclusive: bool):
    """Held shared by every commit and exclusively by a clear, so a clear never removes a
    segment between its rename and its marks, nor a commit lands half in a cleared catalog."""
    root = cache_root(campaign_dir)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".clear.lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


#: Why a run's tables built while the catalog was cleared are not there.
CLEARED = ("the campaign's tables were cleared, or this run's build was taken for abandoned, while "
           "it was built; build them again")


class CatalogCleared(RuntimeError):
    """A commit refused because the catalog was cleared after its files were written, or its
    segment was taken for abandoned and dropped with them before it was marked."""

    def __init__(self, runs: List[str]):
        super().__init__(f"{CLEARED}: {', '.join(runs)}")
        self.runs = runs


def commit_segment(campaign_dir: str, fragment: dict,
                   since: Optional[str] = None) -> Optional[str]:
    """Add *fragment* -- entries in a manifest's shape -- to the campaign's catalog as a new
    segment; its name, or ``None`` for a fragment with no entry.

    No file that exists is written and no campaign-wide lock is taken: its schemas are
    stored once by content, the segment is renamed into place whole, then each run it holds
    is marked so a reader of that run finds it. *since* is the :func:`generation` the
    fragment's files were written in: when the catalog was cleared after that, the fragment
    is not committed, its files are removed, so no entry names a file the clear removed, and
    :class:`CatalogCleared` names its runs.
    """
    tables = {t: e for t, e in fragment.get("tables", {}).items()
              if e.get("runs") or "campaign" in e}
    if not tables:
        return None
    retire_earlier_cache(campaign_dir)
    with _clear_guard(campaign_dir, exclusive=False):
        if since is not None and generation(campaign_dir) != since:
            remove_files(campaign_dir, [f for entry in tables.values()
                                        for run in list(entry.get("runs", {}).values())
                                        + [entry.get("campaign") or {}]
                                        for f in run.get("files") or []])
            raise CatalogCleared(sorted({key for entry in tables.values()
                                         for key in entry.get("runs", {})}))
        return _commit_segment(campaign_dir, fragment, tables)


def _commit_segment(campaign_dir: str, fragment: dict, tables: dict) -> str:
    root = cache_root(campaign_dir)
    keys = sorted({key for entry in tables.values() for key in entry.get("runs", {})})
    campaign_wide = any("campaign" in entry for entry in tables.values())
    above = [seq for key in keys for seq in _listing(_run_marks(root, key))]
    if campaign_wide:
        above += _listing(os.path.join(root, CAMPAIGN_MARKS_DIR))
    schemas = fragment.get("schemas", {})
    used = set()
    for entry in tables.values():
        used.update(run["schema"] for run in entry.get("runs", {}).values()
                    if run.get("schema"))
        if entry.get("campaign", {}).get("schema"):
            used.add(entry["campaign"]["schema"])
    for schema_id in sorted(used):
        path = os.path.join(root, SCHEMAS_DIR, schema_id + ".json")
        if not os.path.exists(path):
            if schema_id not in schemas:
                raise KeyError(f"a segment names schema {schema_id} and does not carry it")
            _write_json(path, {"fields": schemas[schema_id]})
    seq = _new_seq(above)
    _write_json(os.path.join(root, SEGMENTS_DIR, seq + ".json"),
                {"version": CATALOG_VERSION, "tables": tables})
    for key in keys:
        _touch(os.path.join(_run_marks(root, key), seq))
    if campaign_wide:
        _touch(os.path.join(root, CAMPAIGN_MARKS_DIR, seq))
    if not os.path.exists(os.path.join(root, SEGMENTS_DIR, seq + ".json")):
        # Dropped between the rename and the marks -- this committer stalled past what a sweep
        # takes for abandoned: its marks name nothing, and they go. It commits again while the
        # files it names are there; the sweep took those too, then it built nothing that stays.
        for key in keys:
            _unlink(os.path.join(_run_marks(root, key), seq))
        _unlink(os.path.join(root, CAMPAIGN_MARKS_DIR, seq))
        files = [f for entry in tables.values()
                 for run in list(entry.get("runs", {}).values()) + [entry.get("campaign") or {}]
                 for f in run.get("files") or []]
        if all(os.path.exists(os.path.join(root, f)) for f in files):
            return _commit_segment(campaign_dir, fragment, tables)
        remove_files(campaign_dir, files)
        raise CatalogCleared(keys)
    for key in keys:
        _retire_abandoned(campaign_dir, key, [t for t, e in tables.items()
                                              if key in e.get("runs", {})])
    _commit_over_compaction(campaign_dir, tables, seq)
    return seq


def _same_build(compacted: dict, built: dict) -> bool:
    """Whether a compacted run entry is *built*'s, folded into a campaign file."""
    ignore = ("files", "compacted")
    return ({k: v for k, v in compacted.items() if k not in ignore}
            == {k: v for k, v in built.items() if k not in ignore})


def _commit_over_compaction(campaign_dir: str, tables: dict, seq: str) -> None:
    """Commit again what segment *seq* holds for a run that a compaction committed above it
    without having seen it.

    A segment is named before its runs are marked, and a compaction names its own above the
    marks it finds, so one that ran between the two holds the run as it was before this build
    and is read in its place. Once marked, this build looks: a newer segment holding the run
    compacted, from another build than this one, is such a compaction, and this build's entry
    is committed once more, above it.
    """
    root = cache_root(campaign_dir)
    again: Dict[str, dict] = {}
    for table, entry in tables.items():
        for key, run in entry.get("runs", {}).items():
            if run.get("compacted"):
                continue
            for newer in _listing(_run_marks(root, key)):
                if newer <= seq:
                    continue
                held = ((_segment(root, newer) or {}).get("tables", {}).get(table, {})
                        .get("runs", {}).get(key))
                if held is not None and held.get("compacted") and not _same_build(held, run):
                    again.setdefault(table, {"runs": {}})["runs"][key] = run
                    break
    if not again:
        return
    files = [f for entry in again.values() for run in entry["runs"].values()
             for f in run.get("files") or []]
    keys = sorted({key for entry in again.values() for key in entry["runs"]})

    def there() -> bool:
        return all(os.path.exists(os.path.join(root, f)) for f in files)

    # A sweep keeps this build's segment while it is young (:func:`_overtaken`); one that took
    # it for abandoned -- the build stalled past LIVE_STALE_S before it got here -- removed its
    # files, and an entry committed now would name files that are gone.
    if not there():
        raise CatalogCleared(keys)
    redone = commit_segment(campaign_dir, {"schemas": {}, "tables": again})
    if redone and not there():
        _drop(root, redone, _segment(root, redone))
        raise CatalogCleared(keys)


def _retire_abandoned(campaign_dir: str, run_key: str, tables: List[str]) -> None:
    """Drop the live entries of *tables* a session abandoned, now that a segment holds the
    run's tables, and the parts they named."""
    if not os.path.exists(_live_path(cache_root(campaign_dir), run_key)):
        return
    gone: List[str] = []
    with live_update(campaign_dir, run_key) as live:
        for table in tables:
            runs = live["tables"].get(table, {}).get("runs", {})
            entry = runs.get(run_key)
            if entry is not None and not live_owned(entry):
                runs.pop(run_key)
                gone.extend(entry.get("files") or [])
    remove_files(campaign_dir, gone)


def drop_superseded(campaign_dir: str) -> int:
    """Remove the segments none of whose entries a reader would take any more, with their
    marks and the files only they name; how many. Called after compaction, which supersedes
    the segments it folded.

    A segment committed while this runs is not looked at, so nothing new is lost. One named
    but not yet marked is being committed and stays -- unless it is older than
    :data:`LIVE_STALE_S`: then its committer died between the rename and the marks (or a clear
    did, part-way), no reader of its runs finds it, and it goes with its files. A committer
    that was only stalled finds its segment gone once it has marked it, removes those marks
    and reports its runs' tables not built (:class:`CatalogCleared`); a reader that meets a
    mark of a segment that stays gone removes the mark, and the run reads as without it. A
    young segment a compaction overtook before it was marked stays too, until its committer
    has committed it again above that compaction (:func:`_overtaken`).
    """
    root = cache_root(campaign_dir)
    with manifest_lock(campaign_dir):
        seqs = _listing(os.path.join(root, SEGMENTS_DIR))
        now = time.time()
        held = {seq: _segment(root, seq) for seq in seqs}
        abandoned = {seq for seq, segment in held.items()
                     if segment is not None and _not_marked(root, seq, segment)
                     and now - _seq_time(seq) > LIVE_STALE_S}
        doomed = list(abandoned)
        for seq in abandoned:
            _drop(root, seq, held[seq])
        view, origin = _assemble(root, None)
        winning = set(origin.values())
        for seq in seqs:
            segment = held[seq]
            if seq in winning or seq in abandoned:
                continue
            if segment is not None and (_not_marked(root, seq, segment)
                                        or _replacement_unmarked(root, segment, origin)
                                        or (now - _seq_time(seq) <= LIVE_STALE_S
                                            and _overtaken(view, origin, seq, segment))):
                continue
            _drop(root, seq, segment)
            doomed.append(seq)
        named = {f for entry in view.get("tables", {}).values()
                 for run in list(entry.get("runs", {}).values()) + [entry.get("campaign") or {}]
                 for f in run.get("files") or []}
        orphans = {f for seq in doomed for entry in (held[seq] or {}).get("tables", {}).values()
                   for run in list(entry.get("runs", {}).values()) + [entry.get("campaign") or {}]
                   for f in run.get("files") or [] if f not in named}
    remove_files(campaign_dir, sorted(orphans))
    return len(doomed)


def _drop(root: str, seq: str, segment: Optional[dict]) -> None:
    """Remove segment *seq* and every mark of it: the marks first, so no reader of a run
    lists a segment that is gone."""
    for entry in (segment or {}).get("tables", {}).values():
        for key in entry.get("runs", {}):
            _unlink(os.path.join(_run_marks(root, key), seq))
    _unlink(os.path.join(root, CAMPAIGN_MARKS_DIR, seq))
    _unlink(os.path.join(root, SEGMENTS_DIR, seq + ".json"))


def _not_marked(root: str, seq: str, segment: dict) -> bool:
    """Whether segment *seq* is still being committed: renamed into place, its runs -- or its
    campaign-wide entries -- not yet all marked. Its committer has yet to look whether
    something newer holds them."""
    for entry in segment.get("tables", {}).values():
        for key in entry.get("runs", {}):
            if not os.path.exists(os.path.join(_run_marks(root, key), seq)):
                return True
        if "campaign" in entry and not os.path.exists(
                os.path.join(root, CAMPAIGN_MARKS_DIR, seq)):
            return True
    return False


def _overtaken(view: dict, origin: Dict[tuple, str], seq: str, segment: dict) -> bool:
    """Whether a run entry segment *seq* holds is read from a newer compaction of another
    build: one that ran between this segment's rename and its marks. Its committer commits
    the entry again above it (:func:`_commit_over_compaction`), and until then the files it
    names are named by no entry a reader takes."""
    for table, entry in segment.get("tables", {}).items():
        for key, run in entry.get("runs", {}).items():
            winner = origin.get((table, key))
            held = view.get("tables", {}).get(table, {}).get("runs", {}).get(key)
            if (not run.get("compacted") and winner not in (None, LIVE_DIR) and winner > seq
                    and held is not None and held.get("compacted")
                    and not _same_build(held, run)):
                return True
    return False


def _replacement_unmarked(root: str, segment: dict, origin: Dict[tuple, str]) -> bool:
    """Whether an entry *segment* holds is taken from a segment not yet marked for it: a
    committer renames its segment into place before it marks it, and a reader of one run finds
    a segment by its marks, so until then the earlier segment is what that reader reads."""
    for table, entry in segment.get("tables", {}).items():
        for key in entry.get("runs", {}):
            winner = origin.get((table, key))
            if winner not in (None, LIVE_DIR) and not os.path.exists(
                    os.path.join(_run_marks(root, key), winner)):
                return True
        if "campaign" in entry:
            winner = origin.get((table, None))
            if winner is not None and not os.path.exists(
                    os.path.join(root, CAMPAIGN_MARKS_DIR, winner)):
                return True
    return False


def remove_unchanged(campaign_dir: str, files: Dict[str, int]) -> List[str]:
    """Remove *files* (``{path relative to the cache root: inode}``) that are still the file of
    that inode; the ones left. A build takes no lock of the catalog's, so one can write a run's
    file at the same path after compaction read it: that file is a new one, and stays.
    """
    root = cache_root(campaign_dir)
    kept = []
    for rel, inode in files.items():
        path = os.path.join(root, rel)
        aside = f"{path}.{uuid.uuid4().hex[:8]}.dropping"
        try:
            os.rename(path, aside)
        except FileNotFoundError:
            continue
        if os.stat(aside).st_ino == inode:
            os.unlink(aside)
            continue
        # A build's file: put back unless a newer one took its place meanwhile.
        try:
            os.link(aside, path)
        except FileExistsError:
            pass
        os.unlink(aside)
        kept.append(rel)
    return kept


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def clear_catalog(campaign_dir: str) -> None:
    """Remove every table and the catalog that names them; the caller holds
    :func:`manifest_lock`.

    Between commits, never during one, and in a new :func:`generation`, so a build that wrote
    its files before the clear commits nothing of them after it. The marks go before the
    segments they name, so a reader sees a run's entries or none, never a mark of nothing.
    """
    root = cache_root(campaign_dir)
    with _clear_guard(campaign_dir, exclusive=True):
        with open(os.path.join(root, GENERATION), "w", encoding="utf-8") as fh:
            fh.write(uuid.uuid4().hex)
        for name in (RUNS_DIR, CAMPAIGN_MARKS_DIR, LIVE_DIR, SEGMENTS_DIR, SCHEMAS_DIR,
                     TABLES_DIR):
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
        _unlink(os.path.join(root, LEGACY_MANIFEST))
    with _HELD_LOCK:
        _VIEWS.pop(root, None)


# -- a live run's own entries -----------------------------------------------------------------

def read_live(campaign_dir: str, run_key: str) -> dict:
    """The entries a live session holds for *run_key*, in a manifest's shape."""
    live = _read_json(_live_path(cache_root(campaign_dir), run_key))
    return live if live is not None else _empty()


@contextmanager
def live_update(campaign_dir: str, run_key: str):
    """The live entries of one run, read, changed by the caller and written whole.

    Only the session following the run writes them, so the file is one run's and its size
    does not grow with the campaign. Emptied, it is removed.
    """
    root = cache_root(campaign_dir)
    path = _live_path(root, run_key)
    with _flocked(_lock_path(campaign_dir, run_key, ".live.lock")):
        live = read_live(campaign_dir, run_key)
        yield live
        if any(e.get("runs") for e in live.get("tables", {}).values()):
            _write_json(path, live)
        else:
            _unlink(path)


def committed_since(campaign_dir: str, run_key: str, tables: Iterable[str],
                    since: float) -> List[str]:
    """The *tables* of *run_key* a segment committed after *since* (epoch seconds) holds: a
    build that took over the run from a session whose stamp went stale."""
    root = cache_root(campaign_dir)
    tables = set(tables)
    taken = set()
    for seq in _listing(_run_marks(root, run_key)):
        if _seq_time(seq) <= since:
            continue
        segment = _segment(root, seq) or {}
        taken.update(t for t, e in segment.get("tables", {}).items()
                     if t in tables and run_key in e.get("runs", {}))
    return sorted(taken)


# -- writing into the catalog -----------------------------------------------------------------

def _identities(manifest: dict) -> Dict[tuple, int]:
    out = {}
    for table, entry in manifest.get("tables", {}).items():
        for key, run in entry.get("runs", {}).items():
            out[(table, key)] = id(run)
        if "campaign" in entry:
            out[(table, None)] = id(entry["campaign"])
    return out


def changed_entries(manifest: dict, before: Dict[tuple, int]) -> dict:
    """The entries of *manifest* recorded since *before* (:func:`_identities`), with their
    schemas, as a fragment. A record replaces an entry rather than changing it, so an entry
    that is not the object it was is a new one."""
    out = _empty()
    used = set()
    for table, entry in manifest.get("tables", {}).items():
        for key, run in entry.get("runs", {}).items():
            if before.get((table, key)) != id(run):
                out["tables"].setdefault(table, {"runs": {}})["runs"][key] = run
                if run.get("schema"):
                    used.add(run["schema"])
        whole = entry.get("campaign")
        if whole is not None and before.get((table, None)) != id(whole):
            out["tables"].setdefault(table, {"runs": {}})["campaign"] = whole
            if whole.get("schema"):
                used.add(whole["schema"])
    out["schemas"] = {i: manifest["schemas"][i] for i in used}
    return out


class FileCatalog:
    """The campaign's catalog as a build records into it: one run at a time.

    A build names the run it turns to (:meth:`focus`, holding that run's lock), reads and
    records that run's entries in memory, and :meth:`commit` adds what it recorded as one
    segment -- before it lets go of the run's lock, so a second build of the run waiting on
    it finds the entries current. Files an entry stops naming are removed after that.
    """

    def __init__(self, campaign_dir: str):
        self.campaign_dir = campaign_dir
        self._key: Optional[str] = None
        self._work: Optional[dict] = None
        self._before: Dict[tuple, int] = {}
        self._superseded: List[str] = []
        self._generation = ""

    def focus(self, run_key: str) -> None:
        if self._key == run_key:
            return
        self.commit()
        self._key = run_key
        self._generation = generation(self.campaign_dir)
        self._work = run_fragment(read_manifest(self.campaign_dir, keys=[run_key]), run_key)
        self._before = _identities(self._work)

    def read(self) -> dict:
        if self._work is None:
            raise RuntimeError("a build reads the catalog of the run it named (focus)")
        return self._work

    @contextmanager
    def update(self):
        yield self.read()

    def discard(self, rel_paths: Iterable[str]) -> None:
        self._superseded.extend(rel_paths)

    def commit(self) -> bool:
        """Commit what the run recorded; ``False`` when a clear since refused it."""
        committed = True
        if self._work is not None:
            try:
                commit_segment(self.campaign_dir, changed_entries(self._work, self._before),
                               since=self._generation)
            except CatalogCleared:
                committed = False
            else:
                remove_files(self.campaign_dir, self._superseded)
        self._key, self._work, self._before, self._superseded = None, None, {}, []
        return committed


class RunCatalog:
    """One run's entries, held in memory while a worker builds that run.

    A bulk build hands each worker the entries of its own run (:func:`run_fragment`) and
    commits what comes back (:meth:`changed`) as a segment per run, so reading one run reads
    that run's entries whichever way it was built. A build reads and writes only its own run's
    entries, which is what makes the split safe. Files an entry stops naming are kept until
    the segment is committed.
    """

    def __init__(self, manifest: dict):
        self.manifest = manifest
        self.superseded: List[str] = []
        self._before = _identities(manifest)

    def focus(self, run_key: str) -> None:
        pass

    def read(self) -> dict:
        return self.manifest

    @contextmanager
    def update(self):
        yield self.manifest

    def discard(self, rel_paths: Iterable[str]) -> None:
        self.superseded.extend(rel_paths)

    def commit(self) -> bool:
        return True                     # the bulk build's parent commits

    def changed(self) -> dict:
        """What the build recorded, as a fragment to commit."""
        return changed_entries(self.manifest, self._before)


def run_fragment(manifest: dict, run_key: str) -> dict:
    """The part of *manifest* one run's build reads: its entries in every table, their
    schemas, and the campaign file an entry of it was compacted into."""
    tables = {}
    schemas = manifest.get("schemas", {})
    used = {}
    for table, entry in manifest.get("tables", {}).items():
        run = entry.get("runs", {}).get(run_key)
        if run is not None:
            tables[table] = {"runs": {run_key: run}}
            if run.get("compacted") and entry.get("campaign"):
                tables[table]["campaign"] = entry["campaign"]
            if run.get("schema") in schemas:
                used[run["schema"]] = schemas[run["schema"]]
    return {"version": CATALOG_VERSION, "schemas": used, "tables": tables}


def merge_fragments(manifest: dict, fragments: Iterable[dict]) -> None:
    """Enter the entries of *fragments* in *manifest*: a run's entry replaces the one
    *manifest* has, a campaign entry the table's, and the rest is left as it is."""
    for fragment in fragments:
        manifest.setdefault("schemas", {}).update(fragment.get("schemas", {}))
        for table, entry in fragment.get("tables", {}).items():
            target = manifest.setdefault("tables", {}).setdefault(table, {"runs": {}})
            target["runs"].update(entry.get("runs", {}))
            if "campaign" in entry:
                target["campaign"] = entry["campaign"]


def _schema_id(manifest: dict, schema: pa.Schema) -> str:
    """The id *schema* is stored under in *manifest*: one copy per distinct schema, not per run."""
    fields = [[f.name, str(f.type)] for f in schema]
    key = hashlib.sha1(json.dumps(fields).encode()).hexdigest()[:16]
    manifest.setdefault("schemas", {})[key] = fields
    return key


def schema_of(manifest: dict, entry: dict) -> List[List[str]]:
    """``[[column, type], ...]`` of one run's entry; ``[]`` for a run with nothing for it."""
    key = entry.get("schema")
    return manifest.get("schemas", {}).get(key, []) if key else []


def record_run_table(manifest: dict, table: str, run_key: str, *, files: List[str], rows: int,
                     schema: pa.Schema, sources: dict, complete: bool,
                     live: Optional[float] = None, reason: Optional[str] = None) -> List[str]:
    """Enter one run's contribution to *table* in *manifest* (in memory).

    *files* are every file the run's table is made of: its one finished file, or the parts
    written so far. *live* is the epoch time the session writing those parts last wrote, or
    ``None`` for an entry nobody is appending to. *reason* says why the rows are not all the
    recording holds (a topic that stopped decoding), which a reader reports beside them.
    Returns the files the entry named before and no longer does, for the caller to remove
    once the entry is committed.
    """
    entry = manifest["tables"].setdefault(table, {"runs": {}})
    before = entry["runs"].get(run_key) or {}
    record = {
        "files": files,
        "rows": rows,
        "schema": _schema_id(manifest, schema),
        "sources": sources,
        "complete": complete,
        "decoder": __version__,
        "contract": DATA_CONTRACT,
    }
    if reason is not None:
        record["reason"] = reason
    if live is not None:
        record["live"] = live
    entry["runs"][run_key] = record
    return [f for f in before.get("files") or [] if f not in files]


def written_here(entry: Optional[dict]) -> bool:
    """Whether *entry* was written by this decoder under the contract it follows now.

    Two versions of the decoder can carry one package version -- every build of a branch
    does -- so the contract number is checked beside it: a table laid out under another
    contract is not the table a reader was promised, whatever version wrote it. An entry
    that fails this is built again, never read as current.
    """
    return bool(entry) and (entry.get("decoder") == __version__
                            and entry.get("contract") == DATA_CONTRACT)


def live_owned(entry: Optional[dict], now: Optional[float] = None) -> bool:
    """Whether a session is writing *entry* in parts right now (its ``live`` is fresh).

    Such an entry is left to that session: a build that replaced it whole would race the
    parts it is appending. An entry whose stamp is older than :data:`LIVE_STALE_S` was
    abandoned (the session died) and is anyone's to rebuild.
    """
    if not entry or entry.get("live") is None:
        return False
    return (now if now is not None else time.time()) - entry["live"] < LIVE_STALE_S


def campaign_table_path(table: str) -> str:
    """The file a campaign-level table lives in, relative to the cache root."""
    return os.path.join(TABLES_DIR, table, "_campaign.parquet")


def record_campaign_table(manifest: dict, table: str, *, files: List[str], rows: int,
                          schema: pa.Schema, sources: dict, runs: Optional[int] = None,
                          compacted: bool = False) -> None:
    """Enter a table written for the whole campaign at once in *manifest* (in memory).

    Its rows carry ``config_name`` and ``run_id`` like any table's, so a reader scoped to one
    run reads that run's rows of it. Such a table is served whole and never built per run.
    *runs* is how many runs it holds rows for, where the writer knows.

    *compacted* says it holds runs' files merged into it (:mod:`robovast_decode.compact`); those
    runs' entries stay, marked ``compacted``, and keep saying what was built from what -- they,
    not a list here, say which runs it holds, so the entry's size does not grow with the
    campaign. A run whose entry is written again after that has its own files, and a reader
    takes that run's rows from them rather than from this file.
    """
    entry = manifest["tables"].setdefault(table, {"runs": {}})
    entry["campaign"] = {
        "files": files,
        "rows": rows,
        "runs": runs,
        "schema": _schema_id(manifest, schema),
        "sources": sources,
        "complete": True,
        "decoder": __version__,
        "contract": DATA_CONTRACT,
    }
    if compacted:
        entry["campaign"]["compacted"] = True


def read_run_table(campaign_dir: str, manifest: dict, table: str,
                   run_key: str) -> Optional[pa.Table]:
    """The rows *table* holds for the run *run_key*: from the run's own files, or from the
    campaign file its entry was compacted into; ``None`` when it has none."""
    entry = manifest.get("tables", {}).get(table, {})
    run = entry.get("runs", {}).get(run_key) or {}
    root = cache_root(campaign_dir)
    if run.get("compacted"):
        config_name, _, run_id = run_key.rpartition("/")
        parts = [pq.read_table(os.path.join(root, rel),
                               filters=[("config_name", "=", config_name),
                                        ("run_id", "=", int(run_id))])
                 for rel in (entry.get("campaign") or {}).get("files") or []]
    else:
        parts = [pq.read_table(os.path.join(root, rel)) for rel in run.get("files") or []]
    if not parts:
        return None
    return pa.concat_tables(parts, promote_options="permissive")


def compacted_runs(manifest: dict, table: str) -> set:
    """The run keys whose rows of *table* are read from its campaign file: compacted into it,
    and not written again since."""
    entry = manifest.get("tables", {}).get(table, {})
    if not (entry.get("campaign") or {}).get("compacted"):
        return set()
    return {key for key, run in entry.get("runs", {}).items() if run.get("compacted")}


def record_run_absent(manifest: dict, table: str, run_key: str, *, sources: dict,
                      complete: bool, reason: Optional[str] = None, known: bool = False,
                      live: Optional[float] = None) -> List[str]:
    """Enter that a run has no rows for *table*: it recorded nothing for it, or *reason*.

    Recorded, not left out, so that asking again for a finished run's table costs a lookup
    rather than another look at its recordings; *reason* is why a build failed, which a
    reader reports beside its answer. *known* says the run's records can give the table and
    it came out empty, as against a table this run never had. *live* is the stamp of a
    watcher that derives the table whole as the run goes and found no rows yet, so the
    entry stays its own. Returns the files the entry named before, for the caller to remove
    once the entry is committed.
    """
    entry = manifest["tables"].setdefault(table, {"runs": {}})
    before = entry["runs"].get(run_key) or {}
    record = {
        "files": [],
        "rows": 0,
        "schema": None,
        "sources": sources,
        "complete": complete,
        "decoder": __version__,
        "contract": DATA_CONTRACT,
        "reason": reason,
        "known": known or reason is not None,
    }
    if live is not None:
        record["live"] = live
    entry["runs"][run_key] = record
    return list(before.get("files") or [])


__all__ = ["CACHE_DIR", "CAMPAIGN_MARKS_DIR", "CATALOG_DIRS", "CATALOG_VERSION", "CLEARED",
           "CONTEXT_COLUMNS", "CatalogCleared", "FileCatalog", "LIVE_DIR", "LIVE_STALE_S",
           "RunCatalog", "SCHEMAS_DIR", "SEGMENTS_DIR", "TableBuffer", "cache_root",
           "campaign_table_path", "changed_entries", "clear_catalog", "commit_segment",
           "committed_since", "compacted_runs", "drop_superseded", "entries_after", "fixed",
           "generation", "leading_then_sorted", "live_owned", "live_update", "manifest_lock",
           "merge_fragments", "read_cache", "read_live", "read_manifest",
           "read_manifest_with_origin", "record_campaign_table", "record_run_absent",
           "record_run_table", "remove_files", "remove_unchanged", "retire_earlier_cache",
           "run_fragment", "run_lock", "run_part_path", "run_table_path", "schema_of",
           "write_table", "written_here"]
