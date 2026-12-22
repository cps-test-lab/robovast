# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""What reading one built run costs in catalog does not depend on the campaign's size.

A query scoped to one run -- a notebook's ``table(name, config, run)``, a run view, a search
plugin reading the run it scores -- reads that run's entries, from a process that has not
read the catalog before. Its cost must be the run's, not the campaign's.
"""

from pathlib import Path

from robovast_data import Engine, Scope
from robovast_data import engine as engine_module
from robovast_decode import tables as tables_module
from robovast_decode.build import build
from tests.robovast_data.conftest import write_store
from tests.robovast_decode.test_catalog_cost import (FLOOR, LARGE, SLACK, SMALL, catalog_bytes,
                                                     make_runs)


def forget_what_was_read() -> None:
    """Be a process that has not read the campaign's catalog yet."""
    for module in (engine_module, tables_module):
        for name in ("_MANIFESTS", "_SEGMENTS", "_SCHEMAS", "_VIEWS"):
            held = getattr(module, name, None)
            if held is not None:
                held.clear()


def cost_of_reading_one_run(tmp_path: Path, built: int, monkeypatch) -> dict:
    campaign = tmp_path / f"camp-{built}"
    make_runs(campaign, range(100, 100 + built))
    write_store(campaign, {"cfg": {"runs": {i: "passed" for i in range(100, 100 + built)}}})
    build(str(campaign), tables=["metrics"])
    forget_what_was_read()
    with monkeypatch.context() as patch:
        tally = catalog_bytes(patch, str(campaign / ".cache"))
        rows = Engine([Scope(str(campaign), "cfg", 101)], workers=1).arrow(
            "SELECT run_id, value FROM metrics")
    assert rows.num_rows == 1
    return tally


def test_reading_one_run_costs_the_same_catalog_bytes_in_a_larger_campaign(tmp_path,
                                                                            monkeypatch):
    small = cost_of_reading_one_run(tmp_path, SMALL, monkeypatch)
    large = cost_of_reading_one_run(tmp_path, LARGE, monkeypatch)
    assert small["written"] == large["written"] == 0, "reading a built run wrote the catalog"
    assert large["read"] <= small["read"] * SLACK + FLOOR, (
        f"reading one run read {large['read']} catalog bytes in a campaign of {LARGE} runs "
        f"and {small['read']} in one of {SMALL}")
