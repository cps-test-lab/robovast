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

"""What a search derived per batch, kept as a record of the campaign: its **trace**.

A search's ``postprocessing:`` steps hand over rows per run (``derive``), and its extractor
scores them. Those rows are how the search ran, batch by batch, and they cannot be derived
again as they were once a step's code changes, so they are kept -- not in the runs' own
directories, whose files are the runs' records, and not in the disposable table cache, but
under ``_search/`` at the campaign's root:

``_search/<batch>/<table>.parquet``, one file per batch (``batch-<n>``, or
``batch-<n>/reps-<k>`` for a batch run in groups of repetitions) and table a step produced,
each row naming its run (``config_name``, ``run_id``; a reader adds the ``campaign_id`` of
the campaign the file is in), its batch
(``batch``, ``batch_id`` -- the ``batch`` row of ``campaign.db``) and the ``step`` that
produced it. A file is written whole, once a batch's steps have run; a batch resumed
mid-way writes its group's files again, with the rows its recorded cells were scored on as
they were.

A query reads the trace as the ``search`` schema (``search.nav_metrics``), one view per
table over every batch. Every surface that hands a campaign over carries it as part of the
record: a download (raw or not), a share and an export.
"""

import os
import shutil
from typing import Collection, Dict, List, Mapping

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from robovast_decode.layout import SEARCH_TRACE

#: The columns that say where a row of the trace comes from, after the run's own.
TRACE_COLUMNS = ("batch", "batch_id", "step")


def trace_dir(campaign_dir: str, batch: str) -> str:
    """Where batch *batch* (``batch-<n>`` or ``batch-<n>/reps-<k>``) keeps its trace."""
    return os.path.join(campaign_dir, SEARCH_TRACE, *batch.split("/"))


def write_trace(campaign_dir: str, batch: str, batch_id: int,
                rows: Mapping[str, pa.Table], steps: Mapping[str, str],
                scored: Collection[str] = ()) -> List[str]:
    """Keep *rows* (``{table: rows}``) as batch *batch*'s trace; the files written.

    *steps* names the step each table came from. Each file is written to a temporary name and
    renamed into place, so a reader sees a batch's table whole or not at all. A batch run again
    replaces its trace whole -- a table an earlier run of it kept and this one did not hand over
    is removed, and so is what it kept under the other grouping, whole or in groups of
    repetitions -- but for the configurations in *scored*, whose score is recorded already: of
    them it keeps the rows they were scored on, and none of *rows*.
    """
    directory = trace_dir(campaign_dir, batch)
    # Under another grouping than before -- whole, or in groups of repetitions -- the batch's
    # trace of the other grouping goes, so no run of it is read twice.
    top = trace_dir(campaign_dir, batch.split("/", 1)[0])
    own = _files_in(directory)
    others = (_files_in(top) if "/" in batch
              else [f for name in _dirs_in(top) for f in _files_in(os.path.join(top, name))])
    # What a group of repetitions holds already is not taken over from the whole batch's.
    grouped = ([f for name in _dirs_in(top) for f in _files_in(os.path.join(top, name))]
               if "/" in batch else own)
    kept = _rows_of_scored(own, scored)
    for table, parts in _rows_of_scored(others, scored, but_of=grouped).items():
        kept.setdefault(table, []).extend(parts)
    written = []
    for table in sorted({*rows, *kept}):
        parts = list(kept.get(table, ()))
        if table in rows:
            held = rows[table]
            if scored:
                held = held.filter(pc.invert(_of(held, scored)))  # pylint: disable=no-member
            parts.append(_stamped(held, batch, batch_id, steps[table]))
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, f"{table}.parquet")
        tmp = f"{path}.incoming"
        pq.write_table(_as_one(parts), tmp, compression="zstd")
        os.replace(tmp, path)
        written.append(path)
    for path in {*own, *others} - set(written):
        os.unlink(path)
    if "/" not in batch:
        for name in _dirs_in(top):
            shutil.rmtree(os.path.join(top, name))
    return written


