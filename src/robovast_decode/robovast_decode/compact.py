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

"""A finished campaign's tables, one file each.

A table is built one file per run, which is what lets a query build only the runs it names
and a live run append as it records. Once a campaign's runs are final that layout only costs:
thousands of small files, each carrying its own footer and its own copy of the columns that
name the run, and a query that opens every one of them. **Compacting** merges a table's final run
files into one file, named in a small campaign-wide segment, and commits every run entry it
holds marked ``compacted`` in a segment of the run's own, still saying what each run's rows were
built from, so reading one run costs that run's entries; the segments it supersedes are dropped
once nothing is read from them.

**Nothing is lost and nothing is re-decoded.** The file holds exactly the rows the run files
held, in their order, run after run; the columns are the union of the runs' columns, context
columns first and the rest in the order they first appear, with a column that is all ``null``
in one run taking the type it has in the others. A table whose runs disagree on a column's
type is left as it is and reported.

**Sorted by run, so a narrow read stays narrow.** Rows are written in ``config_name``,
``run_id`` order, so every row group's statistics name few runs and a query for one
configuration or one run skips the rest of the file.

**Each column is stored the way it is smallest.** A floating-point column is written with the
dictionary, plain or byte-stream-split encoding, whichever a trial write of a sample of it
makes smallest: byte-stream-split wins for most sensor values and loses for values that
repeat.

**A compacted run can still be built again.** Its entry is then committed anew, with its own file,
and a reader takes that run's rows from there; the next compaction folds it back in. Every
table's file is written first, holding no lock -- a run file a build replaced meanwhile leaves
that table as it is. Then, holding the catalog lock, the files are committed in one
campaign-wide segment, and each run in turn, holding its lock, gets one segment for every
table it was folded into, and its run files go; a run whose entry a build changed since it was
planned is left, and a reader takes its rows from its own entry. A run carried over from an
earlier compaction keeps its entry, and its lock is taken too before the earlier file goes, so
no build of a run ever finds a file it read removed (the architecture docs' table of the
catalog's actors). Only entries a reader may take as they are -- written by this decoder under
this contract, final, with no reason -- are compacted, so a run still recording keeps its own
files.

**A reader never sees a row twice.** Every compaction writes a file of a new name, a segment then
names it in place of the run files it replaces, and those files are removed only after the
segment is on disk; a query that read the catalog before reads the run files it named.
"""

from __future__ import annotations

import io
import multiprocessing
import os
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .tables import (CONTEXT_COLUMNS, LIVE_DIR, TABLES_DIR, CatalogCleared, _assemble,
                     _incoming, cache_root, commit_segment, committing, compacted_runs,
                     drop_superseded,
                     generation, head, manifest_lock, read_cache, read_manifest_with_origin,
                     record_campaign_table, remove_files, retire_earlier_cache, run_lock,
                     written_here)

#: zstd level of a compacted file. A compaction is written once and read many times; past this level
#: the files shrink by little and the writing takes several times as long.
ZSTD_LEVEL = 9

#: Rows per row group: large enough to compress well, small enough that one run's rows span
#: few groups and a query for it skips the rest.
ROW_GROUP_ROWS = 122_880

#: Rows a column's encoding is chosen on.
SAMPLE_ROWS = 200_000

_ENCODINGS = {
    "dictionary": {},
    "plain": {"use_dictionary": False},
    "byte_stream_split": {"use_dictionary": False, "column_encoding": "BYTE_STREAM_SPLIT"},
}


@dataclass
class CompactReport:
    """What a compaction did, per table."""
    #: ``{table: runs compacted into its file}``.
    compacted: Dict[str, int] = field(default_factory=dict)
    #: ``{table: why it was left as it is}``.
    skipped: Dict[str, str] = field(default_factory=dict)
    #: ``{table: runs a build committed while it was compacted}``: they keep their own entry,
    #: and a reader takes none of their rows from the compacted file.
    left: Dict[str, List[str]] = field(default_factory=dict)
    #: Bytes of the files replaced, and of the files that replaced them.
    bytes_before: int = 0
    bytes_after: int = 0


