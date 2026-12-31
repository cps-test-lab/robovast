# Copyright (C) 2025 Frederik Pasch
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

"""What runs when a campaign ends: its own postprocessing steps, and its tables.

A campaign's tables are built from its records by the decoder, the first time something
names them (:mod:`robovast_data`); nothing here converts or ingests. What runs at the end is:

1. the campaign's own ``results_processing.postprocessing`` steps -- plugins by entry-point
   name or ``./path.py:Class`` -- in order, in this process; the ``rosbags_*`` entries among
   them configure the decoder and are written to its configuration record instead
   (:mod:`~robovast.results_processing.campaign_tables`);
2. the campaign-end pass: the tables the campaign declares are built for every run, its
   health checks grade it, and ``postprocessing_steps`` records how each table was made;
3. the provenance record, last, which is what says the campaign is postprocessed; then the
   campaign's metadata.
"""
import csv
import inspect
import json
import logging
import os
import re
import tempfile
from importlib.metadata import entry_points
from pathlib import Path
from typing import Callable, Collection, Dict, List, Optional, Tuple

import pandas as pd
import pyarrow as pa
import yaml

from robovast.common.campaign_data import POSTPROCESSING_RECORD, postprocessing_entries
from robovast.common.common import load_config
from robovast.common.plugin_ref import is_file_ref, load_ref
from robovast.common.results_utils import campaign_vast_or_none, find_campaign_vast_file
from robovast.results_processing.campaign_tables import (_name_and_params, build_tables,
                                                         clear_tables, declared_tables,
                                                         is_decoder_command,
                                                         replay_tables, compact_tables,
                                                         write_decoder_config,
                                                         write_postprocessing_steps,
                                                         write_run_health)
from robovast.results_processing.metadata import generate_campaign_metadata
from robovast.results_processing.postprocessing_plugins import hands_rows_over, output_name_problem
from robovast.search.trace import TRACE_COLUMNS
from robovast_data import Data, Scope
from robovast_decode.authored import run_files
from robovast_decode.build import find_runs
from robovast_decode.tables import commit_segment, generation, record_run_absent

logger = logging.getLogger(__name__)

POSTPROCESSING_GROUP = "robovast.postprocessing_commands"

#: What a cancelled postprocessing returns as its message, and the string a caller matches
#: to tell a cancellation from a failure.
#:
#: A cancelled run deliberately stops **before** the provenance record is written, which is
#: what makes a campaign read as postprocessed (see
#: :func:`_write_postprocessing_provenance_yaml`). So a cancelled campaign keeps every run
#: artifact it produced, is honestly reported as not postprocessed, and re-running derives
#: the rest whenever it is wanted.
POSTPROCESSING_CANCELLED = "postprocessing cancelled by stop request"


def load_postprocessing_plugins() -> Dict[str, callable]:
    """Load postprocessing command plugins from entry points.

    All plugins must be classes that inherit from
    :class:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin`.
    Class-based plugins are automatically instantiated so that callers always
    receive a ready-to-use callable.  Class instances additionally expose
    :meth:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin.get_files_to_copy`
    which is used during config preparation to copy required files into
    ``_config/``.

    Returns:
        Dictionary mapping plugin names to their callable objects (class instances).
    """
    plugins = {}
    try:
        eps = entry_points(group='robovast.postprocessing_commands')
        for ep in eps:
            try:
                # Load the entry point - must be a class
                plugin_obj = ep.load()
                if not inspect.isclass(plugin_obj):
                    print(f"Warning: Postprocessing plugin '{ep.name}' is not a class and will be skipped. "
                          f"All plugins must be classes inheriting from BasePostprocessingPlugin.")
                    continue
                # Instantiate class-based plugins so callers get a consistent
                # callable interface and can also access get_files_to_copy.
                plugin_obj = plugin_obj()
                plugins[ep.name] = plugin_obj
            except Exception as e:
                # Log and continue if a plugin fails to load
                print(f"Warning: Failed to load postprocessing plugin '{ep.name}': {e}")
    except Exception:
        # No plugins available or entry_points call failed
        pass
    return plugins


def resolve_postprocessing_plugin(plugin_name: str, config_dir: str,
                                  plugins: Optional[Dict[str, callable]] = None) -> callable:
    """Resolve a postprocessing plugin by entry-point name OR local file ref.

    Both postprocessing lists (``results_processing.postprocessing`` and
    ``search.postprocessing``) load plugins identically: a ``plugin_name`` is
    either an entry-point name (``robovast.postprocessing_commands``) or a local
    ``<path>.py:<Class>`` file reference resolved relative to *config_dir*. File
    refs let a SUT ship its own postprocessing plugin without packaging it.

    Returns a ready-to-use callable (class instances are instantiated). Raises
    ``KeyError``/``ValueError`` if the plugin cannot be resolved.
    """
    if is_file_ref(plugin_name):
        cls = load_ref(plugin_name, POSTPROCESSING_GROUP, config_dir)
        plugin = cls() if inspect.isclass(cls) else cls
        # A postprocessing plugin is invoked by calling it (BasePostprocessingPlugin
        # via __call__, or a plain callable). Reject anything else up front so the
        # error is reported at load/validation time rather than mid-run.
        if not callable(plugin):
            raise ValueError(
                f"Postprocessing plugin '{plugin_name}' is not callable; it must be "
                f"a BasePostprocessingPlugin subclass or a callable.")
        return plugin
    if plugins is None:
        plugins = load_postprocessing_plugins()
    if plugin_name not in plugins:
        available = ', '.join(sorted(plugins.keys())) or 'none'
        raise KeyError(
            f"Unknown postprocessing plugin: '{plugin_name}'. Available: {available}. "
            f"Use an entry-point name or a './path.py:Class' local file reference.")
    return plugins[plugin_name]


def tables_read(commands, config_dir: str) -> Tuple[Optional[List[str]], List[str]]:
    """The tables the steps of *commands* read, and the steps that do not say.

    ``(tables, undeclared)``: *tables* is the union of what each step declares
    (:meth:`~robovast.results_processing.postprocessing_plugins.BasePostprocessingPlugin.tables_for`),
    or ``None`` when a step does not say -- then every table the runs' records give is what
    the steps may read -- and *undeclared* names those steps. A step that cannot be resolved
    reads nothing here: running it fails that step, which is where it is reported.
    """
    plugins = load_postprocessing_plugins()
    names: set = set()
    undeclared: List[str] = []
    for command in commands:
        if is_decoder_command(command):
            continue
        plugin_name, params = _name_and_params(command)
        try:
            plugin = resolve_postprocessing_plugin(plugin_name, config_dir, plugins)
        except (KeyError, ValueError, ImportError, FileNotFoundError, AttributeError):
            continue
        declared = plugin.tables_for(params) if hasattr(plugin, "tables_for") else None
        if declared is None:
            undeclared.append(plugin_name)
        else:
            names.update(declared)
    return (None if undeclared else sorted(names)), undeclared


