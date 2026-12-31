# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A search's batch has the tables its steps read built before they run, and only its own.

Built where the runs ran (the backend's ``table_builder``) or by worker processes -- never in
the controller's thread, where every campaign's controller shares one interpreter -- and what
a batch's build costs per run is the same in the last batch as in the first.
"""

# pylint: disable=protected-access

import builtins
import logging
import os
import textwrap

import pytest

from robovast.common.config import SearchConfig
from robovast.common.store import STORE_FILENAME, CampaignStore
from robovast.execution.backends import CampaignStopped, ExecutionBackend, RunOptions
from robovast.execution.control_server import ControllerState, Phase
from robovast.execution.controller import CampaignController
from robovast.results_processing.campaign_tables import build_batch_tables
from robovast.search.evaluator import Evaluator
from robovast.search.stopping import build_stop_conditions
from robovast.search.strategy import build_strategy
from robovast_decode.build import build, unsettled
from robovast_decode.tables import clear_catalog, read_manifest
from tests.robovast_decode.test_catalog_cost import _Counting, is_catalog

PLUGIN = textwrap.dedent('''\
    from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

    class Reads(BasePostprocessingPlugin):
        tables = ("metrics",)
        outputs = ("read",)

        def derive(self, data, runs, config_dir):
            return {"read": data.table("metrics")[["config_name", "run_id", "value"]]}
    ''')


def _cfg(batches=3, per_batch=2):
    return SearchConfig(
        strategy="random", search_space={"x": {"type": "float", "low": 0, "high": 1}},
        extract={"plugin": "failure_rate"},
        objectives=[{"name": "failure_rate", "direction": "maximize"}],
        per_batch=per_batch, budget=[{"batches": batches}], seed=1)


class _Compose:
    def compose(self, param_sets, output_dir):
        name_by_id = {ps.id: f"c{ps.id}" for ps in param_sets}
        return ({"execution": {"containers": {"scenario": {"image": "img"}}, "runs": 1},
                 "configs": [{"name": n} for n in name_by_id.values()]}, name_by_id)


class _Backend(ExecutionBackend):
    """Runs that leave a verdict and one authored table; a builder that records what it was
    asked to build and builds it, as Jobs would."""

    def __init__(self, with_builder=True, on_build=None):
        self.calls = []
        self.with_builder = with_builder
        self.on_build = on_build

    def run_batch(self, campaign_data, *, campaign_root, batch_tag, runs, options):
        for cfg in campaign_data["configs"]:
            for run in range(runs):
                run_dir = os.path.join(campaign_root, cfg["name"], str(run))
                os.makedirs(run_dir, exist_ok=True)
                with open(os.path.join(run_dir, "test.xml"), "w", encoding="utf-8") as fh:
                    fh.write('<testsuite errors="0" failures="0" tests="1">'
                             '<testcase name="t" time="1.0"/></testsuite>')
                with open(os.path.join(run_dir, "metrics.csv"), "w", encoding="utf-8") as fh:
                    fh.write(f"value\n{run}\n")

    def table_builder(self, campaign_root, should_stop=None):
        if not self.with_builder:
            return None

        def builder(tables, runs=None):
            self.calls.append((tables, sorted(runs)))
            if self.on_build:
                self.on_build()
            build(campaign_root, tables=tables, runs=runs)
            return runs
        return builder


def _controller(tmp_path, backend, state=None, batches=3):
    cfg = _cfg(batches=batches)
    (tmp_path / "plug.py").write_text(PLUGIN)
    store = CampaignStore(tmp_path / "camp" / STORE_FILENAME)
    controller = CampaignController(
        campaign_id="camp", results_dir=str(tmp_path), runs=2, backend=backend,
        options=RunOptions(), store=store, campaign_config_dump={"version": 1},
        vast_dir=str(tmp_path), strategy=build_strategy(cfg),
        evaluator=Evaluator(cfg, str(tmp_path)), compose=_Compose(),
        per_batch=cfg.per_batch, stop_conditions=build_stop_conditions(cfg),
        postprocessing=["./plug.py:Reads"], state=state)
    return controller


def test_each_batch_builds_the_tables_its_steps_read_for_its_own_runs(tmp_path):
    backend = _Backend()
    _controller(tmp_path, backend).run()
    assert len(backend.calls) == 3
    assert all(tables == ["metrics"] for tables, _runs in backend.calls)
    batches = [set(runs) for _tables, runs in backend.calls]
    assert all(len(runs) == 4 for runs in batches), "two configurations of two runs each"
    assert not set.intersection(*batches), "no batch builds another batch's runs"
    built = read_manifest(str(tmp_path / "camp"))["tables"]["metrics"]["runs"]
    assert set(built) == set.union(*batches)


def test_a_batch_resumed_mid_way_builds_what_is_missing_and_no_more(tmp_path):
    backend = _Backend()
    _Backend().run_batch({"configs": [{"name": "a"}, {"name": "b"}]},
                         campaign_root=str(tmp_path), batch_tag="b", runs=2, options=None)
    builder = backend.table_builder(str(tmp_path))
    build(str(tmp_path), tables=["metrics"], runs=["a/0", "a/1"])
    keys = ["a/0", "a/1", "b/0", "b/1"]
    assert build_batch_tables(str(tmp_path), keys, ["metrics"], table_builder=builder) == [
        "b/0", "b/1"]
    assert build_batch_tables(str(tmp_path), keys, ["metrics"], table_builder=builder) == []
    assert backend.calls == [(["metrics"], ["b/0", "b/1"])]


def test_without_a_builder_the_batch_is_built_by_worker_processes(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a batch's tables were decoded in the calling process")

    monkeypatch.setattr("robovast_data.engine.build", refuse)
    _Backend().run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                         batch_tag="b", runs=1, options=None)
    assert build_batch_tables(str(tmp_path), ["a/0"], ["metrics"]) == ["a/0"]
    entry = read_manifest(str(tmp_path), keys=["a/0"])["tables"]["metrics"]["runs"]["a/0"]
    assert entry["rows"] == 1 and entry["complete"]


def test_a_stop_during_the_build_stops_the_batch_before_its_steps_run(tmp_path, monkeypatch):
    state = ControllerState()
    state.set_phase(Phase.RUNNING)
    backend = _Backend(on_build=state.request_stop)
    controller = _controller(tmp_path, backend, state=state, batches=1)
    ran = []
    monkeypatch.setattr(controller, "_run_postprocessing", lambda tag="": ran.append(tag))
    with pytest.raises(CampaignStopped, match="during the table build of batch"):
        controller.run()
    assert len(backend.calls) == 1 and not ran


class _Failing(_Backend):
    """A builder that raises, as the cluster's does when a Job fails or when it is stopped."""

    def __init__(self, on_build=None):
        super().__init__()
        self.on_build = on_build

    def table_builder(self, campaign_root, should_stop=None):
        def builder(tables, runs=None):
            self.calls.append((tables, sorted(runs)))
            if self.on_build:
                self.on_build()
            if should_stop is not None and should_stop():
                raise RuntimeError("tables: stopped")
            raise RuntimeError("tables: a Job failed")
        return builder


def _count_worker_builds(monkeypatch):
    from robovast.results_processing import campaign_tables
    built = []
    real = campaign_tables.Engine.build
    monkeypatch.setattr(campaign_tables.Engine, "build",
                        lambda self, *a, **k: (built.append(1), real(self, *a, **k))[1])
    return built


def test_a_stop_that_ends_the_builder_builds_nothing_after_it(tmp_path, monkeypatch):
    state = ControllerState()
    state.set_phase(Phase.RUNNING)
    backend = _Failing(on_build=state.request_stop)
    controller = _controller(tmp_path, backend, state=state, batches=1)
    ran = []
    monkeypatch.setattr(controller, "_run_postprocessing", lambda tag="": ran.append(tag))
    built = _count_worker_builds(monkeypatch)
    with pytest.raises(CampaignStopped, match="during the table build of batch"):
        controller.run()
    assert len(backend.calls) == 1 and not ran
    assert not built, "the batch was built by worker processes after the stop"


@pytest.fixture(name="pauses", autouse=True)
def _pauses(monkeypatch):
    """The pauses between cluster attempts, recorded rather than waited."""
    from robovast.results_processing import campaign_tables

    waited = []
    monkeypatch.setattr(campaign_tables, "_pause",
                        lambda seconds, should_stop: waited.append(seconds) or False)
    return waited


def test_a_failing_builder_fails_the_batch_by_name_and_builds_nothing_here(tmp_path,
                                                                          monkeypatch, pauses):
    """Building the batch in the controller's process instead would put the decoding back
    where the builder exists to keep it off."""
    from robovast.results_processing.campaign_tables import TableBuildFailed

    backend = _Failing()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=1, options=None)
    built = _count_worker_builds(monkeypatch)
    with pytest.raises(TableBuildFailed, match="in 3 attempts, 1 run"):
        build_batch_tables(str(tmp_path), ["a/0"], ["metrics"],
                           table_builder=backend.table_builder(str(tmp_path)),
                           should_stop=lambda: False, output=lambda _line: None)
    assert len(backend.calls) == 3, "asked a bounded number of times"
    assert pauses == [30.0, 60.0], "a pause that grows between the attempts"
    assert not built


