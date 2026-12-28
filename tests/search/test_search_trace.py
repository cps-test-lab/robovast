# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""What a search derived per batch is kept once, in its own place, and is what it scored.

The rows a search's steps hand over for a batch are its trace: written under ``_search/``,
never into the runs' own directories, read by a query as the ``search`` schema, handed to the
extractor as they are kept, and carried by every surface that hands a campaign over.
"""

# pylint: disable=protected-access

import io
import os
import tarfile
import textwrap

import pyarrow.parquet as pq
import pytest

from robovast.common.config import SearchConfig
from robovast.common.store import STORE_FILENAME, CampaignStore
from robovast.execution import campaign_archive
from robovast.execution.backends import ExecutionBackend, RunOptions
from robovast.execution.controller import CampaignController
from robovast.search.evaluator import Evaluator
from robovast.search.stopping import build_stop_conditions
from robovast.search.strategy import build_strategy
from robovast.service.exports import add_records
from robovast_data import Engine, Scope

STEP = textwrap.dedent('''\
    from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

    class Speeds(BasePostprocessingPlugin):
        tables = ("samples",)
        outputs = ("speeds",)

        def derive(self, data, runs, config_dir):
            rows = data.table("samples")
            rows = rows.groupby(["config_name", "run_id"], as_index=False)["v"].max()
            return {"speeds": rows.rename(columns={"v": "top_speed"})}

    class Files(BasePostprocessingPlugin):
        def __call__(self, results_dir, config_dir, **kwargs):
            return True, "wrote nothing"
    ''')


def _cfg(batches):
    return SearchConfig(
        strategy="random", search_space={"x": {"type": "float", "low": 0, "high": 1}},
        extract={"plugin": "failure_rate"},
        objectives=[{"name": "failure_rate", "direction": "maximize"}],
        per_batch=2, budget=[{"batches": batches}], seed=1)


class _Compose:
    def compose(self, param_sets, output_dir):
        name_by_id = {ps.id: f"c{ps.id}" for ps in param_sets}
        return ({"execution": {"containers": {"scenario": {"image": "img"}}, "runs": 1},
                 "configs": [{"name": n} for n in name_by_id.values()]}, name_by_id)


class _Backend(ExecutionBackend):
    """Runs that leave a verdict and the samples a step reads."""

    def run_batch(self, campaign_data, *, campaign_root, batch_tag, runs, options):
        for cfg in campaign_data["configs"]:
            for run in range(runs):
                run_dir = os.path.join(campaign_root, cfg["name"], str(run))
                os.makedirs(run_dir, exist_ok=True)
                with open(os.path.join(run_dir, "test.xml"), "w", encoding="utf-8") as fh:
                    fh.write('<testsuite errors="0" failures="0" tests="1">'
                             '<testcase name="t" time="1.0"/></testsuite>')
                with open(os.path.join(run_dir, "samples.csv"), "w", encoding="utf-8") as fh:
                    fh.write(f"v\n{run}\n{run + 0.5}\n")


@pytest.fixture(name="searched")
def _searched(tmp_path, monkeypatch):
    """A search of three batches, and the rows its extractor was handed per configuration."""
    (tmp_path / "steps.py").write_text(STEP)
    cfg = _cfg(batches=3)
    handed = {}
    real = Evaluator.evaluate

    def recording(self, config_dir, params, rows):
        handed[config_dir.name] = {t: r.copy() for t, r in rows.items()}
        return real(self, config_dir, params, rows)

    monkeypatch.setattr(Evaluator, "evaluate", recording)
    controller = CampaignController(
        campaign_id="camp", results_dir=str(tmp_path), runs=2, backend=_Backend(),
        options=RunOptions(), store=CampaignStore(tmp_path / "camp" / STORE_FILENAME),
        campaign_config_dump={"version": 1}, vast_dir=str(tmp_path),
        strategy=build_strategy(cfg), evaluator=Evaluator(cfg, str(tmp_path)),
        compose=_Compose(), per_batch=cfg.per_batch,
        stop_conditions=build_stop_conditions(cfg), postprocessing=["./steps.py:Speeds"])
    controller.run()
    return tmp_path / "camp", handed


def test_each_batch_keeps_its_trace_under_its_own_place_and_none_in_the_runs(searched):
    campaign, _handed = searched
    trace = sorted(p.relative_to(campaign).as_posix() for p in (campaign / "_search").rglob("*"))
    assert trace == ["_search/batch-0", "_search/batch-0/speeds.parquet",
                     "_search/batch-1", "_search/batch-1/speeds.parquet",
                     "_search/batch-2", "_search/batch-2/speeds.parquet"]
    run_files = sorted(p.name for p in campaign.glob("c*/*/*") if p.is_file())
    assert set(run_files) == {"samples.csv", "test.xml"}, "a step writes nothing into a run"
    rows = pq.read_table(campaign / "_search" / "batch-1" / "speeds.parquet")
    assert rows.column_names[:5] == ["config_name", "run_id", "batch", "batch_id", "step"]
    assert set(rows.column("batch").to_pylist()) == {"batch-1"}
    assert set(rows.column("step").to_pylist()) == {"./steps.py:Speeds"}


def test_a_query_reads_the_trace_as_the_search_schema_and_the_tables_hold_none_of_it(searched):
    campaign, _handed = searched
    engine = Engine([Scope(str(campaign))], workers=1)
    rows = engine.arrow("SELECT batch, count(*) AS n FROM search.speeds GROUP BY batch "
                        "ORDER BY batch").to_pylist()
    assert rows == [{"batch": f"batch-{i}", "n": 4} for i in range(3)]
    catalog = engine.catalog()
    assert catalog["search.speeds"]["kind"] == "record"
    assert "speeds" not in catalog, "the trace is not one of the campaign's tables"
    first = engine.arrow("SELECT min(config_name) AS c FROM search.speeds").column("c")[0]
    one = Engine([Scope(str(campaign), first.as_py(), 0)], workers=1).arrow(
        "SELECT config_name, run_id FROM search.speeds").to_pylist()
    assert one == [{"config_name": first.as_py(), "run_id": 0}], "a scope narrows the trace"


def test_the_extractor_scores_the_rows_the_trace_keeps(searched):
    campaign, handed = searched
    engine = Engine([Scope(str(campaign))], workers=1)
    for config_name, rows in handed.items():
        kept = engine.arrow(
            f"SELECT run_id, top_speed FROM search.speeds WHERE config_name = '{config_name}' "
            "ORDER BY run_id").to_pylist()
        scored = rows["speeds"].sort_values("run_id")[["run_id", "top_speed"]]
        assert scored.to_dict("records") == kept
    assert len(handed) == 6


def test_every_surface_that_hands_the_campaign_over_carries_the_trace(searched):
    campaign, _handed = searched
    member = "_search/batch-0/speeds.parquet"
    for contents in campaign_archive.CONTENTS:
        assert not campaign_archive.download_skip(str(campaign), contents)(member), contents
    assert "_search" not in campaign_archive.DEFAULT_EXCLUDE
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        add_records(tar, campaign, "camp")
    with tarfile.open(fileobj=io.BytesIO(buffer.getvalue())) as tar:
        assert f"camp/{member}" in tar.getnames()


def test_a_step_that_does_not_hand_its_rows_over_is_refused_for_a_search(tmp_path):
    from robovast.common.config_validation import _postprocessing_problems

    (tmp_path / "steps.py").write_text(STEP)
    problems = _postprocessing_problems(["./steps.py:Files", "./steps.py:Speeds"],
                                        str(tmp_path), "search.postprocessing",
                                        rows_only=True)
    assert len(problems) == 1
    assert "./steps.py:Files" in str(problems[0]) and "derive" in str(problems[0])
    assert _postprocessing_problems(["./steps.py:Files"], str(tmp_path),
                                    "results_processing.postprocessing") == []


def test_a_batch_run_again_keeps_only_what_its_steps_handed_over_this_time(tmp_path):
    import pyarrow as pa

    from robovast.search.trace import write_trace

    rows = pa.table({"config_name": ["c"], "run_id": [0], "v": [1.0]})
    write_trace(str(tmp_path), "batch-0", 1, {"a": rows, "b": rows}, {"a": "s", "b": "s"})
    write_trace(str(tmp_path), "batch-0", 1, {"a": rows}, {"a": "s"})
    assert sorted(p.name for p in (tmp_path / "_search" / "batch-0").iterdir()) == [
        "a.parquet"]


def test_a_batch_run_again_under_another_grouping_keeps_one_trace(tmp_path):
    import pyarrow as pa

    from robovast.search.trace import write_trace

    rows = pa.table({"config_name": ["c"], "run_id": [0], "v": [1.0]})
    batch = tmp_path / "_search" / "batch-0"
    write_trace(str(tmp_path), "batch-0", 1, {"a": rows}, {"a": "s"})
    write_trace(str(tmp_path), "batch-0/reps-0", 1, {"a": rows}, {"a": "s"})
    assert sorted(str(p.relative_to(batch)) for p in batch.rglob("*.parquet")) == [
        os.path.join("reps-0", "a.parquet")]
    write_trace(str(tmp_path), "batch-0", 1, {"a": rows}, {"a": "s"})
    assert sorted(str(p.relative_to(batch)) for p in batch.rglob("*.parquet")) == ["a.parquet"]


def test_each_group_of_repetitions_keeps_its_own_runs_in_its_trace(tmp_path):
    """A batch run in groups of repetitions keeps a trace per group, each holding the runs
    of that group's configurations once, so a query over the trace counts each run once."""
    from robovast.search.types import ParamSet
    from tests.search.test_loop_and_store import _Fixed

    (tmp_path / "steps.py").write_text(STEP)
    cfg = _cfg(batches=1)
    sets = [ParamSet(values={"x": 0.1}, n_reps=1), ParamSet(values={"x": 0.2}, n_reps=1),
            ParamSet(values={"x": 0.3}, n_reps=2)]
    controller = CampaignController(
        campaign_id="camp", results_dir=str(tmp_path), runs=2, backend=_Backend(),
        options=RunOptions(), store=CampaignStore(tmp_path / "camp" / STORE_FILENAME),
        campaign_config_dump={"version": 1}, vast_dir=str(tmp_path),
        strategy=_Fixed(cfg, sets), evaluator=Evaluator(cfg, str(tmp_path)),
        compose=_Compose(), per_batch=3, stop_conditions=build_stop_conditions(cfg),
        postprocessing=["./steps.py:Speeds"])
    controller.run()
    campaign = tmp_path / "camp"
    one = pq.read_table(campaign / "_search" / "batch-0" / "reps-1" / "speeds.parquet")
    two = pq.read_table(campaign / "_search" / "batch-0" / "reps-2" / "speeds.parquet")
    assert sorted(set(one.column("config_name").to_pylist())) == sorted(
        f"c{ps.id}" for ps in sets[:2])
    assert set(two.column("config_name").to_pylist()) == {f"c{sets[2].id}"}
    rows = Engine([Scope(str(campaign))], workers=1).arrow(
        "SELECT config_name, run_id, count(*) AS n FROM search.speeds GROUP BY 1, 2")
    assert rows.num_rows == 4 and set(rows.column("n").to_pylist()) == {1}


