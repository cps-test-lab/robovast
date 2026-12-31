# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Postprocessing leaves what the campaign declares built, or fails saying so.

"Finished" has to keep meaning "queryable": a postprocess that completes while a declared
table could not be built would make the two differ, and the difference is invisible until
somebody asks a question and gets less than the campaign recorded.
"""


import pytest

from robovast.common.campaign_data import POSTPROCESSING_RECORD
from robovast.results_processing import postprocessing
from robovast.results_processing.data_query import query_data_db
from robovast_data import Problem
from robovast_decode.tables import read_manifest

from .conftest import write_campaign_db


def _campaign_tree(tmp_path):
    """The smallest campaign ``run_postprocessing`` will finish: a record and a data file."""
    root = tmp_path / "camp-2026-01-01-000000"
    write_campaign_db(root, root.name)
    for config, run in (("cfg-a", 0), ("cfg-a", 1), ("cfg-b", 0), ("cfg-b", 1)):
        run_dir = root / config / str(run)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "nav_metrics.csv").write_text(f"duration_s,collided\n{10 + run},0\n")
    (root / "_config").mkdir()
    (root / "_config" / "campaign.vast").write_text(
        "version: 7\nexecution:\n  containers: {}\n"
        "results_processing:\n  postprocessing: []\n")
    return root


def _manifest(root):
    return read_manifest(str(root))


def test_a_successful_postprocess_leaves_the_campaign_queryable(tmp_path):
    root = _campaign_tree(tmp_path)
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert ok, message

    got = query_data_db(root, "SELECT config_name, run_id, duration_s FROM nav_metrics "
                              "ORDER BY 1, 2")["rows"]
    assert [(r["config_name"], r["run_id"], r["duration_s"]) for r in got] == [
        ("cfg-a", 0, 10), ("cfg-a", 1, 11), ("cfg-b", 0, 10), ("cfg-b", 1, 11)]
    assert {"run_health", "postprocessing_steps"} <= set(_manifest(root)["tables"])
    assert (root / POSTPROCESSING_RECORD).is_file()


def test_the_decoder_configuration_is_recorded_for_later_builds(tmp_path):
    """A table named after postprocessing is built by the configuration it declared."""
    root = _campaign_tree(tmp_path)
    postprocessing.run_postprocessing(str(tmp_path), campaign=root.name, skip_metadata=True)
    assert (root / "_execution" / "tables.yaml").is_file()


def test_a_declared_table_that_cannot_be_built_fails_postprocessing(tmp_path, monkeypatch):
    """The load-bearing direction: a table that is not there must not read as done."""
    root = _campaign_tree(tmp_path)
    monkeypatch.setattr(postprocessing, "build_tables", lambda *a, **kw: [
        Problem(campaign_id=root.name, table="poses", run="cfg-a/0", reason="bag is truncated")])

    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)

    assert ok is False
    assert "poses" in message and "bag is truncated" in message


def test_force_builds_again_from_the_records(tmp_path):
    root = _campaign_tree(tmp_path)
    postprocessing.run_postprocessing(str(tmp_path), campaign=root.name, skip_metadata=True)
    query_data_db(root, "SELECT count(*) FROM nav_metrics")
    assert "nav_metrics" in _manifest(root)["tables"]

    lines = []
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, force=True,
        output_callback=lines.append)

    assert ok, message
    assert any("cleared the campaign's tables" in line for line in lines)
    assert "nav_metrics" not in _manifest(root)["tables"], "a cleared table is built on use"
    assert query_data_db(root, "SELECT count(*) AS n FROM nav_metrics")["rows"] == [{"n": 4}]


def test_a_campaign_with_no_provenance_record_is_a_failure(tmp_path, monkeypatch):
    """What goes unwritten is the campaign's FAIR provenance record -- what an archive's
    recipient reads to know what produced the data.

    Reported as a warning, the campaign read as unqualified success while missing it, so it
    would export and be shared as complete. The message names what is missing, and says the
    tables are intact so a reader knows a re-run is cheap.
    """
    root = _campaign_tree(tmp_path)
    monkeypatch.setattr(postprocessing, "generate_campaign_metadata",
                        lambda *a, **kw: (False, "execution.yaml not found in " + str(root)))

    ok, message = postprocessing.run_postprocessing(str(tmp_path), campaign=root.name)

    assert ok is False
    assert "no FAIR provenance record" in message
    assert "execution.yaml not found" in message, "the underlying reason has to survive"
    assert "re-running postprocessing" in message, "and what it costs to fix"


def test_the_derived_data_is_still_recorded_when_the_record_is_not(tmp_path, monkeypatch):
    """The postprocessing record says what was derived, and that stays true when the
    metadata step fails; the failure travels in the return value instead."""
    root = _campaign_tree(tmp_path)
    monkeypatch.setattr(postprocessing, "generate_campaign_metadata",
                        lambda *a, **kw: (False, "no execution.yaml"))

    ok, _message = postprocessing.run_postprocessing(str(tmp_path), campaign=root.name)

    assert ok is False
    assert (root / POSTPROCESSING_RECORD).is_file()


def test_replay_builds_every_table_the_records_can_give(tmp_path):
    """``force`` builds the declared tables again; ``replay`` builds every table the records
    can give, for every run, so a table nobody has asked for yet is there afterwards."""
    root = _campaign_tree(tmp_path)
    postprocessing.run_postprocessing(str(tmp_path), campaign=root.name, skip_metadata=True)
    assert "nav_metrics" not in _manifest(root)["tables"], "declared tables only"

    lines = []
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, replay=True,
        output_callback=lines.append)

    assert ok, message
    assert any("Replay: cleared the campaign's tables" in line for line in lines)
    entries = _manifest(root)["tables"]["nav_metrics"]["runs"]
    assert set(entries) == {"cfg-a/0", "cfg-a/1", "cfg-b/0", "cfg-b/1"}
    assert all(e["files"] for e in entries.values()), "built, not merely looked for"
    assert {"run_health", "postprocessing_steps"} <= set(_manifest(root)["tables"])
    assert (root / POSTPROCESSING_RECORD).is_file()


def test_a_record_that_cannot_be_written_fails_postprocessing(tmp_path, monkeypatch):
    """The record is what says the campaign is postprocessed: a pass that could not write it
    must not report success while the campaign reads as not postprocessed."""
    root = _campaign_tree(tmp_path)

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(postprocessing, "_write_postprocessing_provenance_yaml", refuse)
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)

    assert ok is False
    assert "postprocessing record could not be written" in message
    assert not (root / POSTPROCESSING_RECORD).is_file()


def test_the_record_writer_raises_rather_than_skipping(tmp_path):
    root = tmp_path / "camp"
    root.mkdir()
    (root / "_transient").write_text("a file where the directory should be")
    with pytest.raises(OSError):
        postprocessing._write_postprocessing_provenance_yaml(str(root), [])  # pylint: disable=protected-access


def test_a_write_that_fails_part_way_leaves_no_record(tmp_path, monkeypatch):
    """A truncated record would read as a finished pass; the record appears whole or not at
    all."""
    root = tmp_path / "camp"
    root.mkdir()

    def fail_part_way(_data, stream, **_kwargs):
        stream.write("generated_by: robovast\n")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(postprocessing.yaml, "dump", fail_part_way)
    with pytest.raises(OSError):
        postprocessing._write_postprocessing_provenance_yaml(str(root), [])  # pylint: disable=protected-access
    assert list((root / "_transient").iterdir()) == []


def test_the_campaign_end_builds_on_the_cluster_only_the_runs_still_missing_a_table(tmp_path):
    """A search's batches built their runs' tables already; the campaign's end sends only
    the runs some declared table is missing for, and none when there are none."""
    from robovast_decode.build import build
    root = _campaign_tree(tmp_path)
    for run_dir in root.glob("cfg-*/*"):
        (run_dir / "test.xml").write_text("<testsuite/>")     # final, so a built run is done
    build(str(root), runs=["cfg-a/0", "cfg-a/1", "cfg-b/0"])
    asked = []

    def builder(tables, runs=None):
        asked.append(sorted(runs))
        build(str(root), tables=tables, runs=runs)
        return runs

    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, table_builder=builder)
    assert ok, message
    assert asked == [["cfg-b/1"]]
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, table_builder=builder,
        force=False)
    assert ok, message
    assert asked == [["cfg-b/1"]], "nothing is missing the second time"


def test_a_step_that_hands_rows_over_leaves_each_run_its_table_at_the_campaigns_end(tmp_path):
    """The rows become each run's own file -- the campaign's table of that name, a record
    kept with the runs -- named as postprocessing's output, so a raw download leaves them."""
    import textwrap

    from robovast.execution import campaign_archive

    root = _campaign_tree(tmp_path)
    (root / "_config" / "steps.py").write_text(textwrap.dedent('''\
        from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

        class Doubled(BasePostprocessingPlugin):
            tables = ("nav_metrics",)
            outputs = ("doubled",)

            def derive(self, data, runs, config_dir):
                rows = data.table("nav_metrics")[["config_name", "run_id", "duration_s"]]
                rows = rows[rows["run_id"] == 1]
                return {"doubled": rows.assign(twice=rows["duration_s"] * 2)}
        '''))
    (root / "_config" / "campaign.vast").write_text(
        "version: 7\nexecution:\n  containers: {}\n"
        "results_processing:\n  postprocessing:\n  - ./steps.py:Doubled\n")
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert ok, message

    got = query_data_db(root, "SELECT config_name, run_id, twice FROM doubled ORDER BY 1")["rows"]
    assert [(r["config_name"], r["run_id"], r["twice"]) for r in got] == [
        ("cfg-a", 1, 22), ("cfg-b", 1, 22)]
    assert not (root / "cfg-a" / "0" / "doubled.csv").exists(), "a run with no row has none"
    skip = campaign_archive.download_skip(str(root), campaign_archive.RAW)
    assert skip("cfg-a/1/doubled.csv") and not skip("cfg-a/1/nav_metrics.csv")

    # Run again, the step writes over its own files and removes those it no longer has a row
    # for; a run's own file of that name is never written over, and the step is refused.
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert ok, message
    (root / "cfg-a" / "0" / "doubled.csv").write_text("twice\n99\n")
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert not ok and "cfg-a/0/doubled.csv" in message
    assert (root / "cfg-a" / "0" / "doubled.csv").read_text() == "twice\n99\n"