def test_a_stop_during_the_pause_ends_the_build_without_another_attempt(tmp_path,
                                                                       monkeypatch):
    from robovast.results_processing import campaign_tables

    backend = _Failing()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=1, options=None)
    stopped = []
    monkeypatch.setattr(campaign_tables, "_pause",
                        lambda seconds, should_stop: stopped.append(seconds) or True)
    assert build_batch_tables(str(tmp_path), ["a/0"], ["metrics"],
                              table_builder=backend.table_builder(str(tmp_path)),
                              should_stop=lambda: bool(stopped),
                              output=lambda _line: None) == []
    assert len(backend.calls) == 1


def test_the_pause_waits_and_a_stop_ends_it_early(monkeypatch):
    import time

    monkeypatch.undo()                          # the real pause, not the recorded one
    from robovast.results_processing.campaign_tables import _pause

    start = time.monotonic()
    assert _pause(0.3, lambda: False) is False and time.monotonic() - start >= 0.3
    start = time.monotonic()
    assert _pause(30, lambda: True) is True and time.monotonic() - start < 1


def test_a_builder_that_fails_and_then_succeeds_is_asked_only_for_what_is_missing(tmp_path):
    backend = _Backend()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=2, options=None)
    asked = []

    def flaky(tables, runs=None):
        asked.append(sorted(runs))
        if len(asked) == 1:
            build(str(tmp_path), tables=tables, runs=["a/0"])    # one part delivered
            raise RuntimeError("a Job failed")
        build(str(tmp_path), tables=tables, runs=runs)

    assert build_batch_tables(str(tmp_path), ["a/0", "a/1"], ["metrics"], table_builder=flaky,
                              output=lambda _line: None) == ["a/0", "a/1"]
    assert asked == [["a/0", "a/1"], ["a/1"]]