@dataclass
class _Plan:
    table: str
    #: The campaign file an earlier compaction wrote, and the runs of it that stay.
    previous: List[str]
    carried: List[str]
    #: ``{run key: its files}`` of the runs compacted now.
    runs: Dict[str, List[str]]
    #: ``{run key: the segment its entry came from}`` when it was planned.
    origins: Dict[str, str] = field(default_factory=dict)
    #: ``{file of previous: the runs taken from it}``; a file not named takes *carried*.
    only: Dict[str, List[str]] = field(default_factory=dict)


@dataclass
class _Written:
    table: str
    rel: str
    rows: int
    schema: pa.Schema
    keys: List[str]
    replaced: List[str]
    bytes_before: int
    error: str = ""
    #: ``{run key: bytes of its files read}``: what removing them frees.
    sizes: Dict[str, int] = field(default_factory=dict)


def compacted_path(table: str) -> str:
    """A new file name for *table*'s compacted rows, relative to the cache root."""
    return os.path.join(TABLES_DIR, table, f"_compacted-{uuid.uuid4().hex[:12]}.parquet")


def _plans(manifest: dict, origin: Dict[tuple, str],
           tables: Optional[Iterable[str]]) -> List[_Plan]:
    wanted = set(tables) if tables is not None else None
    plans = []
    for table, entry in sorted(manifest.get("tables", {}).items()):
        if wanted is not None and table not in wanted:
            continue
        runs = {}
        for key, run in sorted(entry.get("runs", {}).items()):
            if (written_here(run) and run.get("complete") and run.get("live") is None
                    and not run.get("reason") and run.get("files")):
                runs[key] = list(run["files"])
        if not runs:
            continue
        carried = sorted(compacted_runs(manifest, table) - set(runs))
        previous = _compacted_files(manifest, table)
        carried = carried if previous else []
        origins = {key: origin.get((table, key), "") for key in list(runs) + carried}
        plans.append(_Plan(table, previous, carried, runs, origins))
    return plans


def _compacted_files(manifest: dict, table: str) -> List[str]:
    """The files of *table*'s compacted campaign entry in *manifest*; none without one."""
    whole = manifest.get("tables", {}).get(table, {}).get("campaign") or {}
    return list(whole.get("files") or []) if whole.get("compacted") else []


def _wide_head(origin: Dict[tuple, str]) -> str:
    """The newest campaign-wide segment of a view's *origin*: what the campaign's
    :func:`~robovast_decode.tables.head` is while no campaign-wide entry was committed since."""
    return max((seq for (_table, key), seq in origin.items() if key is None), default="")


def _heads(origin: Dict[tuple, str]) -> Dict[str, str]:
    """``{run key: the newest segment holding it}`` of a view's *origin*: what a run's
    :func:`~robovast_decode.tables.head` is while nothing was committed for it since."""
    heads: Dict[str, str] = {}
    for (_table, key), seq in origin.items():
        if key is not None and seq != LIVE_DIR:
            heads[key] = max(heads.get(key, ""), seq)
    return heads


def _key_column(table: pa.Table) -> pa.Array:
    # pyarrow.compute's functions are generated at import, which pylint cannot see.
    return pc.binary_join_element_wise(  # pylint: disable=no-member
        table["config_name"], pc.cast(table["run_id"], pa.string()), "/")


def _sources(root: str, plan: _Plan) -> Iterator[pa.Table]:
    """The rows to compact, run after run: those an earlier compaction keeps, then the runs' files."""
    # Typed: with no run carried (every run built again), an untyped array would be of nulls.
    for rel in plan.previous:
        taken = pa.array(sorted(set(plan.only.get(rel, plan.carried))), type=pa.string())
        parquet = pq.ParquetFile(os.path.join(root, rel))
        for batch in parquet.iter_batches(batch_size=ROW_GROUP_ROWS):
            rows = pa.Table.from_batches([batch])
            keep = pc.is_in(_key_column(rows),  # pylint: disable=no-member
                            value_set=taken)
            rows = rows.filter(keep)
            if rows.num_rows:
                yield rows
    for key in sorted(plan.runs):
        for rel in plan.runs[key]:
            yield pq.read_table(os.path.join(root, rel))


