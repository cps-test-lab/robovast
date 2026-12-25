# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The catalog in segments: written once, the newest entry wins, an earlier cache is rebuilt."""

import logging
import multiprocessing
import shutil
import os
from pathlib import Path

import pyarrow as pa

from robovast_decode.build import build, find_runs
from robovast_decode.compact import compact
from robovast_decode.live import Batch, PartWriter
from robovast_decode.tables import (LEGACY_MANIFEST, SEGMENTS_DIR, cache_root, commit_segment,
                                    read_manifest, record_campaign_table)

from .conftest import run_table_file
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
    # The campaign-wide entry, and one segment per run: the run segments it superseded are
    # dropped.
    assert len(_segments(campaign)) == 6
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
    assert run_table_file(campaign, "metrics", "cfg", 10).is_file()


def test_a_merge_into_an_earlier_cache_keeps_what_it_merged(tmp_path):
    """Retiring an earlier cache removes its tables: a merge does it before it moves the
    parts' files in, never after."""
    from robovast_decode.compact import merge

    part_runs = tmp_path / "part"
    make_runs(part_runs, [10, 11])
    build(str(part_runs), tables=["metrics"])          # run files, as a part not compacted
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    root = Path(cache_root(str(campaign)))
    root.mkdir()
    (root / LEGACY_MANIFEST).write_text('{"version": 1, "tables": {}}')
    shutil.copytree(Path(cache_root(str(part_runs))), root / "parts" / "0" / "p0")
    merge(str(campaign), ["parts/0/p0"])
    runs = read_manifest(str(campaign))["tables"]["metrics"]["runs"]
    assert sorted(runs) == ["cfg/10", "cfg/11"]
    for entry in runs.values():
        for rel in entry["files"]:
            assert (root / rel).is_file(), f"{rel} was removed after it was merged"


def test_a_reader_racing_compaction_lists_again_rather_than_lose_a_run(tmp_path, monkeypatch):
    """A run's marks can name a segment compaction drops a moment later. The reader lists
    again -- compaction committed what replaces it first -- and never answers without it."""
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    real = tables._segment
    raced = []

    def segment(root, seq):
        if not raced:
            raced.append(seq)
            compact(str(campaign))           # drops the segment about to be read
            tables._SEGMENTS.clear()
        return real(root, seq)

    tables._SEGMENTS.clear()
    monkeypatch.setattr(tables, "_segment", segment)
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]
    assert raced and entry["cfg/10"]["compacted"]