def test_the_runs_returned_are_those_whose_tables_were_settled(tmp_path):
    backend = _Backend()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=2, options=None)

    def half(tables, runs=None):
        build(str(tmp_path), tables=tables, runs=runs[:1])

    assert build_batch_tables(str(tmp_path), ["a/0", "a/1"], ["metrics"], table_builder=half,
                              output=lambda _line: None) == ["a/0"]


def test_a_build_that_settled_not_every_run_names_those_it_left(tmp_path, caplog):
    """A builder that succeeds and leaves runs without their tables has them named in the log,
    rather than left for the steps to build unremarked as they read."""
    backend = _Backend()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=2, options=None)

    def half(tables, runs=None):
        build(str(tmp_path), tables=tables, runs=runs[:1])

    lines = []
    with caplog.at_level(logging.WARNING):
        build_batch_tables(str(tmp_path), ["a/0", "a/1"], ["metrics"], table_builder=half,
                           output=lines.append)
    assert any("1 run(s) still lack" in r.getMessage() and "a/1" in r.getMessage()
               for r in caplog.records)
    assert any("a/1" in line for line in lines)


def test_worker_processes_start_no_run_after_a_stop(tmp_path):
    from robovast_data import Engine, Scope

    _Backend().run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                         batch_tag="b", runs=4, options=None)
    calls = []

    def stopped():
        calls.append(1)
        return True

    Engine([Scope(str(tmp_path), "a", i) for i in range(4)], workers=2, in_process=0,
           should_stop=stopped).build(["metrics"], compact=False)
    built = read_manifest(str(tmp_path))["tables"].get("metrics", {}).get("runs", {})
    assert calls and not built, "a stop asked before the build starts no run"


def test_a_batch_whose_stop_came_before_its_build_starts_no_run(tmp_path):
    _Backend().run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                         batch_tag="b", runs=2, options=None)
    asked = []

    def table_builder(tables, runs=None):
        asked.append(runs)

    lines = []
    for builder in (table_builder, None):
        assert build_batch_tables(str(tmp_path), ["a/0", "a/1"], ["metrics"],
                                  table_builder=builder, should_stop=lambda: True,
                                  output=lines.append) == []
    assert not asked
    assert read_manifest(str(tmp_path))["tables"].get("metrics", {}).get("runs", {}) == {}
    assert lines == ["The batch's table build stopped before it started"] * 2


