# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""What reading one built run costs in catalog does not depend on the campaign's size.

A query scoped to one run -- a notebook's ``table(name, config, run)``, a run view, a search
plugin reading the run it scores -- reads that run's entries, from a process that has not
read the catalog before. Its cost must be the run's, not the campaign's.
"""

from pathlib import Path

import pytest

from robovast_data import Engine, Scope
from robovast_decode.build import build
from robovast_decode.compact import compact
from tests.robovast_data.conftest import write_store
from tests.robovast_decode.test_catalog_cost import (FLOOR, LARGE, SLACK, SMALL, catalog_bytes,
                                                     forget_what_was_read, make_runs)


def cost_of_reading_one_run(tmp_path: Path, built: int, monkeypatch, how: str) -> dict:
    campaign = tmp_path / f"camp-{built}"
    make_runs(campaign, range(100, 100 + built))
    write_store(campaign, {"cfg": {"runs": {i: "passed" for i in range(100, 100 + built)}}})
    if how == "bulk":
        # Worker processes, their runs committed by the parent in passes.
        Engine([Scope(str(campaign))], workers=2).ensure(["metrics"])
    else:
        build(str(campaign), tables=["metrics"])
    compacted = how == "compacted"
    if compacted:
        compact(str(campaign))
    forget_what_was_read()
    with monkeypatch.context() as patch:
        tally = catalog_bytes(patch, str(campaign / ".cache"))
        rows = Engine([Scope(str(campaign), "cfg", 101)], workers=1).arrow(
            "SELECT run_id, value FROM metrics")
    assert rows.num_rows == 1
    return tally


@pytest.mark.parametrize("how", ["built", "bulk", "compacted"])
def test_reading_one_run_costs_the_same_catalog_bytes_in_a_larger_campaign(tmp_path,
                                                                            monkeypatch, how):
    small = cost_of_reading_one_run(tmp_path, SMALL, monkeypatch, how)
    large = cost_of_reading_one_run(tmp_path, LARGE, monkeypatch, how)
    assert small["written"] == large["written"] == 0, "reading a built run wrote the catalog"
    assert large["read"] <= small["read"] * SLACK + FLOOR, (
        f"reading one run read {large['read']} catalog bytes in a campaign of {LARGE} runs "
        f"and {small['read']} in one of {SMALL}")
