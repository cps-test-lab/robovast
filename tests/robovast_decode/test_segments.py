# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The catalog in segments: written once, the newest entry wins, an earlier cache is rebuilt."""

import logging
import multiprocessing
import os
from pathlib import Path

import pyarrow as pa

from robovast_decode.build import build, find_runs
from robovast_decode.compact import compact
from robovast_decode.live import Batch, PartWriter
from robovast_decode.tables import (LEGACY_MANIFEST, SEGMENTS_DIR, cache_root, commit_segment,
                                    read_manifest, record_campaign_table)

from .test_catalog_cost import make_runs


def _segments(campaign: Path) -> dict:
    """``{segment file: (inode, size, mtime)}`` of every segment committed so far."""
    root = Path(cache_root(str(campaign))) / SEGMENTS_DIR
    return {p.name: (p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.iterdir()}


def test_no_segment_is_written_again_by_builds_live_parts_or_campaign_tables(tmp_path):
    campaign = tmp_path / "camp"
    make_runs(campaign, range(10, 14))
    build(str(campaign), tables=["metrics"])
    before = _segments(campaign)
    assert len(before) == 4, "one segment per run built"

    make_runs(campaign, [20])
    build(str(campaign), tables=["metrics"], runs=["cfg/20"])
    build(str(campaign), tables=["metrics"], runs=["cfg/11"], force=True)
    (run,) = [r for r in find_runs(str(campaign)) if r.key == "cfg/12"]
    writer = PartWriter(str(campaign), run)
    writer.append(Batch("streamed", pa.table({"x": [1, 2]})))
    writer.write({})
    writer.finalise({})
    segment = {"schemas": {}, "tables": {}}
    record_campaign_table(segment, "run_health", files=[], rows=0,
                          schema=pa.schema([("x", pa.int64())]), sources={})
    commit_segment(str(campaign), segment)

    after = _segments(campaign)
    assert {name: after[name] for name in before} == before, "an earlier segment changed"
    assert len(after) == len(before) + 4


def test_a_run_built_again_is_read_from_its_newest_segment(tmp_path):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,1.0\n10,2.0\n")
    build(str(campaign), tables=["metrics"])
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2
    assert read_manifest(str(campaign))["tables"]["metrics"]["runs"]["cfg/10"]["rows"] == 2


def test_compaction_folds_the_segments_and_drops_those_nothing_is_read_from(tmp_path):
    campaign = tmp_path / "camp"
    make_runs(campaign, range(10, 15))
    build(str(campaign), tables=["metrics"])
    assert len(_segments(campaign)) == 5
    report = compact(str(campaign))
    assert report.compacted == {"metrics": 5}
    assert len(_segments(campaign)) == 1, "the run segments it superseded are dropped"
    entry = read_manifest(str(campaign), keys=["cfg/12"])["tables"]["metrics"]
    assert entry["runs"]["cfg/12"]["compacted"] and entry["campaign"]["rows"] == 5

    # Built again after compaction: read from its own file, the others from the compacted one.
    (campaign / "cfg" / "12" / "metrics.csv").write_text("run,value\n12,9.0\n12,9.5\n")
    build(str(campaign), tables=["metrics"], runs=["cfg/12"])
    manifest = read_manifest(str(campaign))
    assert manifest["tables"]["metrics"]["runs"]["cfg/12"]["files"]
    assert "cfg/12" not in {k for k, e in manifest["tables"]["metrics"]["runs"].items()
                            if e.get("compacted")}


def _build_some(campaign: str, keys) -> None:
    build(campaign, tables=["metrics"], runs=list(keys))


def test_two_processes_building_disjoint_and_shared_runs_lose_no_entry(tmp_path):
    campaign = tmp_path / "camp"
    make_runs(campaign, range(10, 30))
    halves = ([f"cfg/{i}" for i in range(10, 21)], [f"cfg/{i}" for i in range(20, 30)])
    ctx = multiprocessing.get_context("spawn")
    workers = [ctx.Process(target=_build_some, args=(str(campaign), keys)) for keys in halves]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    runs = read_manifest(str(campaign))["tables"]["metrics"]["runs"]
    assert sorted(runs) == sorted(f"cfg/{i}" for i in range(10, 30))
    assert all(e["rows"] == 1 for e in runs.values())


def test_a_cache_an_earlier_decoder_wrote_is_removed_by_name_and_rebuilt(tmp_path, caplog):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    root = Path(cache_root(str(campaign)))
    (root / "tables" / "metrics" / "cfg").mkdir(parents=True)
    (root / "tables" / "metrics" / "cfg" / "10.parquet").write_bytes(b"of another layout")
    (root / LEGACY_MANIFEST).write_text('{"version": 1, "tables": {"metrics": {"runs": {}}}}')
    with caplog.at_level(logging.WARNING, logger="robovast_decode.tables"):
        assert read_manifest(str(campaign))["tables"] == {}
    assert "an earlier decoder wrote was removed" in caplog.text
    assert not (root / LEGACY_MANIFEST).exists()
    assert not (root / "tables" / "metrics" / "cfg" / "10.parquet").exists()
    report = build(str(campaign), tables=["metrics"])
    assert report.built["metrics"] == ["cfg/10"]
    assert os.path.isfile(root / "tables" / "metrics" / "cfg" / "10.parquet")
