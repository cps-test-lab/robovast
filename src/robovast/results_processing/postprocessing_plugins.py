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

"""Built-in postprocessing steps: run a script.

A campaign's tables are not a step: the decoder builds them from its records when something
names them (:mod:`robovast_data`). The steps here are what a campaign asks to *run* at its
end, beside any plugin it names by entry point or ``./path.py:Class``.

All plugins inherit from :class:`BasePostprocessingPlugin` and implement
:meth:`~BasePostprocessingPlugin.__call__`, which gets the campaign directory, the directory
of the ``.vast`` for resolving relative paths, and the entry's own parameters, and returns
``(success, message)``. A plugin may override :meth:`~BasePostprocessingPlugin.get_files_to_copy`
to have files it needs copied into ``_config/``.

Configuration format:
    postprocessing:
      - plugin_name:
          param1: value1
          param2: value2
      - simple_plugin_name
"""
import os
import subprocess
from typing import List, Mapping, Optional, Tuple


class BasePostprocessingPlugin:
    """Base class for class-based postprocessing plugins.

    Subclasses must implement :meth:`__call__` with the standard plugin
    signature.  Override :meth:`get_files_to_copy` to declare additional files
    that should be copied into the campaign ``_config/`` directory before
    execution (e.g. helper scripts referenced by the plugin).

    :attr:`tables` names the tables the step reads. A search builds them for a batch's runs
    before its steps run (:func:`~robovast.results_processing.campaign_tables.build_batch_tables`),
    where the runs ran, so a step reads tables already built. ``None`` says nothing about it,
    and a search then builds every table the batch's runs' records give. A step whose
    tables depend on its parameters answers :meth:`tables_for` instead.

    **A step that measures hands its rows over** rather than writing files: it names the
    tables it produces (:attr:`outputs`) and returns their rows from :meth:`derive`. The
    driver keeps them -- a search's batch as its trace (:mod:`robovast.search.trace`), which
    the extractor scores; the campaign's end as each run's own file -- so the step reads only
    what it is handed and the same code runs wherever the driver runs it. A search's
    ``postprocessing:`` takes only such steps.
    """

    #: The tables the step reads; ``None`` for a step that does not say.
    tables: Optional[Tuple[str, ...]] = None

    #: The tables the step hands rows over for (:meth:`derive`); empty for a step that runs.
    outputs: Tuple[str, ...] = ()

    #: ``{table: columns}`` of a step that has files of its own in the runs' directories: a
    #: run's ``<table>.csv`` whose header is exactly these columns is the step's, and the
    #: campaign's end writes it anew. Any other file postprocessing did not write is the run's.
    own_headers: Mapping[str, Tuple[str, ...]] = {}

    def tables_for(self, params: dict) -> Optional[List[str]]:  # noqa: ARG002
        """The tables the step reads with *params*; :attr:`tables` unless overridden."""
        return None if self.tables is None else list(self.tables)

    def derive(self, data, runs, config_dir: str, **params) -> Mapping[str, object]:
        """The rows of each of :attr:`outputs` for *runs*, as ``{table: rows}``.

        Rows are a DataFrame or an Arrow table, each row naming its run in ``config_name``
        and ``run_id``; a run with nothing to measure has no row, and a table with no row at
        all is still returned, empty.

        Args:
            data: The runs' tables (a :class:`robovast_data.Data` over *runs*), with what an
                earlier step of the same pass produced readable under its table's name;
                ``data.of_run(run)`` is the same narrowed to one of them.
            runs: The runs, each with ``key``, ``config_name``, ``run_id`` and ``path`` (its
                directory, wherever the driver staged it; beside it, its configuration's
                ``_config/``, the files the configuration was resolved to).
            config_dir: Directory containing the .vast config file.
            **params: The entry's own parameters from the config.

        It reads nothing but these -- the tables *data* holds, the run directories and their
        configurations' ``_config/``, and *config_dir* -- and writes nothing, so a part staged
        for a Job gives the rows the campaign gives; what it cannot measure for want of an
        input it raises, naming the input.
        """
        raise NotImplementedError(f"{type(self).__name__} hands no rows over")

    def __call__(
        self,
        results_dir: str,
        config_dir: str,
        **kwargs,
    ) -> Tuple[bool, str]:
        """Execute the postprocessing plugin.

        Args:
            results_dir: Path to the campaign-<id> directory to process.
            config_dir: Directory containing the .vast config file (used to
                resolve relative paths).
            **kwargs: Plugin-specific keyword arguments from the config.

        Returns:
            Tuple of (success, message).
        """
        raise NotImplementedError("Subclasses must implement __call__.")

    def get_files_to_copy(self, config_dir: str, params: dict) -> List[str]:
        """Return file paths (relative to *config_dir*) that must be copied.

        Override this method to declare additional files that the plugin needs
        at execution time.  The returned paths are relative to *config_dir* and
        will be copied into the campaign ``_config/`` directory so that they
        are available as ``_config/<path>`` wherever the campaign is postprocessed.

        Args:
            config_dir: Absolute path to the directory containing the .vast
                config file.
            params: The plugin parameters dict from the .vast config, i.e. the
                same keyword arguments that will be passed to :meth:`__call__`.

        Returns:
            List of relative file paths (relative to *config_dir*) to copy.
        """
        return []


