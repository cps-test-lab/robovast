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
entries cost, whatever the campaign holds, and takes that run's lock, not the campaign's. For
one table and run the newest segment wins. Each run is marked with the segments that hold it,
so a reader of one run reads those and the few that hold campaign-wide entries -- not every
run's. Schemas are stored once by content. Readers build their views from the catalog and
never from a directory listing of tables, so a reader that arrives while a table is being
rewritten sees the old set or the new one, never a mixture: files are written first, then the
segment that names them is renamed into place. Compaction commits its tables' files in a
campaign-wide segment and each run it folded in one segment of the run's own, then drops those
nothing is read from any more (:func:`drop_superseded`). Who may change what, under which
lock, is the architecture docs' table of the catalog's actors; :func:`commit_segment` takes
the locks of what it commits itself.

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
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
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
#: Each run's head: the newest segment committed for it (:func:`head`).
HEADS_DIR = "heads"
CATALOG_DIRS = (SEGMENTS_DIR, SCHEMAS_DIR, RUNS_DIR, CAMPAIGN_MARKS_DIR, HEADS_DIR)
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


#: The locks this thread holds, by path, and how often it entered each: every lock of the
#: catalog is re-entrant within a thread, so a commit takes the locks of what it commits
#: whether or not its caller already holds them.
_HELD_FLOCKS = threading.local()


@contextmanager
def _flocked(path: str, shared: bool = False, blocking: bool = True):
    """Hold the lock file *path*, across threads and processes; yields whether it is held.

    Re-entrant within a thread. *blocking* ``False`` yields ``False`` at once when another
    holds it.
    """
    held = getattr(_HELD_FLOCKS, "paths", None)
    if held is None:
        held = _HELD_FLOCKS.paths = {}
    if path in held:
        if held[path][1] and not shared:
            raise RuntimeError(f"{path} is held shared by this thread and cannot be taken whole")
        held[path][0] += 1
        try:
            yield True
        finally:
            held[path][0] -= 1
        return
    with open(path, "a+", encoding="utf-8") as fh:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(fh, mode if blocking else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            got = False
        else:
            got = True
            held[path] = [1, shared]
        try:
            yield got
        finally:
            if got:
                del held[path]
                fcntl.flock(fh, fcntl.LOCK_UN)


def _holds(path: str) -> bool:
    return path in (getattr(_HELD_FLOCKS, "paths", None) or {})


def _manifest_lock_path(campaign_dir: str) -> str:
    root = cache_root(campaign_dir)
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, ".lock")


@contextmanager
def manifest_lock(campaign_dir: str):
    """The catalog lock: serialises what changes the campaign's catalog as a whole --
    compaction, merging parts, a campaign-wide table, the sweep, a clear -- across processes.
    A build never takes it. Taken before any run's lock (:ref:`catalog-protocol` in the
    architecture docs)."""
    with _flocked(_manifest_lock_path(campaign_dir)):
        yield


def _lock_path(campaign_dir: str, run_key: str, suffix: str) -> str:
    root = os.path.join(cache_root(campaign_dir), ".locks")
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, run_key.replace(os.sep, "__") + suffix)


@contextmanager
def run_lock(campaign_dir: str, run_key: str, blocking: bool = True):
    """A run's lock: held by whatever commits the run's entries, or moves into place or
    deletes a file they name. Yields whether it is held (always, when *blocking*).

    A build holds it from reading the run's catalog to committing what it built, so a second
    build of the run waiting on it finds the first's entries current, and nothing removes a
    file the build read while it runs. Runs lock separately, so building one run does not
    wait for another.
    """
    with _flocked(_lock_path(campaign_dir, run_key, ".lock"), blocking=blocking) as got:
        yield got


_SEQ = re.compile(r"\d{20}-[0-9a-f]{8}")


def _head_path(campaign_dir: str, run_key: Optional[str]) -> str:
    """Where *run_key*'s head is kept, with the catalog it belongs to: what carries the
    catalog -- a download, a delivered part -- carries the heads too."""
    root = os.path.join(cache_root(campaign_dir), HEADS_DIR)
    if run_key is None:
        return os.path.join(root, ".campaign")
    config_name, _, run_id = run_key.rpartition("/")
    return os.path.join(root, config_name, run_id)