def test_a_copied_campaign_reads_its_trace_as_its_own(searched, tmp_path):
    import shutil

    campaign, _handed = searched
    copy = tmp_path / "elsewhere" / "camp-copy"
    shutil.copytree(campaign, copy)
    ids = Engine([Scope(str(copy))], workers=1).arrow(
        "SELECT DISTINCT campaign_id FROM search.speeds").column("campaign_id").to_pylist()
    assert ids == ["camp-copy"]


@pytest.mark.parametrize("run_id, config_name", [(["0"], ["c"]), ([0], [1])],
                         ids=["text run_id", "numeric config_name"])
def test_rows_that_name_their_run_by_other_types_are_refused(tmp_path, run_id, config_name):
    import pandas as pd

    from robovast.results_processing.postprocessing import derive_step

    class Odd:
        outputs = ("odd",)

        def derive(self, data, runs, config_dir):
            return {"odd": pd.DataFrame({"config_name": config_name, "run_id": run_id})}

    with pytest.raises(ValueError, match="a run is named by text and an integer"):
        derive_step(Odd(), "odd", {}, None, [], str(tmp_path), "camp")


@pytest.mark.parametrize("column", ["batch", "batch_id", "step"])
def test_rows_that_carry_a_trace_column_are_refused(tmp_path, column):
    """The trace stamps these columns: a step's own would be written over, and what was kept
    would differ from what the extractor scored."""
    import pandas as pd

    from robovast.results_processing.postprocessing import derive_step

    class Stepped:
        outputs = ("stepped",)

        def derive(self, data, runs, config_dir):
            return {"stepped": pd.DataFrame({"config_name": ["c"], "run_id": [0], column: [7]})}

    with pytest.raises(ValueError, match=f"stepped carry {column}, which name"):
        derive_step(Stepped(), "stepped", {}, None, [], str(tmp_path), "camp")