class StepData(Data):
    """What a step that hands rows over reads: the runs' tables, and what an earlier step of
    the same pass produced, under its table's name (``table()``, ``sql()`` and ``tables``).

    :meth:`report` is how the step says what it found -- runs it could not measure, a count a
    reader should see -- into what the pass reports: the batch's or the campaign's log.
    """

    def __init__(self, scopes, earlier: Dict[str, pd.DataFrame],
                 report: Optional[Callable[[str], None]] = None, **engine_options):
        super().__init__(scopes, **engine_options)
        self.earlier = earlier
        self._report = report or (lambda line: logger.warning("%s", line))
        self._options = engine_options

    def report(self, line: str) -> None:
        """Say *line* where the pass reports what its steps did."""
        self._report(line)

    def _frame(self, sql: str, params=None, tables=None) -> pd.DataFrame:
        return super()._frame(sql, params, {**self.earlier, **(tables or {})} or None)

    @property
    def tables(self) -> pd.DataFrame:
        frame = super().tables
        listed = set(frame["name"]) if len(frame) else set()
        extra = [{"name": name, "kind": "table",
                  "runs": len(rows[["config_name", "run_id"]].drop_duplicates()),
                  "built": len(rows[["config_name", "run_id"]].drop_duplicates()),
                  "failed": 0, "columns": len(rows.columns)}
                 for name, rows in sorted(self.earlier.items()) if name not in listed]
        return pd.concat([frame, pd.DataFrame(extra)], ignore_index=True) if extra else frame

    def of_run(self, run) -> "StepData":
        """The same, narrowed to one of the runs."""
        earlier = {name: rows[(rows["config_name"] == run.config_name)
                              & (rows["run_id"] == run.run_id)]
                   for name, rows in self.earlier.items()}
        return StepData([Scope(self.scopes[0].campaign_dir, run.config_name, run.run_id)],
                        earlier, self._report, **self._options)


def _row_scopes(campaign_dir: str, runs) -> list:
    """The scopes of *runs*: a configuration whose runs are all of them is one scope."""
    by_config: Dict[str, set] = {}
    for run in runs:
        by_config.setdefault(run.config_name, set()).add(run.run_id)
    scopes = []
    for config_name, ids in sorted(by_config.items()):
        if {r.run_id for r in find_runs(campaign_dir, config_name=config_name)} == ids:
            scopes.append(Scope(campaign_dir, config_name))
        else:
            scopes.extend(Scope(campaign_dir, config_name, i) for i in sorted(ids))
    return scopes


def derive_step(plugin, plugin_name: str, params: dict, data: Data, runs,
                config_dir: str, campaign_id: str) -> Dict[str, pa.Table]:
    """Run a step that hands rows over and check what it handed: every table it names, each
    row naming its run; ``{table: rows}`` with ``campaign_id`` first. Raises naming the step
    and what is wrong."""
    declared = list(plugin.outputs)
    for table in declared:
        problem = output_name_problem(table)
        if problem:
            raise ValueError(f"{plugin_name}: {problem}")
    handed = plugin.derive(data, runs, config_dir, **params)
    missing = [t for t in declared if t not in handed]
    unknown = sorted(set(handed) - set(declared))
    if missing or unknown:
        raise ValueError(f"{plugin_name} names the tables {declared} and handed over "
                         f"{sorted(handed)}")
    out = {}
    known = {run.key for run in runs}
    for table in declared:
        rows = handed[table]
        if isinstance(rows, pd.DataFrame):
            rows = pa.Table.from_pandas(rows, preserve_index=False)
        absent = [c for c in ("config_name", "run_id") if c not in rows.column_names]
        if absent:
            raise ValueError(f"{plugin_name}: the rows of {table} carry no {', '.join(absent)}; "
                             "every row names its run")
        # The trace names a row's batch and step in these columns: a step's own would be
        # written over, and the trace would no longer be what was scored.
        taken = [c for c in TRACE_COLUMNS if c in rows.column_names]
        if taken:
            raise ValueError(f"{plugin_name}: the rows of {table} carry {', '.join(taken)}, "
                             "which name a row's batch and step in a search's trace; "
                             "rename them")
        # A run_id of text names no run: every reader matches it against the runs' integers.
        named = rows.schema.field("config_name").type
        if rows.num_rows and not (pa.types.is_integer(rows.schema.field("run_id").type)
                                  and (pa.types.is_string(named)
                                       or pa.types.is_large_string(named))):
            raise ValueError(
                f"{plugin_name}: the rows of {table} name their run by config_name "
                f"{rows.schema.field('config_name').type} and run_id "
                f"{rows.schema.field('run_id').type}; a run is named by text and an integer")
        distinct = rows.select(["config_name", "run_id"]).group_by(
            ["config_name", "run_id"]).aggregate([]).to_pylist()
        strays = {f"{row['config_name']}/{row['run_id']}" for row in distinct} - known
        if strays:
            raise ValueError(f"{plugin_name}: the rows of {table} name {sorted(strays)[0]}"
                             f"{' and others' if len(strays) > 1 else ''}, which is none of the "
                             "runs it was asked for")
        rows = rows.drop([c for c in ("campaign_id",) if c in rows.column_names])
        out[table] = rows.add_column(0, "campaign_id",
                                     pa.array([campaign_id] * rows.num_rows, pa.string()))
    return out


def claim_outputs(producers: Dict[str, str], plugin, plugin_name: str) -> None:
    """Enter *plugin_name* in *producers* (``{table: step}``) as the step of its outputs;
    raises naming both steps when an earlier one produces one of them: the second would
    replace the first's rows, and what one of them measured would be lost unremarked."""
    for table in plugin.outputs:
        if table in producers:
            raise ValueError(f"{producers[table]} and {plugin_name} both produce {table}: "
                             "a table is one step's; rename one step's output")
    producers.update({table: plugin_name for table in plugin.outputs})