def _schema(root: str, plan: _Plan) -> pa.Schema:
    """The union of the sources' columns, context first, types unified."""
    schemas = [pq.read_schema(os.path.join(root, rel)) for rel in plan.previous]
    schemas += [pq.read_schema(os.path.join(root, rel))
                for key in sorted(plan.runs) for rel in plan.runs[key]]
    unified = pa.unify_schemas(schemas, promote_options="permissive")
    context = [unified.field(c) for c in CONTEXT_COLUMNS if c in unified.names]
    rest = [f for f in unified if f.name not in CONTEXT_COLUMNS]
    return pa.schema(context + rest)


def _conform(rows: pa.Table, schema: pa.Schema) -> pa.Table:
    columns = [rows.column(f.name) if f.name in rows.column_names
               else pa.nulls(rows.num_rows, f.type) for f in schema]
    return pa.Table.from_arrays(columns, names=schema.names).cast(schema)


def _is_float(dtype: pa.DataType) -> bool:
    if pa.types.is_list(dtype) or pa.types.is_large_list(dtype):
        return pa.types.is_floating(dtype.value_type)
    return pa.types.is_floating(dtype)


def _leaf(f: pa.Field) -> str:
    """The column path an encoding is set on: a list's values, not the list."""
    if pa.types.is_list(f.type) or pa.types.is_large_list(f.type):
        return f"{f.name}.list.element"
    return f.name


def _smallest(column: pa.ChunkedArray, f: pa.Field, level: int) -> str:
    best, size = "dictionary", None
    for name, options in _ENCODINGS.items():
        options = dict(options)
        if "column_encoding" in options:
            options["column_encoding"] = {_leaf(f): options["column_encoding"]}
        buf = io.BytesIO()
        pq.write_table(pa.table({f.name: column}), buf, compression="zstd",
                       compression_level=level, **options)
        if size is None or buf.tell() < size:
            best, size = name, buf.tell()
    return best


def _writer_options(sample: pa.Table, schema: pa.Schema, level: int) -> dict:
    chosen = {f.name: _smallest(sample.column(f.name), f, level)
              for f in schema if _is_float(f.type)}
    plain = {name for name, how in chosen.items() if how != "dictionary"}
    split = {_leaf(schema.field(name)): "BYTE_STREAM_SPLIT"
             for name, how in chosen.items() if how == "byte_stream_split"}
    # Both options name a column by its leaf path: a list column's encoding is its values'.
    return {"use_dictionary": [_leaf(f) for f in schema if f.name not in plain],
            "column_encoding": split or None}


def _compact_table(campaign_dir: str, plan: _Plan, level: int) -> _Written:
    """Write *plan*'s rows to a new file; the catalog is not touched.

    No lock is held, so a build can build a planned run again meanwhile, commit, and remove
    the file it replaced: a planned file that is gone means the table's entries changed while
    it was compacted, and the table is left as it is.
    """
    try:
        return _write_compacted(campaign_dir, plan, level)
    except FileNotFoundError as exc:
        return _Written(plan.table, "", 0, None, [], [], 0,
                        error=f"its entries changed while it was compacted "
                              f"({os.path.basename(str(exc.filename or exc))} is gone)")