def test_the_campaign_end_counts_the_runs_the_cluster_built_not_those_asked(tmp_path):
    from robovast_decode.build import build
    root = _campaign_tree(tmp_path)
    for run_dir in root.glob("cfg-*/*"):
        (run_dir / "test.xml").write_text("<testsuite/>")
    build(str(root), runs=["cfg-a/0", "cfg-a/1"])

    def builder(tables, runs=None):
        build(str(root), tables=tables, runs=sorted(runs)[:1])      # one of the two asked
        return runs

    lines = []
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, table_builder=builder,
        output_callback=lines.append)
    assert ok, message
    assert "✓ the tables of 1 run(s) built on the cluster, 1 still lacking some" in lines


def test_a_stop_that_ends_the_cluster_build_at_the_end_builds_nothing_here(tmp_path,
                                                                           monkeypatch):
    root = _campaign_tree(tmp_path)
    stopped = []
    decoded = []
    monkeypatch.setattr(postprocessing, "build_tables",
                        lambda *a, **k: decoded.append(1) or [])

    def builder(tables, runs=None):
        stopped.append(1)
        raise RuntimeError("the build was stopped")

    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, table_builder=builder,
        should_stop=lambda: bool(stopped))
    assert not ok and message == postprocessing.POSTPROCESSING_CANCELLED
    assert not decoded