def test_a_query_that_reads_no_trace_walks_none_of_it(tmp_path, monkeypatch):
    """A one-run query costs the same however many batches the trace holds: only a query
    naming search.<table> looks at the trace, and a step reading its runs' tables never does."""
    import pyarrow as pa

    from robovast.results_processing.postprocessing import StepData
    from robovast.search.trace import write_trace
    from robovast_data import engine as engine_module
    from robovast_decode.build import build, find_runs
    from tests.robovast_data.conftest import write_store
    from tests.robovast_decode.test_catalog_cost import make_runs

    campaign = tmp_path / "camp"
    make_runs(campaign, [100, 101])
    write_store(campaign, {"cfg": {"runs": {100: "passed", 101: "passed"}}})
    build(str(campaign), tables=["metrics"])
    rows = pa.table({"config_name": ["cfg"], "run_id": [100], "v": [1.0]})
    for batch in range(50):
        write_trace(str(campaign), f"batch-{batch}", batch, {"speeds": rows}, {"speeds": "s"})
    walked = []
    real = engine_module.os.walk
    monkeypatch.setattr(engine_module.os, "walk",
                        lambda top, *a, **k: ("_search" in str(top) and walked.append(top))
                        or real(top, *a, **k))
    one = Engine([Scope(str(campaign), "cfg", 100)], workers=1)
    assert one.arrow("SELECT value FROM metrics").num_rows == 1
    run = find_runs(str(campaign), keys=["cfg/100"])[0]
    assert len(StepData([Scope(str(campaign))], {}, trace=False).of_run(run).tables)
    assert not walked, "the trace was walked for a query that reads none of it"
    assert one.arrow("SELECT count(*) AS n FROM search.speeds").column("n")[0].as_py() == 50
    assert walked


