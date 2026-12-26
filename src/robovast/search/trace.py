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
mid-way writes its group's files again, since what it scored before never counted.

A query reads the trace as the ``search`` schema (``search.nav_metrics``), one view per
table over every batch. Every surface that hands a campaign over carries it as part of the
record: a download (raw or not), a share and an export.
"""

import os
import shutil
from typing import List, Mapping

import pyarrow as pa
import pyarrow.parquet as pq

from robovast_decode.layout import SEARCH_TRACE

#: The columns that say where a row of the trace comes from, after the run's own.
TRACE_COLUMNS = ("batch", "batch_id", "step")


def trace_dir(campaign_dir: str, batch: str) -> str:
    """Where batch *batch* (``batch-<n>`` or ``batch-<n>/reps-<k>``) keeps its trace."""
    return os.path.join(campaign_dir, SEARCH_TRACE, *batch.split("/"))


def write_trace(campaign_dir: str, batch: str, batch_id: int,
                rows: Mapping[str, pa.Table], steps: Mapping[str, str]) -> List[str]:
    """Keep *rows* (``{table: rows}``) as batch *batch*'s trace; the files written.

    *steps* names the step each table came from. Each file is written to a temporary name and
    renamed into place, so a reader sees a batch's table whole or not at all. A batch run again
    replaces its trace whole: a table an earlier run of it kept and this one did not hand over
    is removed, and so is what it kept under the other grouping, whole or in groups of
    repetitions, so the trace says what this run scored and nothing else.
    """
    directory = trace_dir(campaign_dir, batch)
    if os.path.isdir(directory):
        for name in os.listdir(directory):
            if name.endswith(".parquet") and name[:-len(".parquet")] not in rows:
                os.unlink(os.path.join(directory, name))
    # Under another grouping than before -- whole, or in groups of repetitions -- the batch's
    # trace of the other grouping goes, so no run of it is read twice.
    top = trace_dir(campaign_dir, batch.split("/", 1)[0])
    if "/" in batch:
        for name in (os.listdir(top) if os.path.isdir(top) else []):
            if name.endswith(".parquet"):
                os.unlink(os.path.join(top, name))
    elif os.path.isdir(directory):
        for name in os.listdir(directory):
            if os.path.isdir(os.path.join(directory, name)):
                shutil.rmtree(os.path.join(directory, name))
    written = []
    for table, held in sorted(rows.items()):
        os.makedirs(directory, exist_ok=True)
        held = _stamped(held, batch, batch_id, steps[table])
        path = os.path.join(directory, f"{table}.parquet")
        tmp = f"{path}.incoming"
        pq.write_table(held, tmp, compression="zstd")
        os.replace(tmp, path)
        written.append(path)
    return written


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
