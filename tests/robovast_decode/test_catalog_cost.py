# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""What one run's build costs in catalog does not depend on how many runs the campaign holds.

The catalog is everything under ``.cache/`` other than the table files themselves: what a
build reads to learn what exists, and writes to say what it added. A run's build reads and
writes its own entries; a catalog whose every update rewrites the whole campaign's entries
makes the run's build cost grow with the campaign, and this is what keeps it from coming
back.
"""

import builtins
import os
from pathlib import Path

import pytest

from robovast_decode import tables as tables_module
from robovast_decode.build import build
from robovast_decode.compact import compact

#: Runs already built in the smaller and the larger campaign. Ids are of one length in both,
#: so an entry's bytes are the same wherever it is.
SMALL, LARGE = 4, 40
#: How much more the larger campaign's run may cost: room for a directory listing's name
#: or two, not for a catalog that grows with the runs.
SLACK = 1.10
FLOOR = 64


class _Counting:
    """A file object that counts the bytes read from it and written to it."""

    def __init__(self, fh, tally):
        self._fh = fh
        self._tally = tally

    def read(self, *args):
        data = self._fh.read(*args)
        self._tally["read"] += len(data)
        return data

    def readline(self, *args):
        data = self._fh.readline(*args)
        self._tally["read"] += len(data)
        return data

    def write(self, data):
        self._tally["written"] += len(data)
        return self._fh.write(data)

    def __iter__(self):
        for line in self._fh:
            self._tally["read"] += len(line)
            yield line

    def __enter__(self):
        self._fh.__enter__()
        return self

    def __exit__(self, *exc):
        return self._fh.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._fh, name)


def is_catalog(path, cache: str) -> bool:
    """A file of the catalog: under the cache, not a table file, not a lock."""
    path = os.path.abspath(os.fspath(path))
    if not path.startswith(cache + os.sep):
        return False
    rel = os.path.relpath(path, cache)
    if rel.split(os.sep)[0] in (".locks",) or os.path.basename(rel) == ".lock":
        return False
    return ".parquet" not in os.path.basename(rel)


def catalog_bytes(monkeypatch, cache: str):
    """Count every byte read from or written to the catalog under *cache* from now on."""
    tally = {"read": 0, "written": 0}
    real_open = builtins.open

    def counting_open(file, mode="r", *args, **kwargs):
        fh = real_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, bytes, os.PathLike)) and is_catalog(file, cache):
            return _Counting(fh, tally)
        return fh

    monkeypatch.setattr(builtins, "open", counting_open)
    return tally


def make_runs(campaign: Path, ids) -> None:
    """Runs that carry one authored table each: enough to build, nothing to decode."""
    for run_id in ids:
        run = campaign / "cfg" / str(run_id)
        run.mkdir(parents=True)
        (run / "metrics.csv").write_text(f"run,value\n{run_id},{run_id * 0.5}\n")
        (run / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir(exist_ok=True)
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")


def forget_what_was_read() -> None:
    """Be a process that has not read the campaign's catalog yet: what a process keeps of a
    catalog it read is not what a fresh build or a fresh reader pays."""
    for name in ("_SEGMENTS", "_SCHEMAS", "_VIEWS"):
        getattr(tables_module, name).clear()


def cost_of_one_new_run(tmp_path: Path, built: int, monkeypatch, compacted: bool) -> dict:
    campaign = tmp_path / f"camp-{built}"
    make_runs(campaign, range(100, 100 + built))
    build(str(campaign), tables=["metrics"])
    if compacted:
        compact(str(campaign))
    make_runs(campaign, [999])
    forget_what_was_read()
    with monkeypatch.context() as patch:
        tally = catalog_bytes(patch, str(campaign / ".cache"))
        build(str(campaign), tables=["metrics"], runs=["cfg/999"])
    return tally


@pytest.mark.parametrize("compacted", [False, True], ids=["built", "compacted"])
@pytest.mark.parametrize("direction", ["read", "written"])
def test_a_runs_build_costs_the_same_catalog_bytes_in_a_larger_campaign(tmp_path, monkeypatch,
                                                                         direction, compacted):
    small = cost_of_one_new_run(tmp_path, SMALL, monkeypatch, compacted)
    large = cost_of_one_new_run(tmp_path, LARGE, monkeypatch, compacted)
    if direction == "written":
        assert small[direction] > 0, "the build entered nothing in the catalog"
    assert large[direction] <= small[direction] * SLACK + FLOOR, (
        f"one run's build {direction} {large[direction]} catalog bytes in a campaign of "
        f"{LARGE} runs and {small[direction]} in one of {SMALL}")