def output_name_problem(table) -> Optional[str]:
    """Why *table* cannot name a step's output, or ``None``: it is named as a run's own table
    is, ``[a-z0-9_]`` not starting with a digit, so a run's ``<table>.csv`` reads back as it,
    and is none the decoder builds itself (``runs``, ``run_health``, ``ground_truth_poses``
    and the others), whose name the decoder would read a run's file of as its own table."""
    # pylint: disable=import-outside-toplevel
    from robovast_decode.authored import table_name
    from robovast_decode.build import DERIVED_TABLES
    if not isinstance(table, str) or not table or table_name(f"{table}.csv") != table:
        return (f"{table!r} is not a table name: a step's table is named as a run's own table "
                "is, in lower-case letters, digits and '_', not starting with a digit")
    if table in DERIVED_TABLES:
        return (f"{table!r} is a table the decoder builds itself, and a run's file of that "
                "name is not read as it; name the step's table otherwise")
    return None


def hands_rows_over(plugin) -> bool:
    """Whether *plugin* is a step that hands rows over (:meth:`BasePostprocessingPlugin.derive`)."""
    return bool(getattr(plugin, "outputs", ())) and callable(getattr(plugin, "derive", None))


class Command(BasePostprocessingPlugin):
    """Execute an arbitrary command or script.

    Generic plugin that allows execution of any command or script path.
    Use this for custom scripts or when a specific plugin doesn't exist.

    The script (when given as a relative path) is automatically copied into
    the campaign ``_config/`` directory, so a re-run of the campaign's postprocessing
    finds it wherever it runs.

    Example usage in .vast config:

    .. code-block:: yaml

        postprocessing:
          - command:
              script: postprocess.sh
          - command:
              script: analyse.py
              args: [--arg, value]
          - command:
              script: /absolute/path/to/script.sh
    """

    def get_files_to_copy(self, config_dir: str, params: dict) -> List[str]:
        """Return the script path if it is a relative path that exists.

        Args:
            config_dir: Directory containing the .vast config file.
            params: Plugin parameters, expected to contain ``script``.

        Returns:
            List with the relative script path when it resolves to an
            existing file; empty list otherwise.
        """
        script = params.get('script')
        if not script or os.path.isabs(script):
            return []
        candidate = os.path.join(config_dir, script)
        if os.path.isfile(candidate):
            return [script]
        return []

    # The base takes a step's parameters as keywords; this step's are named.
    def __call__(  # pylint: disable=arguments-differ
        self,
        results_dir: str,
        config_dir: str,
        script: str,
        args: Optional[List[str]] = None,
        provenance_file: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Execute the configured script.

        Args:
            results_dir: Path to the campaign-<id> directory to process
            config_dir: Directory containing the config file (for resolving relative paths)
            script: Script path to execute (relative or absolute)
            args: Optional list of command-line arguments to pass to the script
            provenance_file: Optional path for provenance JSON (passed to script if it supports it)

        Returns:
            Tuple of (success, message)
        """
        # Resolve script path if not absolute
        script_path = script
        if not os.path.isabs(script_path) and config_dir:
            script_path = os.path.join(config_dir, script_path)

        if not os.path.exists(script_path):
            return False, f"Script not found: {script_path}"

        # A script can arrive non-executable: a workspace push from a filesystem or transport
        # that does not preserve POSIX modes lands it that way. Restored here, the one place
        # that execve()s the file -- one stat/chmod pair.

        if os.path.isfile(script_path) and not os.access(script_path, os.X_OK):
            try:
                mode = os.stat(script_path).st_mode
                os.chmod(script_path, mode | 0o111)
            except OSError:
                pass  # fall through; the exec below reports the real error if this didn't help

        # Build the full command, passing the provenance file to a script that takes one
        full_command = [script_path]
        if provenance_file:
            full_command.extend(["--provenance-file", provenance_file])
        if args:
            full_command.extend(args)
        full_command.append(results_dir)

        try:
            result = subprocess.run(
                full_command,
                cwd=results_dir,
                check=False,
                capture_output=True,
                text=True,
                env={**os.environ, 'PYTHONUNBUFFERED': '1'}
            )

            if result.returncode != 0:
                return False, f"Command failed with exit code {result.returncode}\n{result.stderr}"

            output = result.stdout.strip()
            return True, f"Command executed successfully\n{output}" if output else "Command executed successfully"

        except Exception as e:
            return False, f"Error executing command: {e}"