def _write_compacted(campaign_dir: str, plan: _Plan, level: int) -> _Written:
    root = cache_root(campaign_dir)
    rel = compacted_path(plan.table)
    path = os.path.join(root, rel)
    replaced = list(plan.previous) + [r for key in sorted(plan.runs) for r in plan.runs[key]]
    sizes = {key: sum(os.path.getsize(os.path.join(root, r)) for r in plan.runs[key])
             for key in plan.runs}
    before = sum(os.path.getsize(os.path.join(root, r)) for r in plan.previous)
    keys = sorted(set(plan.carried) | set(plan.runs))
    try:
        schema = _schema(root, plan)
    except (pa.ArrowInvalid, pa.ArrowTypeError) as exc:
        return _Written(plan.table, rel, 0, None, keys, [], before,
                        error=f"its runs' columns do not agree: {exc}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = _incoming(path)
    writer = None
    pending: List[pa.Table] = []
    held = 0
    rows = 0

    def emit(final: bool) -> None:
        nonlocal pending, held, writer
        if not pending:
            return
        buffered = pa.concat_tables(pending)
        if writer is None:
            options = _writer_options(buffered.slice(0, SAMPLE_ROWS), schema, level)
            writer = pq.ParquetWriter(tmp, schema, compression="zstd",
                                      compression_level=level, write_statistics=True,
                                      **options)
        cut = buffered.num_rows if final else (buffered.num_rows // ROW_GROUP_ROWS
                                               * ROW_GROUP_ROWS)
        if cut:
            writer.write_table(buffered.slice(0, cut), row_group_size=ROW_GROUP_ROWS)
        rest = buffered.slice(cut)
        pending = [rest] if rest.num_rows else []
        held = rest.num_rows

    try:
        for part in _sources(root, plan):
            part = _conform(part, schema)
            pending.append(part)
            held += part.num_rows
            rows += part.num_rows
            # The first group waits for the sample the encodings are chosen on.
            if held >= max(ROW_GROUP_ROWS, SAMPLE_ROWS if writer is None else 0):
                emit(final=False)
        emit(final=True)
        if writer is None:
            writer = pq.ParquetWriter(tmp, schema, compression="zstd", compression_level=level)
        writer.close()
        writer = None
        os.replace(tmp, path)
    finally:
        if writer is not None:
            writer.close()
        if os.path.exists(tmp):
            os.unlink(tmp)
    return _Written(plan.table, rel, rows, schema, keys, replaced, before, sizes=sizes)


def _write_all(campaign_dir: str, plans: List[_Plan], level: int, workers: int,
               progress: Optional[Callable[[int, int], None]]) -> List[Tuple[_Plan, _Written]]:
    """Every plan's file, written in *workers* processes at once."""
    written: List[Tuple[_Plan, _Written]] = []
    total = len(plans)
    if workers <= 1 or total <= 1:
        for done, plan in enumerate(plans, 1):
            written.append((plan, _compact_table(campaign_dir, plan, level)))
            if progress:
                progress(done, total)
        return written
    with ProcessPoolExecutor(max_workers=min(workers, total),
                             mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = {pool.submit(_compact_table, campaign_dir, plan, level): plan
                   for plan in plans}
        for done, future in enumerate(as_completed(futures), 1):
            written.append((futures[future], future.result()))
            if progress:
                progress(done, total)
    return written


def compact(campaign_dir: str, tables: Optional[Iterable[str]] = None, *,
            workers: int = 1, level: int = ZSTD_LEVEL,
            progress: Optional[Callable[[int, int], None]] = None) -> CompactReport:
    """Merge each table's final run files into one file (every table, for ``None``).

    *workers* writes that many tables at once in separate processes; *progress* is called
    with ``(done, total)`` in tables, as each is written. The campaign holds the run files
    and the compacted ones until every table is written and committed.
    """
    campaign_dir = os.path.abspath(campaign_dir)
    since = generation(campaign_dir)
    planned, origin = read_manifest_with_origin(campaign_dir)
    plans = _plans(planned, origin, tables)
    heads = _heads(origin)
    wide = _wide_head(origin)
    report = CompactReport()
    written = []
    for plan, out in _write_all(campaign_dir, plans, level, workers, progress):
        if out.error:
            report.skipped[plan.table] = out.error
        else:
            written.append((plan, out))
    with manifest_lock(campaign_dir):
        if generation(campaign_dir) != since:
            remove_files(campaign_dir, [out.rel for _, out in written])
            for plan, _out in written:
                report.skipped[plan.table] = ("the campaign's tables were cleared while it was "
                                              "compacted")
            return report
        manifest = read_manifest_with_origin(campaign_dir)[0]
        if head(campaign_dir, None) != wide:
            # A campaign-wide commit since it planned -- another compaction among them -- or
            # a listing behind one: its files may lack rows of runs that one folded.
            remove_files(campaign_dir, [out.rel for _, out in written])
            for plan, _out in written:
                report.skipped[plan.table] = ("the campaign's tables changed while it was "
                                              "compacted")
            return report
        held = []
        for plan, out in written:
            # Unconditionally: a compaction committed since this one planned, onto a table
            # that had no compacted file then, holds runs this file has no rows for.
            if _compacted_files(manifest, plan.table) != plan.previous:
                remove_files(campaign_dir, [out.rel])
                report.skipped[plan.table] = "its entries changed while it was compacted"
            else:
                held.append((plan, out))
        left = _commit_held(campaign_dir, held, manifest, since, heads)
        for plan, out in held:
            _report_left(report, plan, out, left)
            report.bytes_before += out.bytes_before + sum(
                size for key, size in out.sizes.items() if key not in left)
            report.bytes_after += os.path.getsize(os.path.join(cache_root(campaign_dir),
                                                               out.rel))
    if report.compacted:
        drop_superseded(campaign_dir)
    return report


def _report_left(report: CompactReport, plan: _Plan, out: _Written, left: Set[str]) -> None:
    """Count in *report* the runs *out*'s file holds that a reader takes from it."""
    report.compacted[plan.table] = len([key for key in out.keys if key not in left])
    mine = sorted(key for key in plan.origins if key in left)
    if mine:
        report.left[plan.table] = mine


def _carry_schemas(segment: dict, manifest: dict) -> None:
    """The schemas *segment*'s run entries name, from *manifest*."""
    for entry in segment["tables"].values():
        for run in entry.get("runs", {}).values():
            if run.get("schema") and run["schema"] not in segment["schemas"]:
                segment["schemas"][run["schema"]] = manifest["schemas"][run["schema"]]


def _commit_held(campaign_dir: str, held: List[Tuple[_Plan, _Written]], manifest: dict,
                 since: str, heads: Dict[str, str],
                 entries: Optional[Callable[[str, str], Optional[dict]]] = None,
                 place: Optional[Callable[[str], None]] = None) -> Set[str]:
    """Commit what a compaction or a merge holds, the caller holding the catalog lock; the
    run keys left because a build changed them since they were planned.

    The files go first, in one campaign-wide segment, so a reader that finds a run entry
    saying it is compacted finds the file holding its rows. Then each run the files hold, in
    turn, holding its lock: the run's :func:`~robovast_decode.tables.head` is still the one
    *heads* planned from, and its entries still the planned ones -- or it is left, so no
    listing behind a commit replaces what that commit entered; a run folded now gets one
    segment for every table, and its run files go under the same lock. A carried run keeps
    its entry. The files the plans replaced go last, once every run they held was locked, so
    no build still reads one.

    *entries* gives the entry a run gets for a table (``None``: it keeps its own), by default
    the planned one, compacted; *place* moves a run's files into place before it is committed.
    """
    root = cache_root(campaign_dir)
    wide = {"schemas": {}, "tables": {}}
    for plan, out in held:
        if not out.rel:
            continue                        # a table whose runs are entered as they are
        record_campaign_table(wide, plan.table, files=[out.rel], rows=out.rows,
                              schema=out.schema, sources={}, runs=len(out.keys),
                              compacted=True)
    commit_segment(campaign_dir, wide, since)

    def folded(table: str, key: str) -> Optional[dict]:
        run = manifest["tables"][table]["runs"].get(key)
        if run is None or run.get("compacted"):
            return None
        return {**run, "files": [], "compacted": True}

    entries = entries or folded
    left: Set[str] = set()
    for key in sorted({k for plan, _out in held for k in plan.origins}):
        with run_lock(campaign_dir, key):
            origin = _assemble(root, [key])[1]
            if head(campaign_dir, key) != heads.get(key, "") or any(
                    origin.get((plan.table, key), "") != plan.origins[key]
                    for plan, _out in held if key in plan.origins):
                left.add(key)
                continue
            segment = {"schemas": {}, "tables": {}}
            for plan, _out in held:
                entry = entries(plan.table, key) if key in plan.origins else None
                if entry is not None:
                    segment["tables"].setdefault(plan.table, {"runs": {}})["runs"][key] = entry
            if not segment["tables"]:
                continue
            _carry_schemas(segment, manifest)
            if place is not None:
                place(key)
            commit_segment(campaign_dir, segment, since)
            remove_files(campaign_dir, [f for plan, _out in held
                                        for f in plan.runs.get(key, [])])
    previous = [f for plan, _out in held for f in plan.previous if f.startswith(TABLES_DIR)]
    remove_files(campaign_dir, previous)
    for directory in sorted({os.path.dirname(os.path.join(root, rel))
                             for plan, _out in held for files in plan.runs.values()
                             for rel in files}):
        try:
            os.rmdir(directory)             # a configuration's directory, once emptied
        except OSError:
            pass                            # not empty: a run still has its own file
    return left


def merge(campaign_dir: str, roots: Iterable[str], *, workers: int = 1,
          level: int = ZSTD_LEVEL,
          progress: Optional[Callable[[int, int], None]] = None) -> CompactReport:
    """Merge caches built for parts of the campaign into its own, one compacted file per table.

    Each of *roots* (relative to the campaign's cache root) is the cache a part's build left:
    its manifest and its tables, every final table compacted into one file for the part's runs.
    Each table's part files, and what an earlier compaction of the campaign holds for runs no part
    built, become one compacted file; every part's run entries enter the campaign's catalog, a
    run at a time under its lock, and a run file a part did not compact (a run a table could not
    be built for completely) moves to its place then. A run a build committed since the merge
    began keeps that build's entry. The parts' directories are the caller's to remove.

    Raises when the campaign's compacted file of a table changed while the parts were merged:
    a merge that dropped the other writer's rows, or this one's, would be silent; and
    :class:`~robovast_decode.tables.CatalogCleared` when the campaign's tables were cleared.
    """
    campaign_dir = os.path.abspath(campaign_dir)
    root = cache_root(campaign_dir)
    since = generation(campaign_dir)
    # Before anything moves into the campaign's tables: retiring an earlier cache removes them.
    retire_earlier_cache(campaign_dir)
    parts = [(rel, read_cache(os.path.join(root, rel))) for rel in roots]
    prefixes = tuple(r + "/" for r, _ in parts)
    current, current_origin = read_manifest_with_origin(campaign_dir)
    heads = _heads(current_origin)
    wide = _wide_head(current_origin)
    plans: List[_Plan] = []
    for table in sorted({t for _, m in parts for t in m.get("tables", {})}):
        files, keys, built = [], set(), set()
        only: Dict[str, List[str]] = {}
        for rel, manifest in parts:
            entry = manifest["tables"].get(table, {})
            built |= set(entry.get("runs", {}))
            whole = entry.get("campaign") or {}
            if whole.get("compacted"):
                mine = compacted_runs(manifest, table)
                for f in whole.get("files") or []:
                    files.append(f"{rel}/{f}")
                    only[f"{rel}/{f}"] = sorted(mine)
                keys |= mine
        if not files:
            continue
        previous = _compacted_files(current, table)
        # Each run's rows from one file: a part's file its own runs', the campaign's earlier
        # file every other run's it holds -- also those a part built and did not compact,
        # which keep reading them should that part's entry be left.
        kept = compacted_runs(current, table) - keys
        only.update({f: sorted(kept) for f in previous})
        held = sorted(kept | keys | built)
        plans.append(_Plan(table, previous + files, sorted(kept | keys), {},
                           {key: current_origin.get((table, key), "") for key in held}, only))
    written = _write_all(campaign_dir, plans, level, workers, progress)
    for plan, out in written:
        if out.error:
            remove_files(campaign_dir, [o.rel for _, o in written if o.rel])
            raise RuntimeError(f"the parts of {plan.table} cannot be merged: {out.error}")
    # Every run a part built gets its entries, the tables no part compacted too.
    plans_of = {plan.table for plan in plans}
    extra = sorted({t for _, m in parts for t in m.get("tables", {})} - plans_of)
    for table in extra:
        keys = sorted({k for _, m in parts for k in m["tables"].get(table, {}).get("runs", {})})
        plan = _Plan(table, [], [], {}, {key: current_origin.get((table, key), "")
                                         for key in keys})
        written.append((plan, _Written(table, "", 0, None, keys, [], 0)))
    from_parts: Dict[Tuple[str, str], Tuple[str, dict]] = {}
    schemas: dict = {}
    for rel, manifest in parts:
        schemas.update(manifest.get("schemas", {}))
        for table, entry in manifest.get("tables", {}).items():
            for key, run in entry.get("runs", {}).items():
                from_parts[(table, key)] = (rel, run)
    report = CompactReport()
    with manifest_lock(campaign_dir):
        if generation(campaign_dir) != since:
            remove_files(campaign_dir, [out.rel for _, out in written if out.rel])
            raise CatalogCleared(sorted({k for _, out in written for k in out.keys}))
        manifest = read_manifest_with_origin(campaign_dir)[0]
        if head(campaign_dir, None) != wide:
            remove_files(campaign_dir, [o.rel for _, o in written if o.rel])
            raise RuntimeError("the campaign's compacted files changed while its parts were "
                               "merged; merge again")
        for plan, out in written:
            if not out.rel:
                continue
            ours = [f for f in plan.previous if not f.startswith(prefixes)]
            if _compacted_files(manifest, plan.table) != ours:
                remove_files(campaign_dir, [o.rel for _, o in written if o.rel])
                raise RuntimeError(f"the compacted file of {plan.table} changed while its parts "
                                   "were merged; merge again")
        manifest["schemas"] = {**manifest.get("schemas", {}), **schemas}

        def entry_of(table: str, key: str) -> Optional[dict]:
            got = from_parts.get((table, key))
            return got[1] if got is not None else None

        def place(key: str) -> None:
            for (_table, run_key), (rel, run) in from_parts.items():
                if run_key != key or run.get("compacted"):
                    continue
                for file_rel in run.get("files") or []:
                    target = os.path.join(root, file_rel)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    os.replace(os.path.join(root, rel, file_rel), target)

        left = _commit_held(campaign_dir, written, manifest, since, heads, entry_of, place)
        for plan, out in written:
            if not out.rel:
                continue
            _report_left(report, plan, out, left)
            report.bytes_after += os.path.getsize(os.path.join(root, out.rel))
    drop_superseded(campaign_dir)
    return report


def adopt(campaign_dir: str, roots: Iterable[str], only: Optional[Iterable[str]] = None,
          since: Optional[str] = None) -> List[str]:
    """Enter caches built for some of the campaign's runs elsewhere as they are: each
    delivered cache's run files move to their place, and each run's entries become one segment
    of the campaign's catalog. Nothing of the campaign is compacted or written again, so what
    this costs is the delivered runs', whatever the campaign holds. The run keys entered.

    Each of *roots* (relative to the campaign's cache root) must hold run files only, as a
    build that did not compact leaves them; a compacted file in one is refused, because
    adopting it whole would make it the campaign's. *only* (``config/run`` keys) enters those
    runs and leaves every other a part built -- a run that shares a job with one asked for,
    built beside it, whose entries the campaign holds already.

    A run's files are moved into place and its entries committed holding its lock and the
    clear guard: *since* is the :func:`~robovast_decode.tables.generation` the parts were
    planned in (by default, when this is called), and a clear since then refuses what is left
    with :class:`~robovast_decode.tables.CatalogCleared`.
    """
    campaign_dir = os.path.abspath(campaign_dir)
    root = cache_root(campaign_dir)
    since = generation(campaign_dir) if since is None else since
    # Before anything moves into the campaign's tables: retiring an earlier cache removes them.
    retire_earlier_cache(campaign_dir)
    only = set(only) if only is not None else None
    adopted: List[str] = []
    for rel in roots:
        delivered = read_cache(os.path.join(root, rel))
        by_run: Dict[str, dict] = {}
        for table, entry in delivered.get("tables", {}).items():
            if entry.get("campaign"):
                raise ValueError(f"{rel} holds a compacted file of {table}: a delivered "
                                 "part is adopted as run files, built without compacting")
            for key, run in entry.get("runs", {}).items():
                if only is not None and key not in only:
                    continue
                segment = by_run.setdefault(key, {"schemas": delivered.get("schemas", {}),
                                                  "tables": {}})
                segment["tables"][table] = {"runs": {key: run}}
        for key, segment in sorted(by_run.items()):
            files = [f for entry in segment["tables"].values()
                     for run in entry["runs"].values() for f in run.get("files") or []]
            with run_lock(campaign_dir, key), committing(campaign_dir, since, runs=[key]):
                for file_rel in files:
                    target = os.path.join(root, file_rel)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    os.replace(os.path.join(root, rel, file_rel), target)
                commit_segment(campaign_dir, segment, since)
            adopted.append(key)
    return sorted(set(adopted))


__all__ = ["CompactReport", "ROW_GROUP_ROWS", "SAMPLE_ROWS", "ZSTD_LEVEL", "adopt", "compact",
           "compacted_path", "merge"]
