# Copyright (C) 2026 Frederik Pasch
#
# SPDX-License-Identifier: Apache-2.0

"""Quadrotor metrics postprocessing plugin.

Per *run*, derives behaviour metrics from the raw ``trajectory.csv`` the sim writes and hands
them over as the run's row of the ``metrics`` table. This is the single place the SUT-specific
metric computation lives; it feeds both the analysis notebooks (``analysis_run.ipynb``, which
read each run's ``metrics.csv`` written when the campaign ends) and the search (the extractor
scores the batch's rows, kept as ``search.metrics``).

Used as a local-file postprocessing plugin (``./search/metrics.py:QuadMetrics``) in either
``results_processing.postprocessing`` (batch) or ``search.postprocessing`` (search).
"""

import csv
from pathlib import Path

import pandas as pd

from robovast.results_processing.postprocessing_plugins import \
    BasePostprocessingPlugin

#: The columns of a run's row, in order.
MEASURES = ("max_tilt", "drift_dist", "landing_speed", "control_effort")


def _metrics_for_run(run_dir: Path, trajectory: str) -> dict | None:
    path = run_dir / trajectory
    if not path.exists():
        return None
    ts, xs, vzs, tilts = [], [], [], []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            ts.append(float(row["t"]))
            xs.append(float(row["x"]))
            vzs.append(float(row["vz"]))
            tilts.append(abs(float(row["tilt"])))
    if not ts:
        return None
    # Integrate |tilt| over time for control effort.
    effort = sum(tilts[i] * (ts[i] - ts[i - 1]) for i in range(1, len(ts)))
    return {
        "max_tilt": max(tilts),
        "drift_dist": abs(xs[-1]),
        "landing_speed": abs(vzs[-1]),
        "control_effort": effort,
    }


class QuadMetrics(BasePostprocessingPlugin):
    """Hand over each run's ``metrics`` row from the trajectory the scenario wrote."""

    tables = ()  # reads each run's trajectory file, no table
    outputs = ("metrics",)

    def derive(  # pylint: disable=arguments-differ
            self, data, runs, config_dir: str, trajectory: str = "trajectory.csv") -> dict:
        del data, config_dir  # every input is the run's own file
        rows = []
        for run in runs:
            found = sorted(Path(run.path).rglob(trajectory))
            metrics = _metrics_for_run(found[0].parent, trajectory) if found else None
            if metrics is not None:
                rows.append({"config_name": run.config_name, "run_id": run.run_id, **metrics})
        return {"metrics": pd.DataFrame(rows, columns=["config_name", "run_id", *MEASURES])}
