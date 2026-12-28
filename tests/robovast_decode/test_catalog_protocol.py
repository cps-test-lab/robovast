# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The catalog's actors against each other, one race each, driven at the point it names.

Each actor is held where its race is -- by a hook on the call it makes there -- and the other
is run against it; what is asserted is the catalog afterwards: no entry names a file that is
gone, and nothing a build committed is lost. The protocol they hold is the architecture docs'
table of the catalog's actors.
"""

import os
import threading
from contextlib import contextmanager
from pathlib import Path

import pyarrow as pa
import pytest

from robovast_decode import build as build_module
from robovast_decode import compact as compact_module
from robovast_decode import live as live_module
from robovast_decode import tables
from robovast_decode.build import build, find_runs
from robovast_decode.compact import compact, merge
from robovast_decode.derived import INPUTS
from robovast_decode.live import Batch, LostOwnership, PartWriter
from robovast_decode.tables import (SEGMENTS_DIR, CatalogCleared, cache_root, clear_catalog,
                                    drop_superseded, read_live, read_manifest,
                                    read_run_table)

from .conftest import NAV_CONFIG, make_campaign
from .test_catalog_cost import make_runs


def named_files_exist(campaign) -> None:
    """Every file an entry of the catalog, or of a live run, names is there."""
    root = Path(cache_root(str(campaign)))
    manifest = read_manifest(str(campaign))
    named = [f for entry in manifest["tables"].values()
             for run in list(entry["runs"].values()) + [entry.get("campaign") or {}]
             for f in run.get("files") or []]
    for run in find_runs(str(campaign)):
        live = read_live(str(campaign), run.key)
        named += [f for entry in live["tables"].values() for e in entry["runs"].values()
                  for f in e.get("files") or []]
    missing = [f for f in named if not (root / f).is_file()]
    assert not missing, f"the catalog names files that are gone: {missing}"


def _run(campaign, key="cfg/10") -> dict:
    return read_manifest(str(campaign), keys=[key])["tables"]["metrics"]["runs"][key]


def _rows(campaign, key: str) -> list:
    """The values a reader of *key*'s metrics gets."""
    rows = read_run_table(str(campaign), read_manifest(str(campaign), keys=[key]), "metrics", key)
    return sorted(rows.column("value").to_pylist())


class Asking:
    """Which threads have asked for the lock file of a run (or the catalog's), by a hook on
    the one place every lock is taken: an event per thread, set as it asks, before it waits."""

    def __init__(self, monkeypatch, name: str):
        self.name = name
        self.asked = {}
        real = tables._flocked

        @contextmanager
        def flocked(path, *args, **kwargs):
            if os.path.basename(path) == self.name:
                event = self.asked.get(threading.current_thread())
                if event is not None:
                    event.set()
            with real(path, *args, **kwargs) as got:
                yield got

        monkeypatch.setattr(tables, "_flocked", flocked)

    def start(self, target, *args, **kwargs) -> threading.Thread:
        out = {}

        def run():
            try:
                out["result"] = target(*args, **kwargs)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                out["error"] = exc

        thread = threading.Thread(target=run)
        thread.out = out
        self.asked[thread] = threading.Event()
        thread.start()
        return thread

    def reached(self, thread) -> bool:
        """Wait until *thread* asks for the lock, or ends without asking; whether it asked."""
        while not self.asked[thread].wait(0.05):
            if not thread.is_alive():
                return self.asked[thread].is_set()
        return True


def _off_the_main_thread(*_args, **_kwargs) -> bool:
    return threading.current_thread() is not threading.main_thread()


def _held(monkeypatch, module, name, when=lambda *a, **k: True):
    """Hold the first call of ``module.name`` that *when* admits, in whichever thread makes
    it: ``(entered, go)`` -- set as it enters, and what lets it go on."""
    entered, go = threading.Event(), threading.Event()
    real = getattr(module, name)

    def held(*args, **kwargs):
        if not entered.is_set() and when(*args, **kwargs):
            entered.set()
            assert go.wait(30), "never let go"
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, held)
    return entered, go


# -- a build's commit, against a compaction -------------------------------------------------