def test_a_rebuild_wins_over_what_it_replaced_with_the_clock_stepped_back(tmp_path,
                                                                          monkeypatch):
    """A segment is ordered above the run's segments, whatever the clock says."""
    import time as time_module

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    behind = time_module.time_ns() - 3600 * 10**9      # an hour behind the first build
    monkeypatch.setattr("robovast_decode.tables.time.time_ns", lambda: behind)
    (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,1.0\n10,2.0\n")
    build(str(campaign), tables=["metrics"])
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2


def test_a_build_that_commits_while_its_table_is_compacted_is_not_lost(tmp_path, monkeypatch):
    """A build takes no lock of the catalog's. One that commits while compaction writes its
    file is still read afterwards, and its file is kept."""
    from robovast_decode import compact as compact_module

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11, 12])
    build(str(campaign), tables=["metrics"])
    real = compact_module._compact_table

    def writing(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        (campaign / "cfg" / "11" / "metrics.csv").write_text("run,value\n11,7.0\n11,8.0\n")
        build(str(campaign), tables=["metrics"], runs=["cfg/11"])
        return out

    monkeypatch.setattr(compact_module, "_compact_table", writing)
    compact(str(campaign))
    rows = read_manifest(str(campaign), keys=["cfg/11"])["tables"]["metrics"]["runs"]["cfg/11"]
    assert rows["rows"] == 2 and rows["files"]
    assert (Path(cache_root(str(campaign))) / rows["files"][0]).is_file()


def test_a_build_that_commits_between_the_check_and_the_commit_is_committed_again(
        tmp_path, monkeypatch):
    from robovast_decode import compact as compact_module

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    real = compact_module._still_as_planned

    def then_a_build(manifest, origin, plan):
        ok = real(manifest, origin, plan)
        (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,5.0\n10,6.0\n")
        build(str(campaign), tables=["metrics"], runs=["cfg/10"])
        return ok

    monkeypatch.setattr(compact_module, "_still_as_planned", then_a_build)
    report = compact(str(campaign))
    assert report.compacted == {"metrics": 2}
    rows = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert rows["rows"] == 2 and not rows.get("compacted")
    assert (Path(cache_root(str(campaign))) / rows["files"][0]).is_file()


def test_a_part_adopted_into_an_earlier_cache_is_kept(tmp_path):
    from robovast_decode.compact import adopt

    part_runs = tmp_path / "part"
    make_runs(part_runs, [10])
    build(str(part_runs), tables=["metrics"])
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    root = Path(cache_root(str(campaign)))
    root.mkdir()
    (root / LEGACY_MANIFEST).write_text('{"version": 1, "tables": {}}')
    shutil.copytree(Path(cache_root(str(part_runs))), root / "parts" / "0" / "p0")
    assert adopt(str(campaign), ["parts/0/p0"]) == ["cfg/10"]
    entry = read_manifest(str(campaign))["tables"]["metrics"]["runs"]["cfg/10"]
    assert all((root / rel).is_file() for rel in entry["files"])


def test_a_carried_run_built_again_while_its_table_is_compacted_is_not_lost(tmp_path,
                                                                            monkeypatch):
    """A run an earlier compaction holds is folded into the next one's file as it is; built
    again meanwhile, it is read from its own file, not from the file it was carried into."""
    from robovast_decode import compact as compact_module

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    make_runs(campaign, [12])
    build(str(campaign), tables=["metrics"], runs=["cfg/12"])
    real = compact_module._still_as_planned

    def then_a_build(manifest, origin, plan):
        ok = real(manifest, origin, plan)
        (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
        build(str(campaign), tables=["metrics"], runs=["cfg/10"])
        return ok

    monkeypatch.setattr(compact_module, "_still_as_planned", then_a_build)
    report = compact(str(campaign))
    assert report.compacted == {"metrics": 3}
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2 and not entry.get("compacted")
    assert (Path(cache_root(str(campaign))) / entry["files"][0]).is_file()


def test_a_build_named_before_a_compaction_and_marked_after_it_is_not_lost(tmp_path,
                                                                           monkeypatch):
    """A build names its segment before it marks its run; a compaction that checked before
    the segment existed and commits before the mark holds the run as it was. Once marked,
    the build commits again, above it, and its file stays."""
    import threading

    from robovast_decode import compact as compact_module
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    named, marked = threading.Event(), threading.Event()
    real_touch, real_check = tables._touch, compact_module._still_as_planned
    builder = []

    def touch(path):
        if threading.current_thread() in builder and not marked.is_set():
            named.set()
            marked.wait(30)
        real_touch(path)

    def checked(manifest, origin, plan):
        ok = real_check(manifest, origin, plan)
        (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
        thread = threading.Thread(target=build, args=(str(campaign),),
                                  kwargs={"tables": ["metrics"], "runs": ["cfg/10"]})
        builder.append(thread)
        thread.start()
        named.wait(30)                          # the build's segment is in place, unmarked
        return ok

    monkeypatch.setattr(tables, "_touch", touch)
    monkeypatch.setattr(compact_module, "_still_as_planned", checked)
    compact(str(campaign))
    marked.set()
    builder[0].join(30)
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2 and not entry.get("compacted")
    assert (Path(cache_root(str(campaign))) / entry["files"][0]).is_file()


def test_a_segment_held_in_memory_is_not_read_once_compaction_dropped_it(tmp_path):
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    root = cache_root(str(campaign))
    (seq,) = tables._listing(os.path.join(root, SEGMENTS_DIR))
    assert tables._segment(root, seq) is not None              # held now
    compact(str(campaign))
    assert tables._segment(root, seq) is None


def test_compaction_keeps_a_segment_whose_replacement_is_not_marked_yet(tmp_path):
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    root = cache_root(str(campaign))
    (old,) = tables._listing(os.path.join(root, SEGMENTS_DIR))
    fragment = {"schemas": {}, "tables": {"metrics": {"runs": {"cfg/10": dict(
        read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"],
        rows=1)}}}}
    newer = tables._new_seq([old])
    tables._write_json(os.path.join(root, SEGMENTS_DIR, newer + ".json"),
                       {"version": tables.CATALOG_VERSION, **fragment})   # renamed, not marked
    tables.drop_superseded(str(campaign))
    assert tables._listing(tables._run_marks(root, "cfg/10")) == [old]
    assert read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]


def test_a_run_built_again_while_parts_are_being_merged_is_not_lost(tmp_path, monkeypatch):
    from robovast_decode import compact as compact_module
    from robovast_decode.compact import merge

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    part_runs = tmp_path / "part"
    make_runs(part_runs, [12])
    build(str(part_runs), tables=["metrics"])
    compact(str(part_runs))
    make_runs(campaign, [12])
    root = Path(cache_root(str(campaign)))
    shutil.copytree(Path(cache_root(str(part_runs))), root / "parts" / "0" / "p0")
    real_read, real_write = compact_module.read_manifest, compact_module._compact_table
    written = []

    def writing(campaign_dir, plan, level):
        written.append(plan.table)
        return real_write(campaign_dir, plan, level)

    def then_a_build(campaign_dir, *args, **kwargs):
        # The read under the catalog's lock, after the file is written and before the commit.
        held = real_read(campaign_dir, *args, **kwargs)
        if written:
            (campaign / "cfg" / "10" / "metrics.csv").write_text(
                "run,value\n10,7.0\n10,8.0\n")
            build(str(campaign), tables=["metrics"], runs=["cfg/10"])
        return held

    monkeypatch.setattr(compact_module, "_compact_table", writing)
    monkeypatch.setattr(compact_module, "read_manifest", then_a_build)
    report = merge(str(campaign), ["parts/0/p0"])
    assert report.compacted == {"metrics": 3}
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2 and not entry.get("compacted")
    assert (root / entry["files"][0]).is_file()


def test_a_part_adopts_only_the_runs_asked_for_not_their_job_mates(tmp_path):
    """A part built beside the asked-for runs the runs that share their job; the campaign
    holds those already, and adopting them again would write over the files it names."""
    from robovast_decode.compact import adopt

    part_runs = tmp_path / "part"
    make_runs(part_runs, [10, 11])
    build(str(part_runs), tables=["metrics"])
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"], runs=["cfg/11"])
    root = Path(cache_root(str(campaign)))
    before = run_table_file(campaign, "metrics", "cfg", 11).stat().st_ino
    shutil.copytree(Path(cache_root(str(part_runs))), root / "parts" / "0" / "p0")
    assert adopt(str(campaign), ["parts/0/p0"], only=["cfg/10"]) == ["cfg/10"]
    assert run_table_file(campaign, "metrics", "cfg", 11).stat().st_ino == before


def test_a_compaction_between_a_builds_write_and_its_commit_leaves_its_file(tmp_path,
                                                                            monkeypatch):
    """A build writes its run's file, then commits at the run's end; a compaction in between
    removes the files it folded, and never the one the build is about to name."""
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    real = tables.FileCatalog.commit
    raced = []

    def commit(self):
        if self._work is not None and not raced:
            raced.append(self._key)
            compact(str(campaign))              # the build's file is written, not committed
        real(self)

    (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
    monkeypatch.setattr(tables.FileCatalog, "commit", commit)
    build(str(campaign), tables=["metrics"], runs=["cfg/10"])
    assert raced == ["cfg/10"]
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2
    assert (Path(cache_root(str(campaign))) / entry["files"][0]).is_file()


def test_a_clear_while_a_build_writes_leaves_no_mark_of_nothing(tmp_path, monkeypatch):
    """A build writes its files, the tables are cleared, the build commits: what it wrote
    belongs to the catalog the clear removed, so it commits nothing, and reading the run
    then answers that it has nothing rather than fail."""
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    real = tables.FileCatalog.commit
    cleared = []

    def commit(self):
        if self._work is not None and not cleared:
            cleared.append(self._key)
            with tables.manifest_lock(str(campaign)):
                tables.clear_catalog(str(campaign))
        real(self)

    monkeypatch.setattr(tables.FileCatalog, "commit", commit)
    report = build(str(campaign), tables=["metrics"])
    assert cleared == ["cfg/10"]
    assert "metrics" not in report.built, "a refused commit is not reported built"
    assert report.failed["metrics"]["cfg/10"] == tables.CLEARED
    root = Path(cache_root(str(campaign)))
    assert not [p for p in root.rglob("*") if p.is_file() and "runs" in p.parts]
    assert not list(root.rglob("*.parquet"))
    assert read_manifest(str(campaign), keys=["cfg/10"])["tables"] == {}
    monkeypatch.undo()
    assert build(str(campaign), tables=["metrics"]).built["metrics"] == ["cfg/10"]


def test_a_clear_waits_for_a_commit_under_way(tmp_path, monkeypatch):
    """A clear never removes a segment between its rename and its marks."""
    import threading

    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    renamed, go = threading.Event(), threading.Event()
    real_touch = tables._touch

    def touch(path):
        if not go.is_set():
            renamed.set()
            go.wait(30)
        real_touch(path)

    monkeypatch.setattr(tables, "_touch", touch)
    builder = threading.Thread(target=build, args=(str(campaign),),
                               kwargs={"tables": ["metrics"]})
    builder.start()
    renamed.wait(30)
    clearer = threading.Thread(target=lambda: tables.clear_catalog(str(campaign)))
    clearer.start()
    clearer.join(0.5)
    assert clearer.is_alive(), "the clear went ahead while a commit was half done"
    go.set()
    builder.join(30)
    clearer.join(30)
    assert read_manifest(str(campaign), keys=["cfg/10"])["tables"] == {}


def test_a_build_that_replaces_a_planned_file_while_it_is_read_leaves_the_table(tmp_path,
                                                                                 monkeypatch):
    """A build commits and removes the run file a compaction planned to read: the compaction
    leaves that table as it is, compacts the others and does not fail."""
    from robovast_decode import compact as compact_module

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    (campaign / "cfg" / "10" / "other.csv").write_text("x\n1\n")
    (campaign / "cfg" / "11" / "other.csv").write_text("x\n2\n")
    build(str(campaign), tables=["metrics", "other"])
    real = compact_module._schema
    raced = []

    def reading(root, plan):
        if plan.table == "metrics" and not raced:
            raced.append(plan.table)
            (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
            build(str(campaign), tables=["metrics"], runs=["cfg/10"])  # replaces, removes
        return real(root, plan)

    monkeypatch.setattr(compact_module, "_schema", reading)
    report = compact(str(campaign))
    assert raced and "metrics" in report.skipped and report.compacted == {"other": 2}
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2 and (Path(cache_root(str(campaign))) / entry["files"][0]).is_file()


def test_a_bulk_build_whose_commit_a_clear_refused_says_so(tmp_path, monkeypatch):
    from robovast_data import Engine, Scope
    from robovast_data import engine as engine_module
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, range(10, 14))
    real = engine_module._Merger.flush

    def flush(self):
        if self.pending:
            with tables.manifest_lock(str(campaign)):
                tables.clear_catalog(str(campaign))
        real(self)

    monkeypatch.setattr(engine_module._Merger, "flush", flush)
    problems = Engine([Scope(str(campaign))], workers=2).ensure(["metrics"])
    assert problems and all(p.reason == tables.CLEARED for p in problems)
    assert read_manifest(str(campaign))["tables"] == {}


def test_a_segment_left_unmarked_by_a_crash_is_dropped_once_stale_with_its_file(tmp_path):
    """A committer that died between the rename and the marks leaves a segment no reader of
    its runs finds; once older than the live stamp's staleness it goes, with its file."""
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    root = Path(cache_root(str(campaign)))
    entry = dict(read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]
                 ["cfg/10"])
    orphan = root / "tables" / "metrics" / "cfg" / "10-deadbeef0000.parquet"
    orphan.write_bytes((root / entry["files"][0]).read_bytes())
    stale = f"{tables.time.time_ns() - 3600 * 10**9:020d}-deadbeef"
    tables._write_json(str(root / SEGMENTS_DIR / f"{stale}.json"), {
        "version": tables.CATALOG_VERSION,
        "tables": {"metrics": {"runs": {"cfg/10": {**entry, "files": [
            str(orphan.relative_to(root))]}}}}})
    fresh = tables._new_seq()
    tables._write_json(str(root / SEGMENTS_DIR / f"{fresh}.json"), {
        "version": tables.CATALOG_VERSION, "tables": {"other": {"runs": {"cfg/10": entry}}}})
    tables.drop_superseded(str(campaign))
    names = {p.stem for p in (root / SEGMENTS_DIR).iterdir()}
    assert stale not in names and not orphan.exists(), "the abandoned one went, with its file"
    assert fresh in names, "one being committed now stays"


def test_a_campaign_wide_segment_being_committed_keeps_the_one_it_replaces(tmp_path):
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    root = Path(cache_root(str(campaign)))
    first = {"schemas": {}, "tables": {}}
    tables.record_campaign_table(first, "run_health", files=[], rows=0,
                                 schema=pa.schema([("x", pa.int64())]), sources={})
    old = tables.commit_segment(str(campaign), first)
    newer = tables._new_seq([old])
    tables._write_json(str(root / SEGMENTS_DIR / f"{newer}.json"),
                       {"version": tables.CATALOG_VERSION, "tables": first["tables"]})
    tables.drop_superseded(str(campaign))
    assert {p.stem for p in (root / SEGMENTS_DIR).iterdir()} == {old, newer}


def test_a_sweep_between_a_builds_marks_and_its_commit_over_a_compaction_keeps_its_file(
        tmp_path, monkeypatch):
    """A compaction commits above a build's named, unmarked segment; the build marks it, and
    a sweep runs before the build has committed it again above the compaction. The sweep keeps
    the build's segment and file, the build commits again and reports the run built, and the
    catalog names a file that is there."""
    import threading

    from robovast_decode import compact as compact_module
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    named, marked = threading.Event(), threading.Event()
    real_touch, real_check = tables._touch, compact_module._still_as_planned
    real_over = tables._commit_over_compaction
    builder, reports = [], []

    def touch(path):
        if threading.current_thread() in builder and not marked.is_set():
            named.set()
            marked.wait(30)
        real_touch(path)

    def over(campaign_dir, tables_, seq):
        if threading.current_thread() in builder:
            tables.drop_superseded(campaign_dir)
        real_over(campaign_dir, tables_, seq)

    def checked(manifest, origin, plan):
        ok = real_check(manifest, origin, plan)
        (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
        thread = threading.Thread(target=lambda: reports.append(build(
            str(campaign), tables=["metrics"], runs=["cfg/10"])))
        builder.append(thread)
        thread.start()
        named.wait(30)
        return ok

    monkeypatch.setattr(tables, "_touch", touch)
    monkeypatch.setattr(tables, "_commit_over_compaction", over)
    monkeypatch.setattr(compact_module, "_still_as_planned", checked)
    compact(str(campaign))
    marked.set()
    builder[0].join(30)
    assert reports[0].built["metrics"] == ["cfg/10"]
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 2 and not entry.get("compacted")
    assert (Path(cache_root(str(campaign))) / entry["files"][0]).is_file()


def test_a_build_that_stalls_past_the_sweep_before_its_commit_over_a_compaction_says_so(
        tmp_path, monkeypatch):
    """As above, with the build stalled past what the sweep takes for abandoned: its segment
    and file go, and its commit over the compaction finds the file gone, withdraws itself and
    reports the run not built; the run reads as compacted, from a file that is there."""
    import threading

    from robovast_decode import compact as compact_module
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    named, marked = threading.Event(), threading.Event()
    real_touch, real_check = tables._touch, compact_module._still_as_planned
    real_over, real_time = tables._commit_over_compaction, tables.time.time
    builder, reports, swept = [], [], []

    def touch(path):
        if threading.current_thread() in builder and not marked.is_set():
            named.set()
            marked.wait(30)
        real_touch(path)

    def over(campaign_dir, tables_, seq):
        if threading.current_thread() in builder and not swept:
            swept.append(seq)
            tables.time.time = lambda: real_time() + 3600
            try:
                tables.drop_superseded(campaign_dir)
            finally:
                tables.time.time = real_time
        real_over(campaign_dir, tables_, seq)

    def checked(manifest, origin, plan):
        ok = real_check(manifest, origin, plan)
        (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
        thread = threading.Thread(target=lambda: reports.append(build(
            str(campaign), tables=["metrics"], runs=["cfg/10"])))
        builder.append(thread)
        thread.start()
        named.wait(30)
        return ok

    monkeypatch.setattr(tables, "_touch", touch)
    monkeypatch.setattr(tables, "_commit_over_compaction", over)
    monkeypatch.setattr(compact_module, "_still_as_planned", checked)
    compact(str(campaign))
    marked.set()
    builder[0].join(30)
    monkeypatch.setattr(tables.time, "time", real_time)
    assert reports[0].failed["metrics"]["cfg/10"] == tables.CLEARED
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry.get("compacted") and entry["rows"] == 1
    whole = read_manifest(str(campaign))["tables"]["metrics"]["campaign"]
    assert all((Path(cache_root(str(campaign))) / f).is_file() for f in whole["files"])


def test_a_committer_that_stalls_past_the_sweep_leaves_no_mark_of_nothing(tmp_path,
                                                                          monkeypatch):
    """A committer stalls between its segment's rename and its marks, long enough for a sweep
    to take the segment for abandoned and drop it with its file. Once it has marked, it finds
    the segment gone: it removes the marks and reports the run not built, and the run reads as
    unbuilt and builds again -- it never reads as 'kept changing'."""
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"], runs=["cfg/11"])
    real_touch, real_time = tables._touch, tables.time.time
    swept = []

    def touch(path):
        if not swept and "cfg/10" in path.replace(os.sep, "/"):
            swept.append(path)
            monkeypatch.setattr(tables.time, "time", lambda: real_time() + 3600)
            tables.drop_superseded(str(campaign))     # the writer's stamp looks stale now
            monkeypatch.setattr(tables.time, "time", real_time)
        real_touch(path)

    monkeypatch.setattr(tables, "_touch", touch)
    report = build(str(campaign), tables=["metrics"], runs=["cfg/10"])
    monkeypatch.setattr(tables, "_touch", real_touch)
    assert swept and report.failed["metrics"]["cfg/10"] == tables.CLEARED
    assert read_manifest(str(campaign), keys=["cfg/10"])["tables"].get("metrics", {}).get(
        "runs", {}).get("cfg/10") is None
    assert build(str(campaign), tables=["metrics"], runs=["cfg/10"]).built["metrics"] == [
        "cfg/10"]


def test_a_mark_whose_segment_stays_gone_is_removed_by_the_next_reader(tmp_path):
    """What a committer that died after its segment was dropped leaves: a mark of nothing."""
    from robovast_decode import tables

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    root = Path(cache_root(str(campaign)))
    dangling = tables._new_seq()
    tables._touch(str(root / "runs" / "cfg" / "10" / dangling))
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["metrics"]["runs"]["cfg/10"]
    assert entry["rows"] == 1
    assert not (root / "runs" / "cfg" / "10" / dangling).exists()


def test_a_compacted_run_built_again_with_no_rows_reads_none_of_its_old_ones(tmp_path):
    """Built again after compaction and found empty, a run has no file of its own; its rows in
    the compacted file are no longer its rows, and a query returns none of them."""
    from robovast_data import Engine, Scope
    from tests.robovast_data.conftest import write_store

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11, 12])
    write_store(campaign, {"cfg": {"runs": {10: "passed", 11: "passed", 12: "passed"}}})
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    (campaign / "cfg" / "12" / "metrics.csv").write_text("run,value\n")
    build(str(campaign), tables=["metrics"], runs=["cfg/12"])
    entry = read_manifest(str(campaign), keys=["cfg/12"])["tables"]["metrics"]["runs"]["cfg/12"]
    assert not entry.get("files") and not entry.get("compacted")
    rows = Engine([Scope(str(campaign))], workers=1).arrow(
        "SELECT run_id FROM metrics ORDER BY run_id").column("run_id").to_pylist()
    assert rows == [10, 11]