def test_a_worker_that_dies_names_the_runs_it_was_building(tmp_path, monkeypatch):
    from concurrent.futures.process import BrokenProcessPool

    from robovast_data import Engine, Scope
    from robovast_data import engine as engine_module

    _Backend().run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                         batch_tag="b", runs=2, options=None)
    monkeypatch.setattr(engine_module, "_build_one", _dies)
    with pytest.raises(BrokenProcessPool, match="a/0"):
        Engine([Scope(str(tmp_path), "a", i) for i in range(2)], workers=2,
               in_process=0).build(["metrics"], compact=False)


def test_a_step_that_reads_no_table_has_nothing_built_and_nothing_said(tmp_path):
    lines = []
    assert build_batch_tables(str(tmp_path), ["a/0"], [], output=lines.append) == []
    assert lines == []


def test_a_batch_build_costs_the_same_per_run_in_the_last_batch_as_in_the_first(
        tmp_path, monkeypatch):
    backend = _Backend()
    controller = _controller(tmp_path, backend, batches=4)
    cache = str(tmp_path / "camp" / ".cache")
    per_batch = []
    real_build = CampaignController._build_batch_tables
    real_open = builtins.open

    def measured(self, tag, config_names):
        tally = {"read": 0, "written": 0}

        def counting_open(file, *args, **kwargs):
            fh = real_open(file, *args, **kwargs)
            if isinstance(file, (str, bytes, os.PathLike)) and is_catalog(file, cache):
                return _Counting(fh, tally)
            return fh

        with monkeypatch.context() as patch:
            patch.setattr(builtins, "open", counting_open)
            real_build(self, tag, config_names)
        per_batch.append(tally["read"] + tally["written"])

    monkeypatch.setattr(CampaignController, "_build_batch_tables", measured)
    controller.run()
    assert len(per_batch) == 4
    first, last = per_batch[0], per_batch[-1]
    assert last <= first * 1.10 + 64, (
        f"a batch's build moved {last} catalog bytes in the last batch and {first} in the first")


def test_a_run_that_cannot_give_a_derived_table_is_asked_for_it_once(tmp_path, monkeypatch):
    """A run with no poses has no ground truth, and says why: that answer is final, so the
    run is not sent to the builder again at the next batch, nor built again when read."""
    backend = _Backend()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=1, options=None)
    builder = backend.table_builder(str(tmp_path))
    for _ in range(2):
        build_batch_tables(str(tmp_path), ["a/0"], ["ground_truth_poses"],
                           table_builder=builder, output=lambda _line: None)
    assert backend.calls == [(["ground_truth_poses"], ["a/0"])]
    entry = read_manifest(str(tmp_path), keys=["a/0"])["tables"]["ground_truth_poses"][
        "runs"]["a/0"]
    assert entry["complete"] and entry["reason"]

    from robovast_data import Engine, Scope

    def refuse(*_args, **_kwargs):
        raise AssertionError("the run's ground truth was built again on a read")

    monkeypatch.setattr("robovast_data.engine.build", refuse)
    problems = Engine([Scope(str(tmp_path), "a", 0)], workers=1).ensure(["ground_truth_poses"])
    assert [p.table for p in problems] == ["ground_truth_poses"]


def test_a_worker_process_that_dies_fails_the_batch_by_name(tmp_path, monkeypatch):
    from concurrent.futures.process import BrokenProcessPool

    from robovast.results_processing import campaign_tables
    from robovast.results_processing.campaign_tables import TableBuildFailed

    _Backend().run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                         batch_tag="b", runs=1, options=None)

    def died(self, *args, **kwargs):
        raise BrokenProcessPool("a worker was killed")

    monkeypatch.setattr(campaign_tables.Engine, "build", died)
    with pytest.raises(TableBuildFailed, match="a worker process building the batch's tables died"):
        build_batch_tables(str(tmp_path), ["a/0"], ["metrics"], output=lambda _line: None)


STEPS = textwrap.dedent('''\
    import os

    from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

    class Writes(BasePostprocessingPlugin):
        tables = ("metrics",)
        outputs = ("derived",)

        def derive(self, data, runs, config_dir):
            return {"derived": data.table("metrics")[["config_name", "run_id", "value"]]}

    class Counts(BasePostprocessingPlugin):
        tables = DECLARED
        outputs = ("counted",)

        def derive(self, data, runs, config_dir):
            rows = data.table("derived")
            with open(os.path.join(config_dir, "seen.txt"), "a", encoding="utf-8") as fh:
                fh.write(f"{len(rows)} ")
            return {"counted": rows}
    ''')