def test_a_compaction_waits_for_a_build_whose_derived_stage_reads_its_inputs(tmp_path,
                                                                             monkeypatch):
    """A build reads its run's catalog once, under the run's lock, and its derived stage reads
    the input tables that read names; a compaction of those inputs waits for it."""
    campaign = make_campaign(tmp_path / "c", runs=(("cfg", 10), ("cfg", 11)))
    build(str(campaign), tables=list(INPUTS), config=NAV_CONFIG)
    entered, go = _held(monkeypatch, build_module, "_derive_run")
    asking = Asking(monkeypatch, "cfg__10.lock")
    builder = asking.start(build, str(campaign), tables=["run_log"], runs=["cfg/10"],
                           config=NAV_CONFIG)
    assert entered.wait(30)                     # its catalog read, its derived stage next
    compactor = asking.start(compact, str(campaign))
    asking.reached(compactor)                   # waiting for the run, or done without it
    go.set()
    builder.join(30)
    compactor.join(30)
    assert "error" not in builder.out, builder.out.get("error")
    report = builder.out["result"]
    assert report.built.get("run_log") == ["cfg/10"] and not report.failed
    assert set(compactor.out["result"].compacted) >= set(INPUTS)
    named_files_exist(campaign)


def test_a_compaction_never_commits_between_a_builds_segment_and_its_marks(tmp_path,
                                                                            monkeypatch):
    """A compaction commits a run's entries only under the run's lock, which the build holds
    through its marks, so it never lands between the two."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
    asking = Asking(monkeypatch, "cfg__10.lock")
    entered, go = _held(monkeypatch, tables, "_touch", when=_off_the_main_thread)
    builder = asking.start(build, str(campaign), tables=["metrics"], runs=["cfg/10"])
    assert entered.wait(30)                     # its segment renamed, its run not marked
    compactor = asking.start(compact, str(campaign))
    asking.reached(compactor)
    go.set()
    builder.join(30)
    compactor.join(30)
    assert compactor.out["result"].compacted == {"metrics": 2}
    assert _rows(campaign, "cfg/10") == [7.0, 8.0], "the build's rows, wherever they are read"
    assert _run(campaign, "cfg/11")["compacted"]
    named_files_exist(campaign)


# -- a compaction ---------------------------------------------------------------------------

def _build_when_asked(monkeypatch, campaign, key: str, rows: str) -> list:
    """Build *key* again with *rows* the moment a compaction or a merge asks for its lock:
    after it planned and wrote, before it holds the run."""
    real = tables._flocked
    done = []

    @contextmanager
    def flocked(path, *args, **kwargs):
        if (os.path.basename(path) == key.replace("/", "__") + ".lock" and not done
                and tables._holds(tables._manifest_lock_path(str(campaign)))):
            done.append(key)
            config, run_id = key.split("/")
            (campaign / config / run_id / "metrics.csv").write_text(rows)
            builder = threading.Thread(target=build, args=(str(campaign),),
                                       kwargs={"tables": ["metrics"], "runs": [key]})
            builder.start()
            builder.join(30)
        with real(path, *args, **kwargs) as got:
            yield got

    monkeypatch.setattr(tables, "_flocked", flocked)
    return done


def test_a_run_built_after_a_compaction_planned_it_is_left_with_its_entry(tmp_path,
                                                                           monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    done = _build_when_asked(monkeypatch, campaign, "cfg/10", "run,value\n10,5.0\n10,6.0\n")
    report = compact(str(campaign))
    assert done and report.compacted == {"metrics": 1}
    assert report.left == {"metrics": ["cfg/10"]}, "a run left is said so, not counted"
    entry = _run(campaign)
    assert entry["rows"] == 2 and not entry.get("compacted")
    assert _run(campaign, "cfg/11")["compacted"]
    named_files_exist(campaign)


def test_a_carried_run_built_after_a_compaction_planned_it_keeps_its_entry(tmp_path,
                                                                            monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    make_runs(campaign, [12])
    build(str(campaign), tables=["metrics"], runs=["cfg/12"])
    done = _build_when_asked(monkeypatch, campaign, "cfg/10", "run,value\n10,7.0\n10,8.0\n")
    report = compact(str(campaign))
    assert done and report.compacted == {"metrics": 2}
    assert report.left == {"metrics": ["cfg/10"]}
    entry = _run(campaign)
    assert entry["rows"] == 2 and not entry.get("compacted")
    named_files_exist(campaign)


def test_a_compaction_commits_one_segment_per_run_and_none_for_carried(tmp_path):
    """One segment per run it folds, across all its tables, and one campaign-wide."""
    campaign = tmp_path / "camp"
    make_runs(campaign, range(10, 15))
    for run_id in range(10, 15):
        (campaign / "cfg" / str(run_id) / "speeds.csv").write_text(f"v\n{run_id}\n")
    build(str(campaign), tables=["metrics", "speeds"])
    root = Path(cache_root(str(campaign))) / SEGMENTS_DIR
    report = compact(str(campaign))
    assert report.compacted == {"metrics": 5, "speeds": 5}
    assert len(list(root.iterdir())) == 5 + 1
    make_runs(campaign, [15])
    (campaign / "cfg" / "15" / "speeds.csv").write_text("v\n15\n")
    build(str(campaign), tables=["metrics", "speeds"], runs=["cfg/15"])
    assert compact(str(campaign)).compacted == {"metrics": 6, "speeds": 6}
    assert len(list(root.iterdir())) == 5 + 1 + 1, "the carried runs keep their segments"
    named_files_exist(campaign)


def test_a_clear_between_a_compactions_write_and_its_commit_commits_nothing(tmp_path,
                                                                             monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    real = compact_module._compact_table

    def then_cleared(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        clear_catalog(str(campaign))
        return out

    monkeypatch.setattr(compact_module, "_compact_table", then_cleared)
    report = compact(str(campaign))
    assert not report.compacted and "cleared" in report.skipped["metrics"]
    assert read_manifest(str(campaign))["tables"] == {}
    assert not list(Path(cache_root(str(campaign))).rglob("*.parquet"))


def _compacted_meanwhile(monkeypatch, campaign, new_run: int) -> list:
    """Once a compaction or a merge has written its file, build run *new_run* and compact the
    campaign in between, as another process would."""
    real = compact_module._compact_table
    done = []

    def writing(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        if not done:
            done.append(new_run)
            make_runs(campaign, [new_run])
            build(str(campaign), tables=["metrics"], runs=[f"cfg/{new_run}"])
            monkeypatch.setattr(compact_module, "_compact_table", real)
            compact(str(campaign))
        return out

    monkeypatch.setattr(compact_module, "_compact_table", writing)
    return done


def test_a_compaction_that_planned_before_another_committed_leaves_the_table(tmp_path,
                                                                             monkeypatch):
    """The table had no compacted file when both planned; the later commit would name a file
    without the rows of a run the other folded."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    done = _compacted_meanwhile(monkeypatch, campaign, 12)
    report = compact(str(campaign))
    assert done and "metrics" in report.skipped and not report.compacted
    assert _rows(campaign, "cfg/12") == [6.0]
    named_files_exist(campaign)