def test_a_failing_cluster_build_at_the_end_fails_the_pass_by_name(tmp_path, monkeypatch):
    root = _campaign_tree(tmp_path)
    decoded = []
    monkeypatch.setattr(postprocessing, "build_tables",
                        lambda *a, **k: decoded.append(1) or [])

    def builder(tables, runs=None):
        raise RuntimeError("no node could take a part")

    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True, table_builder=builder)
    assert not ok and "no node could take a part" in message
    assert not decoded and not (root / POSTPROCESSING_RECORD).exists()


def test_a_query_after_a_second_pass_reads_what_that_pass_wrote(tmp_path):
    """The second pass writes each run's file anew -- here of the very same size -- and the
    table a query reads is built from that file, not kept from the one before."""
    import textwrap

    root = _campaign_tree(tmp_path)
    (root / "_config" / "steps.py").write_text(textwrap.dedent('''\
        from pathlib import Path
        from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

        class Scaled(BasePostprocessingPlugin):
            tables = ("nav_metrics",)
            outputs = ("scaled",)

            def derive(self, data, runs, config_dir):
                factor = int((Path(config_dir) / "factor.txt").read_text())
                rows = data.table("nav_metrics")[["config_name", "run_id", "duration_s"]]
                return {"scaled": rows.assign(v=rows["duration_s"] * factor)}
        '''))
    (root / "_config" / "factor.txt").write_text("2")
    (root / "_config" / "campaign.vast").write_text(
        "version: 7\nexecution:\n  containers: {}\n"
        "results_processing:\n  postprocessing:\n  - ./steps.py:Scaled\n")
    query = "SELECT v FROM scaled WHERE config_name = 'cfg-a' AND run_id = 1"
    assert postprocessing.run_postprocessing(str(tmp_path), campaign=root.name,
                                             skip_metadata=True)[0]
    assert query_data_db(root, query)["rows"][0]["v"] == 22
    (root / "_config" / "factor.txt").write_text("3")
    assert postprocessing.run_postprocessing(str(tmp_path), campaign=root.name,
                                             skip_metadata=True)[0]
    assert query_data_db(root, query)["rows"][0]["v"] == 33