def _files_in(directory: str) -> List[str]:
    """The trace's files in *directory*, none where there is no such directory."""
    return [os.path.join(directory, name) for name in
            (sorted(os.listdir(directory)) if os.path.isdir(directory) else [])
            if name.endswith(".parquet")]


def _dirs_in(directory: str) -> List[str]:
    return [name for name in (sorted(os.listdir(directory)) if os.path.isdir(directory) else [])
            if os.path.isdir(os.path.join(directory, name))]


def _rows_of_scored(files: List[str], scored: Collection[str],
                    but_of: Collection[str] = ()) -> Dict[str, List[pa.Table]]:
    """The rows of the configurations in *scored* in *files*, by table: of each configuration
    from the first file that has it, and none of one a file in *but_of* has."""
    kept: Dict[str, List[pa.Table]] = {}
    seen: Dict[str, set] = {}
    for path in but_of if scored else ():
        seen.setdefault(os.path.basename(path)[:-len(".parquet")], set()).update(
            pq.read_table(path, columns=["config_name"], partitioning=None)
            .column("config_name").to_pylist())
    for path in files if scored else ():
        table = os.path.basename(path)[:-len(".parquet")]
        wanted = set(scored) - seen.setdefault(table, set())
        held = pq.read_table(path, partitioning=None)
        held = held.filter(_of(held, wanted))
        if held.num_rows:
            seen[table].update(held.column("config_name").to_pylist())
            kept.setdefault(table, []).append(held)
    return kept


def _of(rows: pa.Table, configs: Collection[str]) -> pa.ChunkedArray:
    """Which of *rows* are of one of *configs*. A table with no row has no type for the name."""
    return pc.is_in(  # pylint: disable=no-member
        rows.column("config_name").cast(pa.string()), value_set=pa.array(sorted(configs), pa.string()))


def _as_one(parts: List[pa.Table]) -> pa.Table:
    """*parts* one after the other. A column whose types have no common one -- the step gave
    another type this time -- takes the type of the parts that hold a value of it, and text
    where those differ too."""
    names = list(dict.fromkeys(n for part in parts for n in part.column_names))
    for name in names:
        held = [part.column(name) for part in parts if name in part.column_names]
        if _unify(held):
            continue
        values = [[None if v != v else v for v in column.to_pylist()]  # pylint: disable=comparison-with-itself
                  for column in held]
        held = [pa.nulls(len(column)) if all(v is None for v in given) else column
                for column, given in zip(held, values)]
        if not _unify(held):
            held = [pa.array([None if v is None else str(v) for v in given], pa.string())
                    for given in values]
        columns = iter(held)
        parts = [part.set_column(part.column_names.index(name), name, next(columns))
                 if name in part.column_names else part for part in parts]
    return pa.concat_tables(parts, promote_options="permissive")


def _unify(columns: list) -> bool:
    """Whether *columns* can be put one after the other as they are."""
    try:
        pa.concat_tables([pa.table({"c": c}) for c in columns], promote_options="permissive")
    except pa.ArrowException:
        return False
    return True


def _stamped(rows: pa.Table, batch: str, batch_id: int, step: str) -> pa.Table:
    """*rows* with the batch and step they came from, after the columns that name the run.

    No ``campaign_id``: a reader takes it from the campaign the file is in, so a campaign
    renamed or copied under another name still reads as itself.
    """
    rows = rows.drop([c for c in ("campaign_id",) if c in rows.column_names])
    lead = [n for n in ("config_name", "run_id") if n in rows.column_names]
    rest = [n for n in rows.column_names if n not in lead and n not in TRACE_COLUMNS]
    count = rows.num_rows
    columns = {name: rows.column(name) for name in lead}
    columns["batch"] = pa.array([batch] * count, pa.string())
    columns["batch_id"] = pa.array([batch_id] * count, pa.int64())
    columns["step"] = pa.array([step] * count, pa.string())
    columns.update({name: rows.column(name) for name in rest})
    return pa.table(columns)


__all__ = ["TRACE_COLUMNS", "trace_dir", "write_trace"]