def test_a_batch_refuses_a_step_that_does_not_hand_its_rows_over_by_name(tmp_path):
    """Validation names it before a search starts; a batch run anyway refuses it too."""
    from robovast.results_processing.postprocessing import derive_batch

    (tmp_path / "steps.py").write_text(STEP)
    campaign = tmp_path / "camp"
    (campaign / "c" / "0").mkdir(parents=True)
    (campaign / "c" / "0" / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")
    with pytest.raises(ValueError, match=r"\./steps\.py:Files does not hand its rows over"):
        derive_batch(["./steps.py:Files"], str(campaign), str(tmp_path), ["c/0"],
                     output=lambda _line: None)


BAD_STEPS = textwrap.dedent('''\
    from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

    class Named(BasePostprocessingPlugin):
        outputs = ("Top-Speed",)

        def derive(self, data, runs, config_dir):
            return {"Top-Speed": data}

    class Speeds(BasePostprocessingPlugin):
        outputs = ("speeds",)

        def derive(self, data, runs, config_dir):
            import pandas as pd
            return {"speeds": pd.DataFrame({"config_name": ["c"], "run_id": [0], "v": [1.0]})}

    class Again(Speeds):
        pass
    ''')


@pytest.mark.parametrize("table", ["Top-Speed", "../speeds", "0speeds", ""])
def test_a_step_output_that_is_no_table_name_is_refused(tmp_path, table):
    """A step's table is named as a run's own table is: its rows become a run's <table>.csv
    and a query's table, which must read back by the same name."""
    import pandas as pd

    from robovast.results_processing.postprocessing import derive_step

    class Named:
        outputs = (table,)

        def derive(self, data, runs, config_dir):
            return {table: pd.DataFrame({"config_name": ["c"], "run_id": [0]})}

    with pytest.raises(ValueError, match="is not a table name"):
        derive_step(Named(), "named", {}, None, [], str(tmp_path), "camp")


def test_validation_refuses_a_step_output_that_is_no_table_name(tmp_path):
    from robovast.common.config_validation import _postprocessing_problems

    (tmp_path / "steps.py").write_text(BAD_STEPS)
    problems = _postprocessing_problems(["./steps.py:Named"], str(tmp_path),
                                        "search.postprocessing", rows_only=True)
    assert len(problems) == 1 and "'Top-Speed' is not a table name" in str(problems[0])


@pytest.mark.parametrize("table", ["runs", "run_health", "ground_truth_poses", "run_log"])
def test_a_step_output_the_decoder_builds_itself_is_refused(tmp_path, table):
    """The decoder builds these tables itself and reads no run's file of their name as them:
    a step producing one would report success and its rows would never be read."""
    import pandas as pd

    from robovast.common.config_validation import _postprocessing_problems
    from robovast.results_processing.postprocessing import derive_step

    class Named:
        outputs = (table,)

        def derive(self, data, runs, config_dir):
            return {table: pd.DataFrame({"config_name": ["c"], "run_id": [0]})}

    with pytest.raises(ValueError, match="the decoder builds itself"):
        derive_step(Named(), "named", {}, None, [], str(tmp_path), "camp")
    (tmp_path / "steps.py").write_text(textwrap.dedent(f"""\
        from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

        class Builtin(BasePostprocessingPlugin):
            outputs = ({table!r},)

            def derive(self, data, runs, config_dir):
                return {{}}
        """))
    problems = _postprocessing_problems(["./steps.py:Builtin"], str(tmp_path),
                                        "search.postprocessing", rows_only=True)
    assert len(problems) == 1 and "the decoder builds itself" in str(problems[0])


def test_two_steps_that_produce_one_table_are_refused_naming_both(tmp_path):
    from robovast.common.config_validation import _postprocessing_problems
    from robovast.results_processing.postprocessing import derive_batch

    (tmp_path / "steps.py").write_text(BAD_STEPS)
    steps = ["./steps.py:Speeds", "./steps.py:Again"]
    problems = _postprocessing_problems(steps, str(tmp_path), "search.postprocessing",
                                        rows_only=True)
    assert len(problems) == 1
    assert "./steps.py:Speeds and ./steps.py:Again both produce speeds" in str(problems[0])
    campaign = tmp_path / "camp"
    (campaign / "c" / "0").mkdir(parents=True)
    (campaign / "c" / "0" / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")
    with pytest.raises(ValueError, match=r"\./steps\.py:Speeds and \./steps\.py:Again both"):
        derive_batch(steps, str(campaign), str(tmp_path), ["c/0"], output=lambda _line: None)


@pytest.mark.parametrize("again", ["batch-0", "batch-0/reps-1"])
def test_a_resumed_batch_keeps_the_rows_its_recorded_cells_were_scored_on(tmp_path, again):
    import pyarrow as pa

    from robovast.search.trace import write_trace

    def rows(v, *configs):
        return pa.table({"config_name": list(configs), "run_id": [0] * len(configs),
                         "v": [v] * len(configs)})

    def held(table):
        [path] = (tmp_path / "_search").rglob(f"{table}.parquet")
        got = pq.read_table(path, partitioning=None).to_pylist()
        return sorted((r["config_name"], r["v"]) for r in got)

    write_trace(str(tmp_path), "batch-0", 1, {"a": rows(1.0, "x", "y"), "b": rows(1.0, "x")},
                {"a": "s", "b": "s"})
    write_trace(str(tmp_path), again, 1, {"a": rows(2.0, "x", "y")}, {"a": "s"}, scored={"x"})
    assert held("a") == [("x", 1.0), ("y", 2.0)]
    assert held("b") == [("x", 1.0)], "its step failed this time; the score stands on these"


class _Cut(BaseException):
    """The process going away: nothing after it runs."""


@pytest.mark.parametrize("before, now, held", [
    ([], [2.0], [2.0]), ([1.0], [], [1.0]), ([float("nan")], ["a"], [None, "a"]),
    ([float("nan")], [True], [None, True]), ([1], ["a"], ["1", "a"]), ([True], [2], ["True", "2"]),
    ([[1]], ["a"], ["[1]", "a"]), ([1], [2.5], [1.0, 2.5]),
])
def test_a_resumed_batch_whose_step_gives_other_types_keeps_every_row(tmp_path, before, now, held):
    import pandas as pd
    import pyarrow as pa

    from robovast.search.trace import write_trace

    def rows(config, values):
        return pa.Table.from_pandas(pd.DataFrame(
            [{"config_name": config, "run_id": 0, "v": v} for v in values],
            columns=["config_name", "run_id", "v"]), preserve_index=False)

    write_trace(str(tmp_path), "batch-0", 1, {"a": rows("x", before)}, {"a": "s"})
    write_trace(str(tmp_path), "batch-0", 1, {"a": rows("y", now)}, {"a": "s"}, scored={"x"})
    got = pq.read_table(tmp_path / "_search" / "batch-0" / "a.parquet", partitioning=None)
    assert got.column("v").to_pylist() == held


def test_a_cell_recorded_without_a_trace_gets_no_rows_on_a_resume(tmp_path):
    import pyarrow as pa

    from robovast.search.trace import write_trace

    rows = pa.table({"config_name": ["x", "y"], "run_id": [0, 0], "v": [1.0, 2.0]})
    [path] = write_trace(str(tmp_path), "batch-0", 1, {"a": rows}, {"a": "s"}, scored={"x"})
    assert pq.read_table(path, partitioning=None).column("config_name").to_pylist() == ["y"]


@pytest.mark.parametrize("change", [
    "raise ValueError('gone')", "rows['v'] = rows['v'] + 100",
    "return {'speeds': __import__('pandas').DataFrame([], columns=['config_name', 'run_id'])}"])
def test_a_search_resumed_mid_batch_keeps_what_its_recorded_cell_was_scored_on(tmp_path, change):
    cfg = _cfg(batches=1)

    def controller(steps):
        return CampaignController(
            campaign_id="camp", results_dir=str(tmp_path), runs=2, backend=_Backend(),
            options=RunOptions(), store=CampaignStore(tmp_path / "camp" / STORE_FILENAME),
            campaign_config_dump={"version": 1}, vast_dir=str(tmp_path),
            strategy=build_strategy(cfg), evaluator=Evaluator(cfg, str(tmp_path)),
            compose=_Compose(), per_batch=cfg.per_batch,
            stop_conditions=build_stop_conditions(cfg), postprocessing=[f"./{steps}:Speeds"])

    def kept():
        rows = pq.read_table(tmp_path / "camp" / "_search" / "batch-0" / "speeds.parquet",
                             partitioning=None).to_pylist()
        return {(r["config_name"], r["run_id"]): r["top_speed"] for r in rows}

    (tmp_path / "steps.py").write_text(STEP)
    first = controller("steps.py")
    record, scored = first.store.record_unit, []

    def one_then_cut(*args, **kwargs):
        if scored:
            raise _Cut()
        scored.append(kwargs["config_name"])
        return record(*args, **kwargs)

    first.store.record_unit = one_then_cut
    with pytest.raises(_Cut):
        first.run()
    first.store.close()
    before = {k: v for k, v in kept().items() if k[0] == scored[0]}
    assert len(before) == 2

    line = '        rows = data.table("samples")\n'
    assert line in STEP
    (tmp_path / "changed.py").write_text(STEP.replace(line, f"{line}        {change}\n"))
    controller("changed.py").run()
    after = kept()
    assert {k: v for k, v in after.items() if k[0] == scored[0]} == before
    others = [v for k, v in after.items() if k[0] != scored[0]]
    assert all(v > 100 for v in others), "the cell scored now is scored on the rows of now"


def test_a_batch_cut_while_its_grouping_changed_holds_each_scored_row_once(tmp_path, monkeypatch):
    import pyarrow as pa

    from robovast.search import trace

    rows = pa.table({"config_name": ["x"], "run_id": [0], "v": [1.0]})
    none = rows.slice(0, 0)

    def write(batch, given):
        trace.write_trace(str(tmp_path), batch, 1, {"a": given}, {"a": "s"}, scored={"x"})

    trace.write_trace(str(tmp_path), "batch-0", 1, {"a": rows}, {"a": "s"})
    with monkeypatch.context() as cut:
        def gone(_path):
            raise _Cut()
        cut.setattr(trace.os, "unlink", gone)
        with pytest.raises(_Cut):
            write("batch-0/reps-1", none)
    write("batch-0/reps-2", none)
    write("batch-0/reps-1", none)
    held = [r for p in (tmp_path / "_search").rglob("*.parquet")
            for r in pq.read_table(p, partitioning=None).to_pylist()]
    assert [r["config_name"] for r in held] == ["x"]


def test_a_group_keeps_its_own_scored_rows_beside_another_groups(tmp_path):
    import pyarrow as pa

    from robovast.search.trace import write_trace

    def write(batch, v, scored=()):
        rows = pa.table({"config_name": ["x"], "run_id": [0], "v": [v]})
        return write_trace(str(tmp_path), batch, 1, {"a": rows}, {"a": "s"}, scored=scored)

    write("batch-0/reps-2", 1.0)
    write("batch-0/reps-3", 2.0)
    [path] = write("batch-0/reps-3", 3.0, scored={"x"})
    assert pq.read_table(path, partitioning=None).column("v").to_pylist() == [2.0]