@pytest.mark.parametrize("builder", [True, False])
@pytest.mark.parametrize("declared", ['("derived",)', "None"])
def test_a_step_reads_every_run_of_a_table_an_earlier_step_hands_over(tmp_path, builder,
                                                                      declared):
    """Built before the steps, the table is one no run has: the earlier step's rows are read."""
    backend = _Backend(with_builder=builder)
    controller = _controller(tmp_path, backend, batches=2)
    (tmp_path / "steps.py").write_text(STEPS.replace("DECLARED", declared))
    controller.postprocessing = ["./steps.py:Writes", "./steps.py:Counts"]
    controller.run()
    assert (tmp_path / "seen.txt").read_text().split() == ["4", "4"], "each batch's own runs"


@pytest.mark.parametrize("builder", [True, False])
def test_a_table_some_runs_got_a_file_of_after_the_build_is_read_for_all(tmp_path, builder):
    from robovast_data import Engine, Scope

    backend = _Backend(with_builder=builder)
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=3, options=None)
    keys = ["a/0", "a/1", "a/2"]
    (tmp_path / "a" / "0" / "derived.csv").write_text("value\n1\n")
    build_batch_tables(str(tmp_path), keys, None,
                       table_builder=backend.table_builder(str(tmp_path)),
                       output=lambda _line: None)
    for key in keys[1:]:
        (tmp_path / key / "derived.csv").write_text("value\n1\n")
    CampaignStore(tmp_path / STORE_FILENAME)
    engine = Engine([Scope(str(tmp_path))], workers=1)
    rows = engine.arrow("SELECT config_name, run_id FROM derived ORDER BY ALL").to_pylist()
    assert [f"{row['config_name']}/{row['run_id']}" for row in rows] == keys
    assert unsettled(str(tmp_path), keys, ["derived"]) == []


def test_an_empty_file_a_step_leaves_is_looked_at_once(tmp_path):
    _Backend().run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                         batch_tag="b", runs=1, options=None)
    build(str(tmp_path), tables=["derived"], runs=["a/0"])
    (tmp_path / "a" / "0" / "derived.csv").write_text("")
    assert unsettled(str(tmp_path), ["a/0"], ["derived"]) == ["a/0"]
    build(str(tmp_path), tables=["derived"], runs=["a/0"])
    assert unsettled(str(tmp_path), ["a/0"], ["derived"]) == []


def test_a_batch_whose_step_does_not_say_builds_every_table_and_names_the_step(tmp_path, caplog):
    backend = _Backend()
    controller = _controller(tmp_path, backend, batches=1)
    (tmp_path / "plug.py").write_text(PLUGIN.replace('("metrics",)', "None"))
    with caplog.at_level(logging.INFO):
        controller.run()
    [(tables, runs)] = backend.calls
    assert tables is None and len(runs) == 4
    assert any("plug.py:Reads" in record.getMessage() for record in caplog.records)


def test_the_tables_a_step_reads_can_follow_its_parameters(tmp_path):
    from robovast.results_processing.postprocessing import tables_read

    (tmp_path / "plug.py").write_text(PLUGIN.replace(
        'tables = ("metrics",)',
        "def tables_for(self, params):\n        return [params['table']]"))
    assert tables_read([{"./plug.py:Reads": {"table": "poses"}}], str(tmp_path)) == (["poses"], [])


@pytest.mark.parametrize("when", ["attempt", "pause"])
def test_a_clear_between_two_attempts_has_every_run_asked_for_again(tmp_path, monkeypatch, when):
    from robovast.results_processing import campaign_tables

    backend = _Backend()
    backend.run_batch({"configs": [{"name": "a"}]}, campaign_root=str(tmp_path),
                      batch_tag="b", runs=3, options=None)
    keys, asked = ["a/0", "a/1", "a/2"], []

    def flaky(tables, runs=None):
        asked.append(sorted(runs))
        if len(asked) == 1:
            build(str(tmp_path), tables=tables, runs=["a/0"])
        elif len(asked) == 2 and when == "attempt":
            clear_catalog(str(tmp_path))
        if len(asked) < 3:
            raise RuntimeError("a Job failed")
        build(str(tmp_path), tables=tables, runs=runs)

    def pause(*_args):
        if len(asked) == 2 and when == "pause":
            clear_catalog(str(tmp_path))
        return False

    monkeypatch.setattr(campaign_tables, "_pause", pause)
    assert build_batch_tables(str(tmp_path), keys, ["metrics"], table_builder=flaky,
                              output=lambda _line: None) == keys
    assert asked == [keys, ["a/1", "a/2"], keys]


def _dies(*_args):
    os._exit(1)  # pylint: disable=protected-access