def derive_batch(commands, campaign_dir: str, config_dir: str, run_keys,
                 output=print, should_stop=None
                 ) -> Tuple[bool, Dict[str, pa.Table], Dict[str, str]]:
    """Run a search's ``postprocessing:`` over a batch's runs; ``(success, rows, steps)``.

    Each step hands its rows over (:meth:`~.postprocessing_plugins.BasePostprocessingPlugin.derive`)
    and reads the batch's runs' tables -- built already, so nothing is decoded here -- and
    what the steps before it handed over. *rows* is ``{table: rows}`` of every step that
    succeeded, *steps* the step each table came from. A step that fails is reported and its
    tables are absent, which the extractor then reports for every cell that needs them. A step
    that does not hand rows over is refused, naming it.

    *should_stop* is read before each step, as in :func:`run_postprocessing`.
    """
    campaign_id = os.path.basename(os.path.normpath(campaign_dir))
    runs = find_runs(campaign_dir, keys=sorted(set(run_keys)))
    if not runs:
        output("No run of the batch to derive anything of")
        return True, {}, {}
    scopes = _row_scopes(campaign_dir, runs)
    plugins = load_postprocessing_plugins()
    success = True
    rows: Dict[str, pa.Table] = {}
    steps: Dict[str, str] = {}
    earlier: Dict[str, pd.DataFrame] = {}
    producers: Dict[str, str] = {}
    for i, command in enumerate(commands, 1):
        if should_stop is not None and should_stop():
            output(f"⏹  {POSTPROCESSING_CANCELLED}")
            return False, rows, steps
        if is_decoder_command(command):
            continue
        plugin_name, params = _name_and_params(command)
        try:
            plugin = resolve_postprocessing_plugin(plugin_name, config_dir, plugins)
        except (KeyError, ValueError, ImportError, FileNotFoundError, AttributeError) as exc:
            # Reported as the step's failure, as a step that raises is: its tables are absent
            # and the extractor says so for every cell that needs them.
            output(f"[{i}/{len(commands)}] ✗ {plugin_name}: {exc}")
            success = False
            continue
        if not hands_rows_over(plugin):
            raise ValueError(
                f"{plugin_name} does not hand its rows over, and a search's postprocessing "
                "keeps what each batch derived as its trace: name the tables it produces "
                "(outputs) and return their rows from derive()")
        claim_outputs(producers, plugin, plugin_name)
        output(f"[{i}/{len(commands)}] Deriving: {plugin_name}")
        data = StepData(scopes, earlier, lambda line, step=plugin_name: output(
            f"  {step}: {line}"), in_process=0, trace=False)
        try:
            handed = derive_step(plugin, plugin_name, params, data, runs, config_dir,
                                 campaign_id)
        except Exception as exc:  # pylint: disable=broad-except
            output(f"✗ {plugin_name}: {type(exc).__name__}: {exc}")
            success = False
            continue
        for table, held in handed.items():
            rows[table], steps[table] = held, plugin_name
            earlier[table] = held.to_pandas()
        output(f"✓ {plugin_name}: " + ", ".join(f"{t} ({h.num_rows} row(s))"
                                               for t, h in sorted(handed.items())))
    return success, rows, steps


#: The first line of a run file a step's rows were kept in: a CSV preamble the decoder skips,
#: and what tells such a file from one the run itself, or another tool, wrote.
RUN_FILE_MARK = "# robovast postprocessing output: "


#: The columns that name a row's run: a run's own file leaves them out.
_RUN_COLUMNS = frozenset({"campaign_id", "config_name", "run_id"})


def _left_by_earlier(campaign_dir: str, entries: List[dict]) -> List[dict]:
    """The earlier pass's provenance entries of the run files its steps kept rows in and this
    pass, whose own are *entries*, left as they are: a step that fails leaves its files, which
    are what the earlier entry says of them and stay postprocessing's."""
    results_dir = os.path.dirname(os.path.normpath(campaign_dir))
    transient = os.path.join(campaign_dir, os.path.dirname(POSTPROCESSING_RECORD))
    try:
        with open(os.path.join(campaign_dir, POSTPROCESSING_RECORD), "rb") as fh:
            earlier = postprocessing_entries(fh.read()) or []
    except FileNotFoundError:
        return []

    def from_results(path: str) -> str:
        return os.path.relpath(os.path.join(transient, path), results_dir)

    written = {os.path.normpath(e["output"]) for e in entries if e.get("output")}
    left = []
    for entry in earlier:
        output = from_results(entry["output"]) if entry.get("output") else ""
        if output and output not in written and _marked(os.path.join(results_dir, output)):
            left.append({**entry, "output": output,
                         "sources": [from_results(p) for p in entry.get("sources") or []]})
    return left