def test_a_run_file_a_step_writes_is_refused_for_a_table_the_decoder_builds(tmp_path):
    """At the campaign's end too: a table the decoder builds itself, or from the runs'
    recordings, is refused before any run's file is written."""
    import pyarrow as pa

    from robovast_decode.build import find_runs
    from tests.robovast_decode.conftest import make_campaign

    campaign = make_campaign(tmp_path / "camp")
    runs = find_runs(str(campaign))
    rows = pa.table({"campaign_id": ["camp"], "config_name": ["cfg"], "run_id": [0],
                     "x": [1.0]})
    for table, said in (("runs", "builds itself"), ("poses", "from the recordings of cfg/0")):
        with pytest.raises(ValueError, match=said):
            postprocessing._write_run_files(  # pylint: disable=protected-access
                str(campaign), "Step", {}, {table: rows}, runs)
        assert not (campaign / "cfg" / "0" / f"{table}.csv").exists()


def test_a_pass_that_stops_part_way_leaves_no_table_read_from_the_file_before(tmp_path,
                                                                             monkeypatch):
    """A run whose file a step's rows replace has its table entered as not current first, so
    a pass that fails between two runs' files leaves none read as current."""
    import pyarrow as pa

    from robovast_decode.build import build, find_runs

    root = _campaign_tree(tmp_path)
    for run_dir in root.glob("cfg-*/*"):
        (run_dir / "test.xml").write_text("<testsuite/>")     # final, so a built run is done
    rows = pa.table({"campaign_id": [root.name] * 2, "config_name": ["cfg-a", "cfg-b"],
                     "run_id": [0, 0], "twice": [1.0, 2.0]})
    runs = [r for r in find_runs(str(root)) if r.run_id == 0]
    postprocessing._write_run_files(  # pylint: disable=protected-access
        str(root), "Step", {}, {"doubled": rows}, runs)
    build(str(root), tables=["doubled"])
    assert all(_manifest(root)["tables"]["doubled"]["runs"][r.key]["complete"] for r in runs)
    real = postprocessing.os.replace
    written = []

    def fails_second(src, dst):
        if dst.endswith("doubled.csv"):
            written.append(dst)
            if len(written) == 2:
                raise OSError(28, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(postprocessing.os, "replace", fails_second)
    with pytest.raises(OSError):
        postprocessing._write_run_files(  # pylint: disable=protected-access
            str(root), "Step", {}, {"doubled": rows.set_column(3, "twice", pa.array([5.0, 6.0]))},
            runs)
    entries = _manifest(root)["tables"]["doubled"]["runs"]
    assert not any(entries[r.key]["complete"] for r in runs), "read as current from before"


def _with_step(root, body, table="doubled"):
    """The campaign's end given a step that hands *body* over as *table*."""
    (root / "_config" / "steps.py").write_text(
        "from robovast.results_processing.postprocessing_plugins import "
        "BasePostprocessingPlugin\n\n"
        "class Step(BasePostprocessingPlugin):\n"
        "    tables = ('nav_metrics',)\n"
        f"    outputs = ({table!r},)\n"
        f"    own_headers = {{{table!r}: ('once', 'twice')}}\n\n"
        "    def derive(self, data, runs, config_dir):\n"
        "        rows = data.table('nav_metrics')[['config_name', 'run_id', 'duration_s']]\n"
        f"        return {{{table!r}: {body}}}\n")
    (root / "_config" / "campaign.vast").write_text(
        "version: 7\nexecution:\n  containers: {}\n"
        "results_processing:\n  postprocessing:\n  - ./steps.py:Step\n")


@pytest.mark.parametrize("name", ["my-doubled.csv", "my_doubled.jsonl"])
def test_a_runs_own_file_of_the_table_under_another_name_refuses_the_step(tmp_path, name):
    root = _campaign_tree(tmp_path)
    _with_step(root, "rows", table="my_doubled")
    text = "v\n1\n" if name.endswith("csv") else '{"format": "some_log"}\n{"v": 1}\n'
    (root / "cfg-a" / "0" / name).write_text(text)
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert not ok and name in message
    assert not list(root.glob("*/*/my_doubled.csv"))
    if name.endswith("csv"):
        got = query_data_db(root, "SELECT v FROM my_doubled")["rows"]
        assert [r["v"] for r in got] == [1], "the run's table is read as before"


def test_a_step_writes_over_the_files_it_knows_as_its_own(tmp_path):
    root = _campaign_tree(tmp_path)
    _with_step(root, "rows.assign(twice=rows['duration_s'] * 2)")
    for run in ("cfg-a/0", "cfg-a/1", "cfg-b/0", "cfg-b/1"):
        (root / run / "doubled.csv").write_text("once,twice\n1,2\n")
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert ok, message
    got = query_data_db(root, "SELECT twice FROM doubled ORDER BY 1")["rows"]
    assert [r["twice"] for r in got] == [20, 20, 22, 22]


def test_text_that_begins_with_a_hash_is_kept(tmp_path):
    root = _campaign_tree(tmp_path)
    _with_step(root, "rows.drop(columns='duration_s').assign(color='#ff0000', v=1.5)")
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert ok, message
    got = query_data_db(root, "SELECT color, v FROM doubled")["rows"]
    assert [(r["color"], r["v"]) for r in got] == [("#ff0000", 1.5)] * 4


@pytest.mark.parametrize("body, said", [
    ("rows.assign(config_name='elsewhere')", "elsewhere/"),
    ("rows.assign(run_id=rows['run_id'].astype('Int64').where(rows['run_id'] > 0))", "None"),
])
def test_a_row_that_names_no_run_of_the_pass_is_refused(tmp_path, body, said):
    root = _campaign_tree(tmp_path)
    _with_step(root, body)
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert not ok and "none of the runs" in message and said in message


def test_a_file_another_step_of_the_pass_wrote_refuses_the_step_every_time(tmp_path):
    root = _campaign_tree(tmp_path)
    _with_step(root, "rows")
    steps = root / "_config" / "steps.py"
    steps.write_text(steps.read_text() + (
        "\n\nclass Writer(BasePostprocessingPlugin):\n"
        "    def __call__(self, results_dir, config_dir, **kwargs):\n"
        "        import os\n"
        "        with open(f'{results_dir}/cfg-a/0/doubled.csv', 'w', encoding='utf-8') as fh:\n"
        "            fh.write('mine\\n1\\n')\n"
        "        return True, 'wrote', [{'output': f'{os.path.basename(results_dir)}'\n"
        "                                          '/cfg-a/0/doubled.csv', 'sources': []}]\n"))
    vast = root / "_config" / "campaign.vast"
    vast.write_text(vast.read_text().replace("  - ./steps.py:Step",
                                             "  - ./steps.py:Writer\n  - ./steps.py:Step"))
    for _ in range(2):
        ok, message = postprocessing.run_postprocessing(
            str(tmp_path), campaign=root.name, skip_metadata=True)
        assert not ok and "cfg-a/0/doubled.csv" in message
    assert (root / "cfg-a" / "0" / "doubled.csv").read_text() == "mine\n1\n"


def test_a_text_of_several_lines_is_kept_whole(tmp_path):
    root = _campaign_tree(tmp_path)
    _with_step(root, "rows.assign(trace='SIG\\n#0 abort\\n#1 main', v=7)")
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert ok, message
    got = query_data_db(root, "SELECT trace, v FROM doubled")["rows"]
    assert [(r["trace"], r["v"]) for r in got] == [("SIG\n#0 abort\n#1 main", 7)] * 4


def test_rows_with_no_column_of_their_own_are_refused_at_the_campaigns_end(tmp_path):
    root = _campaign_tree(tmp_path)
    _with_step(root, "rows[['config_name', 'run_id']]")
    ok, message = postprocessing.run_postprocessing(
        str(tmp_path), campaign=root.name, skip_metadata=True)
    assert not ok and "no column but the run" in message
    assert not list(root.glob("*/*/doubled.csv"))


@pytest.mark.parametrize("fails", ["raises", "is gone"])
def test_the_files_a_step_that_fails_now_left_before_stay_what_they_were(tmp_path, fails):
    """The record names them as the earlier pass made them, so a raw download leaves them out."""
    from robovast.common.campaign_data import postprocessing_entries
    from robovast.execution import campaign_archive

    root = _campaign_tree(tmp_path)
    vast = root / "_config" / "campaign.vast"
    _with_step(root, "rows.assign(k=k)")
    steps = root / "_config" / "steps.py"
    steps.write_text(steps.read_text().replace("config_dir):", "config_dir, k):"))
    vast.write_text(vast.read_text().replace("./steps.py:Step", "./steps.py:Step: {k: 3}"))

    def run():
        return postprocessing.run_postprocessing(
            str(tmp_path), campaign=root.name, skip_metadata=True)

    def recorded():
        entries = postprocessing_entries((root / POSTPROCESSING_RECORD).read_bytes())
        return sorted((e["output"], e["params"]["k"]) for e in entries)

    ok, message = run()
    assert ok, message
    before = recorded()
    assert len(before) == 4 and {k for _path, k in before} == {3}
    vast.write_text(vast.read_text().replace("k: 3", "k: 5"))
    steps.write_text(steps.read_text().replace("k=k", "k=1 / 0") if fails == "raises"
                     else "raise ImportError('gone')\n")
    for _ in range(2):
        ok, _message = run()
        assert not ok and recorded() == before
    skip = campaign_archive.download_skip(str(root), campaign_archive.RAW)
    assert skip("cfg-a/1/doubled.csv") and not skip("cfg-a/1/nav_metrics.csv")