def head(campaign_dir: str, run_key: Optional[str]) -> str:
    """The newest segment committed for *run_key* (``None``: for a campaign-wide entry), as
    its committer wrote it in place under the run's lock (the catalog lock); ``""`` before the
    first, ``"?"`` when it cannot be read whole. Read by name under that lock, it is current
    where a directory listing may not be yet, so what deletes or replaces a run's entries
    goes by it and not by a listing alone."""
    try:
        with open(_head_path(campaign_dir, run_key), encoding="utf-8") as fh:
            text = fh.read().strip()
    except FileNotFoundError:
        return ""
    return text if not text or _SEQ.fullmatch(text) else "?"


def _set_head(campaign_dir: str, run_key: Optional[str], seq: str) -> None:
    path = _head_path(campaign_dir, run_key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(seq)


def _listed_head(root: str, run_key: Optional[str]) -> str:
    """The newest segment a listing of *run_key*'s marks shows."""
    marks = (_listing(os.path.join(root, CAMPAIGN_MARKS_DIR)) if run_key is None
             else _listing(_run_marks(root, run_key)))
    return marks[-1] if marks else ""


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
    by the time it is read is not skipped at once: the catalog is listed again, since a
    segment is dropped only after its marks. One still listed and still gone on that next
    listing names nothing -- what a copy of a catalog taken while it changed can hold -- and
    is passed over.
    """
    keys = None if keys is None else list(keys)
    gone: set = set()
    absent: set = set()
    for _attempt in range(_RELISTS):
        try:
            return _assemble_once(root, keys, absent)
        except _Relist as relist:
            seq = relist.args[0]
            if seq in gone:
                absent.add(seq)
            gone.add(seq)
    raise RuntimeError(f"the table catalog under {root} kept changing while it was read; "
                       "read it again")


def _assemble_once(root: str, keys: Optional[List[str]],
                   absent: frozenset = frozenset()) -> Tuple[dict, dict]:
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
        if seq in absent:
            continue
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
    and commits only if it is still the same. Read holding the clear guard, so never while a
    clear is under way: a clear writes it anew once it has removed everything."""
    with _clear_guard(campaign_dir, exclusive=False):
        try:
            with open(os.path.join(cache_root(campaign_dir), GENERATION),
                      encoding="utf-8") as fh:
                return fh.read().strip()
        except FileNotFoundError:
            return ""


@contextmanager
def _clear_guard(campaign_dir: str, exclusive: bool):
    """Held shared by every commit and whole by a clear, so a clear never removes a segment
    between its rename and its marks, nor a commit lands half in a cleared catalog."""
    root = cache_root(campaign_dir)
    os.makedirs(root, exist_ok=True)
    with _flocked(os.path.join(root, ".clear.lock"), shared=not exclusive):
        yield


#: Why a run's tables built while the catalog was cleared are not there.
CLEARED = "the campaign's tables were cleared while it was built; build them again"


class CatalogCleared(RuntimeError):
    """A commit refused because the catalog was cleared after its files were written."""

    def __init__(self, runs: List[str]):
        super().__init__(f"{CLEARED}: {', '.join(runs)}")
        self.runs = runs


def _files(tables: dict) -> List[str]:
    return [f for entry in tables.values()
            for run in list(entry.get("runs", {}).values()) + [entry.get("campaign") or {}]
            for f in run.get("files") or []]


@contextmanager
def committing(campaign_dir: str, since: str, files: Iterable[str] = (),
               runs: Iterable[str] = ()):
    """Hold the clear guard while what was written in generation *since* is moved into place
    and committed: a clear waits for it, and one that came first refuses it -- *files*
    (relative to the cache root) are removed and :class:`CatalogCleared` names *runs*."""
    with _clear_guard(campaign_dir, exclusive=False):
        if generation(campaign_dir) != since:
            remove_files(campaign_dir, files)
            raise CatalogCleared(sorted(set(runs)))
        yield


def commit_segment(campaign_dir: str, fragment: dict, since: str) -> List[str]:
    """Add *fragment* -- entries in a manifest's shape -- to the campaign's catalog; the
    names of the segments it took, none for a fragment with no entry.

    Its campaign-wide entries go first, in a segment of their own, under the catalog lock;
    then each run's entries in a segment of that run's, under the run's lock. No file that
    exists is written: schemas are stored once by content, a segment is renamed into place
    whole, then the runs it holds are marked so a reader of one finds it. *since* is the
    :func:`generation` the fragment's files were written in: when the catalog was cleared
    after that, what is left is not committed, its files are removed, so no entry names a
    file the clear removed, and :class:`CatalogCleared` names its runs.
    """
    tables = {t: e for t, e in fragment.get("tables", {}).items()
              if e.get("runs") or "campaign" in e}
    if not tables:
        return []
    retire_earlier_cache(campaign_dir)
    schemas = fragment.get("schemas", {})
    wide = {t: {"runs": {}, "campaign": e["campaign"]} for t, e in tables.items()
            if "campaign" in e}
    by_run: Dict[str, dict] = {}
    for table, entry in tables.items():
        for key, run in entry.get("runs", {}).items():
            by_run.setdefault(key, {})[table] = {"runs": {key: run}}
    names: List[str] = []
    left = dict(by_run)
    try:
        if wide:
            with manifest_lock(campaign_dir), committing(campaign_dir, since, _files(wide)):
                names.append(_commit_segment(campaign_dir, wide, schemas))
        for key in sorted(by_run):
            with run_lock(campaign_dir, key), committing(campaign_dir, since):
                names.append(_commit_segment(campaign_dir, by_run[key], schemas))
            left.pop(key)
    except CatalogCleared:
        remove_files(campaign_dir, [f for held in left.values() for f in _files(held)])
        raise CatalogCleared(sorted(left)) from None
    return names


def _commit_segment(campaign_dir: str, tables: dict, schemas: dict) -> str:
    """One segment of *tables*: one run's entries, or only campaign-wide ones; the caller
    holds that run's lock or the catalog lock, and the clear guard."""
    root = cache_root(campaign_dir)
    keys = sorted({key for entry in tables.values() for key in entry.get("runs", {})})
    campaign_wide = any("campaign" in entry for entry in tables.values())
    above = [seq for key in keys for seq in _listing(_run_marks(root, key))]
    above += [head(campaign_dir, key) for key in keys]
    if campaign_wide:
        above += _listing(os.path.join(root, CAMPAIGN_MARKS_DIR))
        above.append(head(campaign_dir, None))
    above = [seq for seq in above if _SEQ.fullmatch(seq)]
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
    # Last, once marked: a head above every listed mark is a commit that did not finish.
    for key in keys:
        _set_head(campaign_dir, key, seq)
    if campaign_wide:
        _set_head(campaign_dir, None, seq)
    for key in keys:
        _retire_abandoned(campaign_dir, key, [t for t, e in tables.items()
                                              if key in e.get("runs", {})])
    return seq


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

    Each segment is looked at holding the catalog lock and the locks of the runs it holds,
    and is dropped and its files deleted under those same locks, so no committer is between
    its segment and its marks, nor finds files a dropped segment named. A segment whose run's
    lock another holds -- a build under way -- waits for the next sweep. No decision rests on
    a listing alone: a run's listed newest mark must be its :func:`head`, read by name, or
    its segments wait for the next sweep. Then a segment goes once no reader of its runs takes
    an entry from it: superseded, or never marked because its committer died between its
    rename and its marks, whether or not the run was committed again since.
    """
    root = cache_root(campaign_dir)
    dropped = 0
    with manifest_lock(campaign_dir):
        for seq in _listing(os.path.join(root, SEGMENTS_DIR)):
            segment = _segment(root, seq)
            if segment is None:
                continue
            keys = sorted({key for entry in segment.get("tables", {}).values()
                           for key in entry.get("runs", {})})
            wide = any("campaign" in entry for entry in segment.get("tables", {}).values())
            with ExitStack() as stack:
                if not all(stack.enter_context(run_lock(campaign_dir, key, blocking=False))
                           for key in keys):
                    continue
                heads = {key: head(campaign_dir, key) for key in keys}
                if wide or not keys:
                    heads[None] = head(campaign_dir, None)
                if any(_listed_head(root, key) != at for key, at in heads.items()):
                    continue                    # a listing behind its run's head: later
                # Newer than a run's head and not marked: its committer died before it
                # finished. Anything else goes only once no reader of its runs takes an entry
                # from it -- an unmarked one never had a reader, and a marked one a stale
                # lookup missed is in the listing, which matches the head.
                abandoned = (_not_marked(root, seq, segment)
                             and any(seq > at for at in heads.values()))
                if not abandoned and seq in _assemble(root, keys)[1].values():
                    continue
                _drop(root, seq, segment)
                view = _assemble(root, keys)[0]
                named = set(_files(view.get("tables", {})))
                remove_files(campaign_dir, sorted(
                    f for f in _files(segment.get("tables", {})) if f not in named))
                dropped += 1
    return dropped


def _drop(root: str, seq: str, segment: Optional[dict]) -> None:
    """Remove segment *seq* and every mark of it: the marks first, so no reader of a run
    lists a segment that is gone."""
    for entry in (segment or {}).get("tables", {}).values():
        for key in entry.get("runs", {}):
            _unlink(os.path.join(_run_marks(root, key), seq))
    _unlink(os.path.join(root, CAMPAIGN_MARKS_DIR, seq))
    _unlink(os.path.join(root, SEGMENTS_DIR, seq + ".json"))


def _not_marked(root: str, seq: str, segment: dict) -> bool:
    """Whether segment *seq* is renamed into place and its runs -- or its campaign-wide
    entries -- not yet all marked."""
    for entry in segment.get("tables", {}).values():
        for key in entry.get("runs", {}):
            if not os.path.exists(os.path.join(_run_marks(root, key), seq)):
                return True
        if "campaign" in entry and not os.path.exists(
                os.path.join(root, CAMPAIGN_MARKS_DIR, seq)):
            return True
    return False


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def clear_catalog(campaign_dir: str) -> None:
    """Remove every table and the catalog that names them, holding the catalog lock.

    Between commits, never during one, and in a new :func:`generation`, so a build that wrote
    its files before the clear commits nothing of them after it. The marks go before the
    segments they name, so a reader sees a run's entries or none, never a mark of nothing.
    """
    root = cache_root(campaign_dir)
    with manifest_lock(campaign_dir), _clear_guard(campaign_dir, exclusive=True):
        for name in (RUNS_DIR, CAMPAIGN_MARKS_DIR, LIVE_DIR, SEGMENTS_DIR, SCHEMAS_DIR,
                     HEADS_DIR, TABLES_DIR):
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
        _unlink(os.path.join(root, LEGACY_MANIFEST))
        # Last: whoever reads the new generation started after everything was removed.
        with open(os.path.join(root, GENERATION), "w", encoding="utf-8") as fh:
            fh.write(uuid.uuid4().hex)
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
    seqs = set(_listing(_run_marks(root, run_key)))
    newest = head(campaign_dir, run_key)
    if _SEQ.fullmatch(newest):
        seqs.add(newest)            # read by name: a listing may lag the newest commit
    for seq in sorted(seqs):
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
        if not _holds(_lock_path(self.campaign_dir, run_key, ".lock")):
            raise RuntimeError(f"a build reads the catalog of {run_key} holding its lock")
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
                with run_lock(self.campaign_dir, self._key):
                    commit_segment(self.campaign_dir, changed_entries(self._work, self._before),
                                   since=self._generation)
                    # A file the run's live entries name now stays: a session whose stamp was
                    # stale when this build read it may have written again since, and only
                    # the retirement of an abandoned entry, under the live lock, removes its
                    # parts.
                    with _flocked(_lock_path(self.campaign_dir, self._key, ".live.lock")):
                        live = read_live(self.campaign_dir, self._key)
                        held = set(_files(live.get("tables", {})))
                        remove_files(self.campaign_dir,
                                     [f for f in self._superseded if f not in held])
            except CatalogCleared:
                committed = False
        self._key, self._work, self._before, self._superseded = None, None, {}, []
        return committed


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
           "CONTEXT_COLUMNS", "CatalogCleared", "FileCatalog", "HEADS_DIR", "LIVE_DIR",
           "LIVE_STALE_S",
           "SCHEMAS_DIR", "SEGMENTS_DIR", "TableBuffer", "cache_root",
           "campaign_table_path", "changed_entries", "clear_catalog", "commit_segment",
           "committed_since", "committing", "compacted_runs", "drop_superseded", "fixed",
           "generation", "head", "leading_then_sorted", "live_owned", "live_update",
           "manifest_lock", "merge_fragments", "read_cache", "read_live", "read_manifest",
           "read_manifest_with_origin", "record_campaign_table", "record_run_absent",
           "record_run_table", "remove_files", "retire_earlier_cache",
           "run_fragment", "run_lock", "run_part_path", "run_table_path", "schema_of",
           "write_table", "written_here"]