def _first_line(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline()
    except (OSError, UnicodeDecodeError):
        return ""


def _marked(path: str) -> bool:
    return _first_line(path).startswith(RUN_FILE_MARK)


def _ours(path: str, recorded: frozenset, rel: str, header=None) -> bool:
    """Whether the run file at *path* is postprocessing's: named as its output by an earlier
    pass's record, written by a step's rows (its first line says so), or a file the step knows
    as its own by its *header*
    (:attr:`~.postprocessing_plugins.BasePostprocessingPlugin.own_headers`)."""
    if rel in recorded:
        return True
    return _marked(path) or (
        header is not None and _first_line(path).rstrip("\r\n") == ",".join(header))


def _claimed_elsewhere(run, table: str, recorded: frozenset, campaign_dir: str, header) -> str:
    """The file of *run*, not postprocessing's own ``<table>.csv``, that is its table *table* --
    whatever its name, since a table is named after a file's stem -- or ``""``."""
    path = os.path.join(run.path, f"{table}.csv")
    rel = os.path.relpath(path, campaign_dir).replace(os.sep, "/")
    if os.path.exists(path) and not _ours(path, recorded, rel, header):
        return rel
    found = run_files(run.path)
    if table in found.refused:
        return f"{run.key} ({found.refused[table]})"
    held = found.tables.get(table)
    if held is None or os.path.abspath(held) == os.path.abspath(path):
        return ""
    return os.path.relpath(held, campaign_dir).replace(os.sep, "/")


def _write_run_files(campaign_dir: str, plugin_name: str, params: dict,
                     rows: Dict[str, pa.Table], runs, own_headers=None,
                     others: Collection[str] = ()) -> List[dict]:
    """Keep what a step handed over at the campaign's end as each run's own file,
    ``<run>/<table>.csv``, which is the run's table of that name; the provenance entries.

    Only postprocessing's own files are written over or removed -- a run with no row loses the
    one an earlier pass wrote. *own_headers* (``{table: columns}``) is how a step knows files it
    wrote itself; *others* are the files other steps of this pass wrote, which are never this
    step's. A file the run recorded, or anything else wrote, that is the table is
    refused, naming it: the step's table and the run's file would be one table twice, and
    the run's records are never written over. So is a table the decoder builds itself, or
    builds from the runs' recordings: the file would be written and never read.
    """
    from robovast.execution.campaign_archive import \
        postprocessing_outputs  # pylint: disable=import-outside-toplevel
    from robovast_decode.build import \
        recorded_tables  # pylint: disable=import-outside-toplevel
    from robovast_decode.layout import \
        decoder_config  # pylint: disable=import-outside-toplevel
    results_dir = os.path.dirname(os.path.normpath(campaign_dir))
    since = generation(campaign_dir)
    for table in sorted(rows):
        problem = output_name_problem(table)
        if problem:
            raise ValueError(f"{plugin_name}: {problem}")
        if held_rows := rows[table].num_rows:
            if not set(rows[table].column_names) - _RUN_COLUMNS:
                raise ValueError(
                    f"{plugin_name}: the {held_rows} row(s) of {table} have no column but the run "
                    "they name, and a run's file holds none of those; give them a value")
    recorded_by = recorded_tables(campaign_dir, decoder_config(campaign_dir),
                                  [run.key for run in runs])
    taken = {table: sorted(recorded_by[table]) for table in rows if table in recorded_by}
    if taken:
        table, keys = sorted(taken.items())[0]
        raise ValueError(
            f"{plugin_name}: {table!r} is a table the decoder builds from the recordings of "
            f"{', '.join(keys[:3])}{' and more' if len(keys) > 3 else ''}, and a run's file of "
            f"that name is not read as it; name the step's table otherwise")
    recorded = postprocessing_outputs(campaign_dir)
    collisions = []
    for table in sorted(rows):
        for run in runs:
            other = os.path.relpath(os.path.join(run.path, f"{table}.csv"), results_dir)
            if other not in others:
                other = _claimed_elsewhere(run, table, recorded, campaign_dir,
                                           (own_headers or {}).get(table))
            if other:
                collisions.append(other)
    if collisions:
        shown = ", ".join(collisions[:3]) + (f" (+{len(collisions) - 3} more)"
                                              if len(collisions) > 3 else "")
        raise FileExistsError(
            f"{plugin_name} hands over {', '.join(sorted(rows))}, and the runs already have a "
            f"file of that table postprocessing did not write: {shown}. Rename the step's table, "
            f"or the run's file.")
    # Each run's table is entered as not current before its file changes, so a pass that
    # stops part-way leaves the runs it reached to be built again, never a table read as
    # current from the file before; and again after, over a build that read the file before.
    writes, removals = [], []
    stale = {"schemas": {}, "tables": {}}
    for table, held in sorted(rows.items()):
        by_run = {f"{config_name}/{run_id}": mine for (config_name, run_id), mine
                  in held.to_pandas().groupby(["config_name", "run_id"], sort=False)}
        for run in runs:
            mine = by_run.get(run.key)
            path = os.path.join(run.path, f"{table}.csv")
            if mine is None:
                if os.path.exists(path):
                    removals.append(path)       # postprocessing's own, checked above
                    record_run_absent(stale, table, run.key, sources={}, complete=False)
                continue
            writes.append((path, mine))
            record_run_absent(stale, table, run.key, sources={}, complete=False)
    commit_segment(campaign_dir, stale, since)
    for path in removals:
        os.unlink(path)
    entries = []
    for path, mine in writes:
        tmp = f"{path}.incoming"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(f"{RUN_FILE_MARK}{plugin_name}\n")
            # Text quoted: a header that begins with "#" would be read as the preamble.
            mine.drop(columns=sorted(_RUN_COLUMNS)).to_csv(
                fh, index=False, quoting=csv.QUOTE_NONNUMERIC)
        os.replace(tmp, path)
        entries.append({"output": os.path.relpath(path, results_dir), "sources": [],
                        "plugin": plugin_name, "params": params})
    commit_segment(campaign_dir, stale, since)
    return entries


def _accepts(plugin_func: callable, name: str) -> bool:
    """Whether *plugin_func* declares keyword *name* (or absorbs it with ``**kwargs``).

    Plugins are user-supplied callables, so a keyword this package adds cannot simply be
    passed to all of them: one that does not declare it raises ``TypeError`` and its step
    fails with an argument error over a feature it was never asked to have.

    An unreadable signature is treated as "does not accept": builtins and C callables have
    none, and not passing an optional keyword only costs the plugin that feature.
    """
    try:
        sig = inspect.signature(plugin_func)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind is not inspect.Parameter.POSITIONAL_ONLY:
            return True
    return False


def execute_postprocessing_plugin(
    plugin_name: str,
    plugin_func: callable,
    params: dict,
    results_dir: str,
    config_dir: str,
    provenance_file: Optional[str] = None,
    debug: bool = False,
    force: bool = False,
    should_stop=None,
) -> Tuple[bool, str, List[dict]]:
    """Execute a postprocessing plugin with parameters.

    Args:
        plugin_name: Name of the plugin
        plugin_func: The plugin function to call
        params: Dictionary of parameters for the plugin
        results_dir: Path to the campaign-<id> directory
        config_dir: Directory containing the configuration file
        provenance_file: Optional path for a plugin to write provenance JSON to
        should_stop: Predicate a long step polls to abandon its work early. Passed only
            to plugins whose signature accepts it, so a plugin that cannot be interrupted
            -- including every third-party one written before this existed -- is called
            exactly as before rather than failing on an argument it never declared.

    Returns:
        Tuple of (success, message, provenance_entries)
    """
    kwargs = {
        'results_dir': results_dir,
        'config_dir': config_dir,
        **params,
    }
    if provenance_file is not None:
        kwargs['provenance_file'] = provenance_file
    if debug:
        kwargs['debug'] = debug
    if force:
        kwargs['force'] = force
    if should_stop is not None and _accepts(plugin_func, 'should_stop'):
        kwargs['should_stop'] = should_stop

    try:
        result = plugin_func(**kwargs)
        if isinstance(result, (list, tuple)) and len(result) >= 3:
            success, message, entries = result[0], result[1], result[2]
            return success, message, entries if isinstance(entries, list) else []
        if isinstance(result, (list, tuple)) and len(result) >= 2:
            success, message = result[0], result[1]
        else:
            success, message = result
        # Collect provenance the plugin wrote to its file, if it did
        entries = []
        if provenance_file and os.path.isfile(provenance_file):
            try:
                with open(provenance_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    entries = data.get('entries', [])
            except (json.JSONDecodeError, OSError):
                pass
        return success, message, entries
    except TypeError as e:
        return False, f"Plugin '{plugin_name}' argument error: {e}", []
    except Exception as e:
        return False, f"Plugin '{plugin_name}' execution error: {e}", []


#: What a cause-shaped line looks like. A failing step's first line is usually its exit status
#: ("Command failed with exit code 1"), which says THAT it failed and nothing about why;
#: the reason is further down, in the tool's own output. Two shapes cover nearly all of it: a
#: line a tool prefixes ("Error: ...", "usage: ..."), and a Python exception line, whose class
#: name carries the word rather than starting with it -- ``ValueError: no such column`` is the
#: line that matters and begins with a V.
_CAUSE_RE = re.compile(
    r"^([A-Za-z_][\w.]*(Error|Exception)\b|error|fatal|traceback|exception|usage:)",
    re.IGNORECASE,
)

#: How much of the cause to carry. The field is read in a campaign list and a tooltip, so it must
#: stay one glanceable line -- but a truncated cause still names the thing that went wrong, which
#: an exit code never does.
_CAUSE_CHARS = 300


def _failure_summary(message: object) -> str:
    """One line for the status field: what failed, and -- where the output says so -- why.

    The first line alone is not enough: it is usually the exit status, which reaches the
    campaign list, the web UI and the MCP status while the line that says what to fix stays in
    a log nobody reads until they are already stuck.

    So: the first line leads, and the LAST cause-shaped line is appended when there is one.
    Last rather than first because a traceback ends with its exception; a tool that prints one
    error prints it once, so the two coincide.
    """
    lines = [line.strip() for line in str(message).strip().splitlines() if line.strip()]
    if not lines:
        return "failed (no output)"
    head = lines[0]
    causes = [line for line in lines[1:] if _CAUSE_RE.match(line)]
    if not causes:
        return head
    cause = causes[-1]
    if len(cause) > _CAUSE_CHARS:
        cause = cause[:_CAUSE_CHARS - 1] + "…"
    return f"{head} — {cause}"


def validate_postprocessing_command(command: str | dict, plugins: Dict[str, callable]) -> tuple[bool, str]:
    """Validate a postprocessing command.

    Args:
        command: Command as string (simple name) or dict (name as key with parameters)
        plugins: Dictionary of available plugins

    Returns:
        Tuple of (is_valid, error_message)
    """
    # Parse command to get plugin name
    if isinstance(command, str):
        plugin_name = command
    elif isinstance(command, dict):
        if len(command) != 1:
            return False, f"Postprocessing command dict must have exactly one key (the plugin name), got {len(command)}"
        plugin_name = list(command.keys())[0]
    else:
        return False, f"Postprocessing command must be a string or dict, got {type(command)}"

    # Local file references (``./path.py:Class``) are resolved at run time
    # relative to the config dir, so they are valid here regardless of entry points. A
    # decoder entry configures how tables are built and names no plugin.
    if is_file_ref(plugin_name) or is_decoder_command(command):
        return True, ""

    if plugin_name not in plugins:
        available = ', '.join(sorted(plugins.keys()))
        return False, (
            f"Unknown postprocessing plugin: '{plugin_name}'. "
            f"Available plugins: {available if available else 'none'}. "
            f"Use 'vast results postprocess-commands' to list all plugins."
        )

    return True, ""


def get_postprocessing_commands(config_path: str) -> List[dict]:
    """Get postprocessing commands from a .vast configuration file.

    Args:
        config_path: Path to .vast configuration file

    Returns:
        List of postprocessing commands (dicts) or empty list if none defined
    """
    data_config = load_config(config_path, subsection="results_processing", allow_missing=True)
    if data_config is None:
        return []
    else:
        postprocessing_cmds = data_config.get("postprocessing", [])
        if postprocessing_cmds is None:
            return []
        else:
            return postprocessing_cmds


def campaign_postprocessing_commands(vast_path: str, skip=None, output=None) -> List:
    """The steps a campaign's postprocessing runs, in order: its own entries, less *skip*
    and less the decoder entries, which configure how its tables are built."""
    skip_set = set(skip or ())
    kept = []
    for command in get_postprocessing_commands(vast_path):
        if is_decoder_command(command):
            continue
        name = command if isinstance(command, str) else next(iter(command))
        if name in skip_set:
            if output is not None:
                output(f"Skipping: {name}")
            continue
        kept.append(command)
    return kept


def _write_postprocessing_provenance_yaml(
    campaign_dir: str,
    entries: List[dict],
) -> None:
    """Write postprocessing.yaml under campaign-<id>/_transient/ with all provenance entries.

    Raises ``OSError`` when the record cannot be written: it is what says the campaign is
    postprocessed, so a pass that could not write it has not finished.

    Args:
        campaign_dir: Path to the campaign-<id> directory.
        entries: List of provenance entry dicts.
    """
    transient_dir = Path(campaign_dir) / "_transient"
    transient_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = transient_dir / "postprocessing.yaml"

    # Paths in entries are relative to results_dir (parent of campaign_dir).
    # Rewrite them to be relative to transient_dir so the yaml is self-contained.
    results_dir_path = Path(campaign_dir).parent

    def _rel_to_transient(p: str) -> str:
        if not p:
            return p
        try:
            return str(Path(os.path.relpath(results_dir_path / p, transient_dir)))
        except (ValueError, TypeError):
            return p

    relative_entries = []
    for ent in entries:
        relative_entries.append({
            "output": _rel_to_transient(ent.get("output") or ""),
            "sources": [_rel_to_transient(s) for s in (ent.get("sources") or [])],
            "plugin": ent.get("plugin", ""),
            "params": ent.get("params") or {},
        })

    data: dict = {
        "generated_by": "robovast",
        "entries": relative_entries,
    }
    # Written beside it and renamed into place: a write that fails part-way must not leave a
    # truncated record, which a reader would take for a finished pass.
    fd, tmp_path = tempfile.mkstemp(dir=transient_dir, prefix=".postprocessing.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.dump(
                data,
                f,
                default_flow_style=False,
                sort_keys=False,
                allow_unicode=True,
            )
        os.replace(tmp_path, yaml_path)
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise



def campaign_defines_postprocessing(campaign_dir: str) -> bool:
    """True if *campaign_dir*'s snapshotted config defines postprocessing commands.

    Reads the campaign's own ``_config/*.vast`` — the authoritative config
    ``run_postprocessing`` uses — so the answer is per-campaign, not "some campaign
    under a results dir". Used to decide whether a finished campaign's stored data is
    the *postprocessed* archive or the minimal pre-postprocess data: a ``.vast`` with
    no ``results_processing.postprocessing`` entries yields the minimal data even
    though the run still reaches ``finished``.
    """
    found = campaign_vast_or_none(campaign_dir)
    return found is not None and bool(get_postprocessing_commands(str(found)))


def is_postprocessing_needed(
        results_dir: str,
        vast_file: Optional[str] = None,
) -> bool:
    """Check whether postprocessing needs to run for *results_dir*.

    Returns ``True`` when postprocessing commands are configured.

    Returns ``False`` when no postprocessing commands are configured or the
    results directory / vast file cannot be found.

    Args:
        results_dir: Directory containing run results (parent of campaign-* dirs).
        vast_file: Optional explicit path to a ``.vast`` file.

    Returns:
        ``True`` if postprocessing should be run, ``False`` otherwise.
    """
    # Same normalisation as run_postprocessing, so the two agree on which directory a
    # relative path names before one of them answers a question about the other's work.
    results_dir = os.path.abspath(results_dir)
    if not os.path.exists(results_dir):
        return False

    if vast_file is not None:
        if not os.path.isfile(vast_file):
            return False
        vast_path = os.path.abspath(vast_file)
    else:
        vast_path, _ = find_campaign_vast_file(results_dir)
        if vast_path is None:
            return False

    commands = get_postprocessing_commands(vast_path)
    return bool(commands)


def run_postprocessing(  # pylint: disable=too-many-return-statements,too-many-branches
        results_dir: str,
        output_callback=None,
        force: bool = False,
        vast_file: Optional[str] = None,
        debug: bool = False,
        skip: Optional[List[str]] = None,
        skip_metadata: bool = False,
        campaign: Optional[str] = None,
        should_stop=None,
        replay: bool = False,
        table_builder=None,
):
    """Run what ends **one campaign**: its steps, its tables, its provenance, its metadata.

    One call processes exactly one campaign -- the one named by *campaign*, or the most
    recent under *results_dir* -- with that campaign's own ``_config/`` snapshot, unless
    *vast_file* names another.

    Args:
        results_dir: Directory containing campaigns.
        output_callback: Called with each progress line.
        force: Clear the campaign's built tables first, so everything declared is built again
            -- by this decoder, from the records.
        vast_file: An explicit ``.vast`` to read instead of the campaign's own.
        debug: Pass each plugin's full output through rather than its summary line.
        skip: Step names to leave out.
        skip_metadata: Leave out the metadata record.
        campaign: Which campaign directory to process; ``None`` is the most recent.
        should_stop: Polled between steps, and handed to the steps that can honour it
            mid-flight, so a stopped campaign stops here in seconds. A cancelled pass never
            writes the provenance record, so it never reads as postprocessed.
        replay: Clear the campaign's tables and build every table its records can give, for
            every run -- not only the declared ones -- before the campaign-end pass. A
            replay yields the rows a live watcher wrote as the runs went.
        table_builder: Builds the campaign-end pass's tables elsewhere than in this process
            -- in parts, on the cluster the runs ran on -- as ``(tables, runs=keys)`` for
            the runs some declared table is missing for, or ``(None)`` for every table of
            every run in a replay. A failure of it fails the pass, and a stop cancels it;
            nothing it was given is then built in this process.

    Returns:
        ``(success, message)``. A cancelled run returns ``(False, POSTPROCESSING_CANCELLED)``.
    """
    def output(msg):
        if output_callback:
            output_callback(msg)
        else:
            print(msg)

    results_dir = os.path.abspath(results_dir)
    if not os.path.exists(results_dir):
        return False, f"Results directory does not exist: {results_dir}"

    if campaign is None:
        _vast, _config_dir = find_campaign_vast_file(results_dir)
        if _vast is None:
            return False, (
                f"No .vast file found in any campaign-*/_config/ directory under: {results_dir}\n"
                "Ensure at least one execution campaign has been completed."
            )
        campaign = os.path.basename(str(Path(_config_dir).parent))
    campaign_dir = os.path.join(results_dir, campaign)
    if not os.path.isdir(campaign_dir):
        return False, f"Campaign {campaign!r} not found under {results_dir}"
    output(f"Campaign: {campaign}")

    if vast_file is not None:
        if not os.path.isfile(vast_file):
            return False, f"Override .vast file does not exist: {vast_file}"
        vast_path = os.path.abspath(vast_file)
        config_dir = os.path.dirname(vast_path)
        output(f"Using override config: {vast_path}")
    else:
        config_dir = os.path.join(campaign_dir, "_config")
        found = campaign_vast_or_none(campaign_dir)
        if found is None:
            # Absent and empty are different faults: a campaign whose results live elsewhere
            # has no `_config/` here at all.
            return False, (
                f"No frozen config in {config_dir}, so {campaign!r}'s configuration cannot "
                f"be read." + ("" if os.path.isdir(config_dir) else
                               f" That directory does not exist: the campaign's results were "
                               f"never projected into {results_dir}."))
        vast_path = str(found)
        output(f"Using config from campaign {campaign}: {vast_path}")

    # The campaign's declared `plugins:` importable here, installed into its own
    # .robovast_plugins/ if absent, so a re-run in a fresh process resolves them too.
    from robovast.common.config_plugins import \
        ensure_plugins_importable  # pylint: disable=import-outside-toplevel
    ensure_plugins_importable(campaign_dir, vast_path=vast_path)

    # The decoder builds this campaign's tables with its own configuration, which an edited
    # postprocessing block may just have changed.
    write_decoder_config(campaign_dir, vast_path)
    if force or replay:
        freed = clear_tables(campaign_dir)
        output(f"{'Replay' if replay else 'Force mode'}: cleared the campaign's tables "
               f"({freed // (1024 * 1024)} MiB); "
               + ("every table the records can give is built again" if replay
                  else "what is declared is built again"))

    plugins = load_postprocessing_plugins()
    commands = campaign_postprocessing_commands(vast_path, skip=skip, output=output)
    for command in commands:
        is_valid, error_msg = validate_postprocessing_command(command, plugins)
        if not is_valid:
            return False, error_msg

    success = True
    # What failed, and why -- carried into the returned message, which is where the status
    # (``postprocessing_error``, the campaign view's failure box) is read from.
    failures: List[str] = []
    all_provenance_entries: List[dict] = []
    # What steps that hand rows over handed, for the steps after them; the campaign's runs.
    earlier: Dict[str, pd.DataFrame] = {}
    producers: Dict[str, str] = {}
    runs = None
    with tempfile.TemporaryDirectory(prefix="robovast_provenance_") as temp_dir:
        for i, command in enumerate(commands, 1):
            if should_stop is not None and should_stop():
                output(f"⏹  {POSTPROCESSING_CANCELLED}")
                return False, POSTPROCESSING_CANCELLED
            plugin_name = command if isinstance(command, str) else list(command.keys())[0]
            params = {} if isinstance(command, str) else (command[plugin_name] or {})
            if isinstance(command, dict) and (len(command) != 1 or not isinstance(params, dict)):
                output(f"[{i}/{len(commands)}] ✗ Invalid command format: {command!r}")
                failures.append(f"command {i}: a name, or a one-key mapping to parameters")
                success = False
                continue
            display_cmd = f"{plugin_name} (params: {params})" if params else plugin_name
            try:
                plugin_func = resolve_postprocessing_plugin(plugin_name, config_dir, plugins)
            except (KeyError, ValueError, ImportError, FileNotFoundError, AttributeError) as e:
                output(f"[{i}/{len(commands)}] ✗ {e}")
                failures.append(f"{plugin_name}: {e}")
                success = False
                continue
            output(f"[{i}/{len(commands)}] Executing: {display_cmd}")
            if hands_rows_over(plugin_func):
                # Every run's rows, kept as each run's own file: the campaign's tables.
                runs = runs if runs is not None else find_runs(campaign_dir)
                try:
                    claim_outputs(producers, plugin_func, plugin_name)
                    handed = derive_step(
                        plugin_func, plugin_name, params,
                        StepData([Scope(campaign_dir)], earlier,
                                 lambda line, step=plugin_name: output(f"  {step}: {line}"),
                                 trace=False),
                        runs, config_dir,
                        os.path.basename(os.path.normpath(campaign_dir)))
                    entries = _write_run_files(campaign_dir, plugin_name, params, handed, runs,
                                               getattr(plugin_func, "own_headers", None),
                                               {os.path.normpath(e["output"])
                                                for e in all_provenance_entries
                                                if e.get("output")})
                except Exception as exc:  # pylint: disable=broad-except
                    plugin_success, message, entries = False, f"{type(exc).__name__}: {exc}", []
                else:
                    earlier.update({t: h.to_pandas() for t, h in handed.items()})
                    plugin_success = True
                    message = (f"{plugin_name} wrote {', '.join(sorted(handed))} for the "
                               f"runs it measured ({len(entries)} file(s))")
            else:
                plugin_success, message, entries = execute_postprocessing_plugin(
                    plugin_name=plugin_name, plugin_func=plugin_func, params=params,
                    results_dir=campaign_dir, config_dir=config_dir,
                    provenance_file=os.path.join(temp_dir, f"{plugin_name}_provenance.json"),
                    debug=debug, force=force, should_stop=should_stop)
            all_provenance_entries.extend(entries)
            if not plugin_success:
                output(f"✗ {message}")
                failures.append(f"{plugin_name}: {_failure_summary(message)}")
                success = False
                continue
            output(f"✓ {message if debug else message.splitlines()[0]}")

    if should_stop is not None and should_stop():
        output(f"⏹  {POSTPROCESSING_CANCELLED}")
        return False, POSTPROCESSING_CANCELLED

    if failures:
        all_provenance_entries.extend(_left_by_earlier(campaign_dir, all_provenance_entries))

    _record_campaign_providers(campaign_dir, output)

    # The campaign-end pass. Its failures fail postprocessing, without a fallback: the records
    # are untouched and re-running builds again, while continuing quietly would let
    # "postprocessed" stop meaning "what it declares is there".
    tables = declared_tables(vast_path)

    def _progress(done, total):
        if done == total or done % 25 == 0:
            output(f"  built {done}/{total} run(s)")

    problems = []
    def cluster_failed(exc: Exception) -> Tuple[bool, str]:
        # A stop that ended the builder is a stop; anything else fails the pass by name, never
        # falling back to decoding every missing run in this process.
        if should_stop is not None and should_stop():
            output(f"⏹  {POSTPROCESSING_CANCELLED}")
            return False, POSTPROCESSING_CANCELLED
        output(f"✗ the tables could not be built on the cluster: {exc}")
        return False, "; ".join(failures + [f"tables: the cluster build failed: {exc}"])

    if table_builder is not None and replay:
        output("Building every table in parts on the cluster")
        try:
            built = table_builder(None)
        except Exception as exc:  # pylint: disable=broad-except
            return cluster_failed(exc)
        output(f"✓ {len(built.compacted)} table(s) built on the cluster, one file each")
    elif table_builder is not None:
        # The runs a search's batches built already are not built again: only those some
        # declared table is missing for go to the cluster.
        from robovast_data import Engine  # noqa: PLC0415
        from robovast_decode.build import unsettled  # noqa: PLC0415
        from robovast_decode.layout import decoder_config  # noqa: PLC0415
        names = Engine([Scope(campaign_dir)]).tables_for(tables)
        config = decoder_config(campaign_dir)
        missing = unsettled(campaign_dir, [r.key for r in find_runs(campaign_dir)], names,
                            config)
        if not missing:
            output(f"✓ {len(tables)} declared table(s) built for every run already")
        else:
            output(f"Building {len(tables)} declared table(s) of {len(missing)} run(s) in "
                   "parts on the cluster")
            try:
                table_builder(names, runs=missing)
            except Exception as exc:  # pylint: disable=broad-except
                return cluster_failed(exc)
            left = unsettled(campaign_dir, missing, names, config)
            output(f"✓ the tables of {len(missing) - len(left)} run(s) built on the cluster"
                   + (f", {len(left)} still lacking some" if left else ""))
    if replay:
        output("Replaying every table the records can give, for every run")
        problems = replay_tables(campaign_dir, progress=_progress)
    output(f"Building {len(tables)} declared table(s): {', '.join(tables)}")
    problems += [p for p in build_tables(campaign_dir, tables, progress=_progress)
                 if p not in problems]
    if problems:
        shown = "; ".join(str(p) for p in problems[:3])
        more = f" (+{len(problems) - 3} more)" if len(problems) > 3 else ""
        output(f"✗ {len(problems)} table(s) could not be built for some runs: {shown}{more}")
        failures.append(f"tables: {shown}{more}")
        success = False
    else:
        output("✓ declared tables built")
    try:
        compacted = compact_tables(campaign_dir)
    except OSError as exc:
        output(f"✗ the tables could not be compacted into one file each: {exc}")
        failures.append(f"compacting the tables: {exc}")
        success = False
    else:
        for table, why in sorted(compacted.skipped.items()):
            output(f"  {table} left one file per run: {why}")
        for table, keys in sorted(compacted.left.items()):
            output(f"  {table}: {len(keys)} run(s) built again meanwhile keep their own files")
        if compacted.compacted:
            output(f"✓ {len(compacted.compacted)} table(s) compacted into one file each "
                   f"({compacted.bytes_before / 1e6:.0f} MB -> {compacted.bytes_after / 1e6:.0f} MB)")
    if should_stop is not None and should_stop():
        output(f"⏹  {POSTPROCESSING_CANCELLED}")
        return False, POSTPROCESSING_CANCELLED
    graded = write_run_health(campaign_dir, vast_path)
    output(f"✓ run_health: {graded} row(s)")
    write_postprocessing_steps(campaign_dir, all_provenance_entries)

    # The provenance record is written LAST among the derived data: it is the evidence that a
    # campaign is postprocessed, both for the archive variant and for `Status.postprocessed`,
    # and a file has no way to say "finished" but when it is written. Written before the
    # metadata step, and still written when that fails: it records what was derived, which is
    # true either way -- the failure is carried by the return below.
    try:
        _write_postprocessing_provenance_yaml(campaign_dir, all_provenance_entries)
    except OSError as exc:
        # Without it the campaign does not read as postprocessed, whatever was derived.
        output(f"✗ the postprocessing record could not be written: {exc}")
        failures.append(f"the postprocessing record could not be written: {exc}")
        success = False

    meta_failure = ""
    if skip_metadata:
        output("Skipping metadata generation")
    else:
        meta_success, meta_msg = generate_campaign_metadata(
            results_dir, vast_file=vast_file, output_callback=output_callback,
            campaign=campaign,
        )
        if not meta_success:
            # A failure, not a warning: what goes unwritten is the campaign's FAIR provenance
            # record, and a warning would let it export and be shared as complete.
            meta_failure = meta_msg
            output(f"Metadata generation failed: {meta_msg}")

    if success and not meta_failure:
        return True, "Postprocessing completed successfully!"

    reasons = []
    if failures:
        detail = "; ".join(failures[:3])
        more = f" (+{len(failures) - 3} more)" if len(failures) > 3 else ""
        reasons.append(f"{len(failures)} step(s) — {detail}{more}")
    if meta_failure:
        reasons.append(
            f"the campaign has no FAIR provenance record: {meta_failure}. Its tables are "
            "complete and queryable; re-running postprocessing writes the record")
    return False, "Postprocessing failed: " + " | ".join(reasons)


def _campaign_provider_records(campaign_dir) -> Tuple[list, int]:
    """``(records, read)``: every DISTINCT container distributions record, and how many were read.

    ``_jobs/[<batch>/]job-N/`` is the shared job-artifact layout -- see
    :mod:`robovast_decode.run_slices`, and :mod:`robovast_decode.resource_usage` for the
    sibling that reads ``resource_usage_<container>.csv`` out of the same directories. The batch level
    is optional (an unpacked campaign has none), so the walk is recursive rather than
    assuming either shape.

    Per CONTAINER, because that is how they were written: in the ROS shape the simulator runs
    in a container of its own, so a record from the main container alone would name none of the
    campaign's asset providers.

    **Each distinct record once.** Every job's containers run the same few images, so their
    records repeat -- and a record parses to hundreds of KB of objects, which over a campaign
    of thousands of jobs is more than the host step's memory. Identical bytes are skipped
    before they are parsed, which leaves the union :func:`providers_from_records` takes unchanged: it
    keeps the first value it meets, and the first copy is kept in the same sorted order.
    """
    import glob  # pylint: disable=import-outside-toplevel
    import hashlib  # pylint: disable=import-outside-toplevel

    pattern = os.path.join(str(campaign_dir), "_jobs", "**", "distributions_*.json")
    records, read = [], 0
    usable = {}           # digest -> whether those bytes are a record
    for path in sorted(glob.glob(pattern, recursive=True)):
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue          # one unreadable container's record is not the campaign's answer
        digest = hashlib.sha256(raw).digest()
        if digest not in usable:
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            usable[digest] = isinstance(data, dict)
            if usable[digest]:
                records.append(data)
        if usable[digest]:
            read += 1
    return records, read


def _record_campaign_providers(campaign_dir, output) -> None:
    """Write ``_execution/providers.yaml``: which distributions supplied this campaign's assets.

    Derived here, at the end of the campaign, rather than when the campaign was prepared. The question is
    "which installed distributions register a provider group", and only a container can answer
    it -- the packages are in its image and nowhere else. Prepared instead by walking the
    preparing process's own interpreter, the answer was right on a machine with roqsim
    installed beside the service and empty in the service pod, which carries no simulator,
    so a campaign that used three private providers recorded none.

    Postprocessing is the one place every runner runs, so there is no second implementation
    of the sequence.

    Three states, and the distinction is the point. Populated is "these providers"; empty is
    "asked, and there were none"; ABSENT is "could not ask", which
    :func:`read_providers_record` documents as unknown and the publication gate classifies as
    opaque. No records, or no groups to filter by, means the question was never put -- so the
    record is left absent rather than written empty, because an empty one claims a campaign
    depended on nothing.
    """
    from robovast.common.campaign_data import (  # pylint: disable=import-outside-toplevel
        campaign_asset_groups, write_providers_record)
    from robovast.common.config_plugins import \
        providers_from_records  # pylint: disable=import-outside-toplevel

    try:
        records, read = _campaign_provider_records(campaign_dir)
        groups = campaign_asset_groups(campaign_dir)
        if not records or not groups:
            output(
                "Not recording asset providers: "
                + ("no container recorded its distributions (a campaign whose runs predate "
                   "that record, or never started)" if not records else
                   "this campaign's simulator backend could not be resolved here, so there is "
                   "no set of provider groups to filter by")
                + " -- leaving the record absent (unknown) rather than empty.")
            return
        providers = providers_from_records(records, groups)
        write_providers_record(campaign_dir, providers)
        output(f"✓ recorded {len(providers)} asset provider(s) from "
               f"{read} container record(s), {len(records)} distinct")
    except Exception as e:  # pylint: disable=broad-except
        output(f"Warning: could not record asset providers: {e}")