# -- a merge --------------------------------------------------------------------------------

def _part(tmp_path, campaign, run_id: int, compacted: bool = True, rows: str = "") -> str:
    """A part's cache, built elsewhere for run *run_id* -- with *rows*, compacted unless not --
    under the campaign's."""
    import shutil

    part_runs = tmp_path / f"part-{run_id}"
    make_runs(part_runs, [run_id])
    if rows:
        (part_runs / "cfg" / str(run_id) / "metrics.csv").write_text(rows)
    build(str(part_runs), tables=["metrics"])
    if compacted:
        compact(str(part_runs))
    if not (campaign / "cfg" / str(run_id)).exists():
        make_runs(campaign, [run_id])
    shutil.copytree(Path(cache_root(str(part_runs))),
                    Path(cache_root(str(campaign))) / "parts" / str(run_id))
    return f"parts/{run_id}"


def test_a_clear_while_parts_are_merged_commits_nothing_of_them(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    part = _part(tmp_path, campaign, 12)
    real = compact_module._compact_table

    def then_cleared(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        clear_catalog(str(campaign))
        return out

    monkeypatch.setattr(compact_module, "_compact_table", then_cleared)
    with pytest.raises(CatalogCleared):
        merge(str(campaign), [part])
    assert read_manifest(str(campaign))["tables"] == {}
    named_files_exist(campaign)


def test_a_run_built_while_parts_are_merged_keeps_its_entry(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    part = _part(tmp_path, campaign, 12)
    done = _build_when_asked(monkeypatch, campaign, "cfg/10", "run,value\n10,7.0\n10,8.0\n")
    report = merge(str(campaign), [part])
    assert done and report.compacted == {"metrics": 2}
    assert report.left == {"metrics": ["cfg/10"]}
    entry = _run(campaign)
    assert entry["rows"] == 2 and not entry.get("compacted")
    assert _run(campaign, "cfg/12")["compacted"]
    named_files_exist(campaign)


def test_a_merge_that_planned_before_a_compaction_committed_refuses(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    part = _part(tmp_path, campaign, 12)
    done = _compacted_meanwhile(monkeypatch, campaign, 13)
    with pytest.raises(RuntimeError, match="changed while its parts were merged"):
        merge(str(campaign), [part])
    assert done and _rows(campaign, "cfg/13") == [6.5]
    named_files_exist(campaign)


def test_a_run_a_part_built_uncompacted_and_a_build_changed_keeps_its_rows(tmp_path,
                                                                          monkeypatch):
    """Run 10 is compacted; a part builds it again without compacting it, and a build of
    another of its tables commits while the parts are merged, so the run is left: it keeps
    its compacted entry, and the merged file still holds its rows."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    compacted = _part(tmp_path, campaign, 12)
    uncompacted = _part(tmp_path, campaign, 10, compacted=False)
    real = compact_module._compact_table
    done = []

    def writing(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        if not done:
            done.append(10)
            (campaign / "cfg" / "10" / "other.csv").write_text("x\n1\n")
            build(str(campaign), tables=["other"], runs=["cfg/10"])
        return out

    monkeypatch.setattr(compact_module, "_compact_table", writing)
    report = merge(str(campaign), [compacted, uncompacted])
    assert done and report.left == {"metrics": ["cfg/10"]}
    assert _rows(campaign, "cfg/10") == [5.0]
    named_files_exist(campaign)


def test_a_run_a_part_compacted_again_is_read_once_from_the_merged_file(tmp_path):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    part = _part(tmp_path, campaign, 10, rows="run,value\n10,99.0\n")
    merge(str(campaign), [part])
    assert _rows(campaign, "cfg/10") == [99.0]
    assert _rows(campaign, "cfg/11") == [5.5]
    named_files_exist(campaign)


# -- the live part writer -------------------------------------------------------------------

def _writer(campaign) -> PartWriter:
    (run,) = [r for r in find_runs(str(campaign)) if r.key == "cfg/10"]
    writer = PartWriter(str(campaign), run)
    writer.append(Batch("streamed", pa.table({"x": [1, 2]})))
    return writer


def _clear_after_writing(monkeypatch, campaign) -> list:
    real = live_module.write_table
    cleared = []

    def write_table(campaign_dir, rel, rows):
        size = real(campaign_dir, rel, rows)
        if not cleared:
            cleared.append(rel)
            clear_catalog(str(campaign))
        return size

    monkeypatch.setattr(live_module, "write_table", write_table)
    return cleared


def test_a_clear_between_a_part_and_its_entry_names_no_part(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    writer = _writer(campaign)
    cleared = _clear_after_writing(monkeypatch, campaign)
    with pytest.raises(LostOwnership):
        writer.write({})
    assert cleared
    named_files_exist(campaign)
    assert read_live(str(campaign), "cfg/10")["tables"] == {}


def test_a_clear_before_a_part_writer_finalises_commits_nothing(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    writer = _writer(campaign)
    writer.write({})
    cleared = _clear_after_writing(monkeypatch, campaign)
    with pytest.raises(CatalogCleared):
        writer.finalise({})
    assert cleared
    assert read_manifest(str(campaign))["tables"] == {}
    named_files_exist(campaign)


def test_a_part_writer_finalises_under_its_runs_lock(tmp_path, monkeypatch):
    """A compaction or a sweep waits for a finalise between its segment and its marks."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    writer = _writer(campaign)
    writer.write({})
    asking = Asking(monkeypatch, "cfg__10.lock")
    entered, go = _held(monkeypatch, tables, "_touch", when=_off_the_main_thread)
    finaliser = asking.start(writer.finalise, {})
    assert entered.wait(30)
    compactor = asking.start(compact, str(campaign))
    asking.reached(compactor)
    go.set()
    finaliser.join(30)
    compactor.join(30)
    assert "error" not in finaliser.out and "error" not in compactor.out
    entry = read_manifest(str(campaign), keys=["cfg/10"])["tables"]["streamed"]["runs"]["cfg/10"]
    assert entry["complete"] and entry["rows"] == 2
    named_files_exist(campaign)


# -- the sweep ------------------------------------------------------------------------------

def test_a_sweep_leaves_a_committer_that_holds_its_run(tmp_path, monkeypatch):
    """A committer held between its last check and its commit, however long: the sweep does
    not drop its segment nor delete its files, and the committer's entry stands."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
    entered, go = _held(monkeypatch, tables, "_touch", when=_off_the_main_thread)
    builder = Asking(monkeypatch, "cfg__10.lock").start(
        build, str(campaign), tables=["metrics"], runs=["cfg/10"])
    assert entered.wait(30)                     # renamed, not marked
    real_time = tables.time.time
    monkeypatch.setattr(tables.time, "time", lambda: real_time() + 3600)
    drop_superseded(str(campaign))
    go.set()
    builder.join(30)
    report = builder.out["result"]
    assert report.built == {"metrics": ["cfg/10"]} and not report.failed
    entry = _run(campaign)
    assert entry["rows"] == 2
    named_files_exist(campaign)


def test_a_segment_its_committer_left_unmarked_goes_with_its_file(tmp_path):
    """A committer that died between its segment and its marks holds no lock any more: the
    next sweep finds the segment unmarked under the run's lock and drops it, with the file
    only it names, whatever its age."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    root = Path(cache_root(str(campaign)))
    entry = dict(_run(campaign))
    orphan = root / "tables" / "metrics" / "cfg" / "10-deadbeef0000.parquet"
    orphan.write_bytes((root / entry["files"][0]).read_bytes())
    dead = tables._new_seq()
    tables._write_json(str(root / SEGMENTS_DIR / f"{dead}.json"), {
        "version": tables.CATALOG_VERSION,
        "tables": {"metrics": {"runs": {"cfg/10": {**entry, "files": [
            str(orphan.relative_to(root))]}}}}})
    assert drop_superseded(str(campaign)) == 1
    assert dead not in {p.stem for p in (root / SEGMENTS_DIR).iterdir()}
    assert not orphan.exists()
    assert _run(campaign)["rows"] == 1
    named_files_exist(campaign)


def test_a_dead_committers_segment_goes_after_its_run_was_committed_again(tmp_path):
    """The run was committed again after its committer died: the segment is older than the
    run's head, never marked, and no reader takes an entry from it; it goes with its file."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    root = Path(cache_root(str(campaign)))
    entry = dict(_run(campaign))
    orphan = root / "tables" / "other" / "cfg" / "10-deadbeef0000.parquet"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes((root / entry["files"][0]).read_bytes())
    dead = tables._new_seq([tables.head(str(campaign), "cfg/10")])
    tables._write_json(str(root / SEGMENTS_DIR / f"{dead}.json"), {
        "version": tables.CATALOG_VERSION,
        "tables": {"other": {"runs": {"cfg/10": {**entry, "files": [
            str(orphan.relative_to(root))]}}}}})
    _rebuilt(campaign, "run,value\n10,7.0\n10,8.0\n")
    assert tables.head(str(campaign), "cfg/10") > dead
    drop_superseded(str(campaign))
    assert dead not in {p.stem for p in (root / SEGMENTS_DIR).iterdir()}
    assert not orphan.exists()
    assert "other" not in read_manifest(str(campaign))["tables"], "a whole read takes none"
    named_files_exist(campaign)


# -- a query's worker processes --------------------------------------------------------------

def test_a_bulk_build_whose_commit_a_clear_refused_says_so(tmp_path, monkeypatch):
    """A worker commits its run itself, under the run's lock, as a build in this process does,
    and says when a clear refused it."""
    from robovast_data import Engine, Scope

    campaign = tmp_path / "camp"
    make_runs(campaign, range(10, 14))
    real = tables.FileCatalog.commit

    def commit(self):
        if self._work is not None and self._key == "cfg/12":
            clear_catalog(str(campaign))
        return real(self)

    monkeypatch.setattr(tables.FileCatalog, "commit", commit)
    problems = Engine([Scope(str(campaign))], workers=1).ensure(["metrics"])
    assert {p.reason for p in problems} == {tables.CLEARED}
    named_files_exist(campaign)


# -- a listing behind a commit --------------------------------------------------------------

def _listing_behind(monkeypatch, campaign, hidden: str, marks_only: bool = False) -> None:
    """Directory listings that do not show segment *hidden* yet -- or only its run's marks --
    as a shared volume may serve them right after another host renamed it into place; a
    lookup by name finds it."""
    real = tables._listing

    def listing(directory):
        if marks_only and os.path.basename(directory) == SEGMENTS_DIR:
            return real(directory)
        return [name for name in real(directory) if name != hidden]

    monkeypatch.setattr(tables, "_listing", listing)
    tables._VIEWS.clear()


def _rebuilt(campaign, rows: str) -> str:
    """Build cfg/10 again with *rows*; the segment that holds it now."""
    (campaign / "cfg" / "10" / "metrics.csv").write_text(rows)
    build(str(campaign), tables=["metrics"], runs=["cfg/10"])
    return tables.head(str(campaign), "cfg/10")


def test_a_sweep_behind_a_listing_drops_nothing_of_that_run(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    newest = _rebuilt(campaign, "run,value\n10,7.0\n10,8.0\n")
    _listing_behind(monkeypatch, campaign, newest, marks_only=True)
    drop_superseded(str(campaign))
    monkeypatch.undo()
    assert (Path(cache_root(str(campaign))) / SEGMENTS_DIR / f"{newest}.json").is_file()
    assert _rows(campaign, "cfg/10") == [7.0, 8.0]
    named_files_exist(campaign)


def _rebuilt_after_writing(monkeypatch, campaign, key: str, rows: str) -> list:
    """Once a compaction or a merge has written its file, build *key* again with *rows*, and
    serve listings that do not show the segment that commit took yet."""
    real = compact_module._compact_table
    newest = []

    def writing(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        if not newest:
            config, run_id = key.split("/")
            (campaign / config / run_id / "metrics.csv").write_text(rows)
            build(str(campaign), tables=["metrics"], runs=[key])
            newest.append(tables.head(str(campaign), key))
            _listing_behind(monkeypatch, campaign, newest[0])
        return out

    monkeypatch.setattr(compact_module, "_compact_table", writing)
    return newest


def test_a_compaction_behind_a_listing_leaves_the_run(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    newest = _rebuilt_after_writing(monkeypatch, campaign, "cfg/10",
                                    "run,value\n10,7.0\n10,8.0\n")
    compact(str(campaign))
    monkeypatch.undo()
    assert newest
    assert _rows(campaign, "cfg/10") == [7.0, 8.0]
    assert _run(campaign, "cfg/11")["compacted"]
    named_files_exist(campaign)


def test_a_merge_behind_a_listing_leaves_the_run(tmp_path, monkeypatch):
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    compact(str(campaign))
    part = _part(tmp_path, campaign, 12)
    newest = _rebuilt_after_writing(monkeypatch, campaign, "cfg/12",
                                    "run,value\n12,9.0\n12,9.5\n")
    merge(str(campaign), [part])
    monkeypatch.undo()
    assert newest
    assert _rows(campaign, "cfg/12") == [9.0, 9.5]
    named_files_exist(campaign)


def test_a_build_behind_a_listing_commits_above_the_runs_head(tmp_path, monkeypatch):
    """A build whose listing misses the run's newest segment still orders above it, and
    removes only what the entry it read named."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    newest = _rebuilt(campaign, "run,value\n10,7.0\n10,8.0\n")
    _listing_behind(monkeypatch, campaign, newest)
    (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,1.0\n10,2.0\n10,3.0\n")
    build(str(campaign), tables=["metrics"], runs=["cfg/10"])
    assert tables.head(str(campaign), "cfg/10") > newest
    monkeypatch.undo()
    assert _rows(campaign, "cfg/10") == [1.0, 2.0, 3.0]
    named_files_exist(campaign)


def test_a_downloaded_cache_compacts_and_sweeps_as_its_source_does(tmp_path):
    """A download carries the catalog and the tables; the runs' heads go with the catalog, so
    a compaction of the copy folds every run rather than leaving them all."""
    import shutil

    from robovast.execution.campaign_archive import WITH_TABLES, download_skip

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11, 12])
    build(str(campaign), tables=["metrics"])
    skip = download_skip(str(campaign), WITH_TABLES)
    copy = tmp_path / "copy" / "camp"
    for path in campaign.rglob("*"):
        rel = path.relative_to(campaign).as_posix()
        if path.is_file() and not skip(rel):
            (copy / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copy / rel)
    report = compact(str(copy))
    assert report.compacted == {"metrics": 3} and not report.left
    assert _rows(copy, "cfg/12") == [6.0]
    named_files_exist(copy)


def test_a_build_keeps_the_parts_of_a_live_entry_its_session_wrote_again(tmp_path,
                                                                        monkeypatch):
    """A build takes a run whose live stamp went stale; the session writes again while the
    build commits. The parts its live entry names stay: only the retirement of an entry
    still abandoned, under the live lock, removes them."""
    from robovast_decode.tables import live_update

    from .conftest import make_campaign

    campaign = make_campaign(tmp_path / "c", verdict=False)
    (run,) = find_runs(str(campaign))
    rows = pa.table({"campaign_id": ["c"], "config_name": ["cfg"], "run_id": [0], "x": [1]})
    writer = PartWriter(str(campaign), run)
    writer.append(Batch("rosbag2_collision", rows))
    writer.write({"cfg/0/rosbag2": 1})
    with live_update(str(campaign), "cfg/0") as live:
        live["tables"]["rosbag2_collision"]["runs"]["cfg/0"]["live"] -= 1000
    entered, go = _held(monkeypatch, tables, "_touch", when=_off_the_main_thread)
    builder = Asking(monkeypatch, "cfg__0.lock").start(build, str(campaign),
                                                       tables=["rosbag2_collision"])
    assert entered.wait(30)                     # its segment renamed, its run not marked
    writer.append(Batch("rosbag2_collision", rows))
    writer.write({"cfg/0/rosbag2": 2})          # the session goes on
    go.set()
    builder.join(30)
    assert "error" not in builder.out, builder.out.get("error")
    named_files_exist(campaign)


def test_a_build_started_while_a_clear_removes_commits_nothing_it_removed(tmp_path,
                                                                         monkeypatch):
    """A build that starts while a clear is removing the tables reads the generation only
    once the clear is done, so what it commits names files that are there."""
    import shutil

    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    build(str(campaign), tables=["metrics"])
    asking = Asking(monkeypatch, ".clear.lock")
    real_rmtree = shutil.rmtree
    builders = []

    def rmtree(path, *args, **kwargs):
        if os.path.basename(path) == tables.TABLES_DIR and not builders:
            builders.append(asking.start(build, str(campaign), tables=["metrics"],
                                         force=True))
            asking.reached(builders[0])         # waiting on the clear, or built already
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(tables.shutil, "rmtree", rmtree)
    clear_catalog(str(campaign))
    builders[0].join(30)
    assert "error" not in builders[0].out, builders[0].out.get("error")
    named_files_exist(campaign)


def test_a_compaction_behind_a_listing_of_another_compaction_leaves_the_table(tmp_path,
                                                                              monkeypatch):
    """Another compaction commits while this one writes, and this one's listing does not show
    that commit yet: the campaign's head, read by name, refuses it."""
    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    real = compact_module._compact_table
    done = []

    def writing(campaign_dir, plan, level):
        out = real(campaign_dir, plan, level)
        if not done:
            done.append(12)
            make_runs(campaign, [12])
            build(str(campaign), tables=["metrics"], runs=["cfg/12"])
            monkeypatch.setattr(compact_module, "_compact_table", real)
            compact(str(campaign))
            _listing_behind(monkeypatch, campaign, tables.head(str(campaign), None))
        return out

    monkeypatch.setattr(compact_module, "_compact_table", writing)
    report = compact(str(campaign))
    monkeypatch.undo()
    tables._VIEWS.clear()
    assert done and "metrics" in report.skipped
    assert _rows(campaign, "cfg/12") == [6.0]
    named_files_exist(campaign)


@pytest.mark.parametrize("during", [tables.HEADS_DIR, tables.RUNS_DIR, tables.SEGMENTS_DIR])
def test_a_download_taken_while_a_build_commits_lands_a_catalog_that_reads(tmp_path,
                                                                           monkeypatch,
                                                                           during):
    """A download walks the catalog in the reverse of a commit's order, heads and marks
    before the segments they name; a mark whose segment a sweep or a drop took meanwhile is
    passed over by a reader. The landed copy reads, builds, compacts and sweeps."""
    import io
    import tarfile

    from robovast.execution import campaign_archive

    campaign = tmp_path / "camp"
    make_runs(campaign, [10, 11])
    build(str(campaign), tables=["metrics"])
    real = os.scandir
    done = []

    def scandir(path):
        if os.path.basename(str(path)) == during and ".cache" in str(path) and not done:
            done.append(during)
            (campaign / "cfg" / "10" / "metrics.csv").write_text("run,value\n10,7.0\n10,8.0\n")
            build(str(campaign), tables=["metrics"], runs=["cfg/10"])
            drop_superseded(str(campaign))
        return real(path)

    monkeypatch.setattr(campaign_archive.os, "scandir", scandir)
    data = b"".join(campaign_archive.iter_campaign_tar(str(campaign), compress=False))
    monkeypatch.undo()
    assert done
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(tmp_path / "landed", filter="data")
    landed = tmp_path / "landed" / "camp"
    read_manifest(str(landed), keys=["cfg/10"])
    read_manifest(str(landed))
    build(str(landed), tables=["metrics"], runs=["cfg/10"], force=True)
    compact(str(landed))
    drop_superseded(str(landed))
    # Built again from the record the download carried, which it took before the change.
    assert _rows(landed, "cfg/10") == [5.0]
    assert _rows(landed, "cfg/11") == [5.5]


# -- the adoption of a part -----------------------------------------------------------------

def test_a_clear_waits_for_an_adoption_between_its_moves_and_its_commit(tmp_path,
                                                                        monkeypatch):
    """A part's run files are moved into place and committed holding the run's lock and the
    clear guard: a clear goes before or after, never between."""
    import shutil

    from robovast_decode.compact import adopt

    part_runs = tmp_path / "part"
    make_runs(part_runs, [10])
    build(str(part_runs), tables=["metrics"])
    campaign = tmp_path / "camp"
    make_runs(campaign, [10])
    root = Path(cache_root(str(campaign)))
    root.mkdir()
    shutil.copytree(Path(cache_root(str(part_runs))), root / "parts" / "p0")
    entered, go = _held(monkeypatch, compact_module, "commit_segment")
    asking = Asking(monkeypatch, ".clear.lock")
    adopter = asking.start(adopt, str(campaign), ["parts/p0"])
    assert entered.wait(30)                     # its files moved, not committed
    clearer = asking.start(clear_catalog, str(campaign))
    asking.reached(clearer)
    go.set()
    adopter.join(30)
    clearer.join(30)
    assert adopter.out.get("result") == ["cfg/10"], adopter.out
    assert read_manifest(str(campaign))["tables"] == {}, "the clear came after the commit"
    named_files_exist(campaign)
