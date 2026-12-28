# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""An extractor that is not handed what it reads says so, instead of scoring a constant.

The extractor scores the rows the batch's ``postprocessing:`` steps handed over. A step that
failed, or is not configured, hands nothing, and the ordinary thing for code to do with an
empty table is return ``None`` or ``0.0`` -- an objective that is the same value everywhere,
a search with no gradient that reports itself converged.

Two things close it. A cell with nothing to read is refused for every extractor, including
one from outside this repository. And an extractor may declare the tables it needs, which
turns "no row for any run" into a ``NoSampleError`` naming the table.
"""

# Exercises the evaluator against hand-built extractors.
# pylint: disable=import-outside-toplevel

import functools
from pathlib import Path

import pandas as pd
import pytest

from robovast.common.config import SearchConfig
from robovast.search.evaluator import Evaluator
from robovast.search.extractor import Extractor, ExtractResult, NoSampleError
from robovast.search.types import ParamSet


def _cfg(plugin="failure_rate"):
    return SearchConfig(
        strategy="random",
        search_space={"x": {"type": "float", "low": 0, "high": 1}},
        extract={"plugin": plugin},
        objectives=[{"name": "score", "direction": "maximize"}],
        per_batch=1, budget=[{"batches": 1}], seed=1,
    )


def _run(config_dir: Path, run: str):
    run_dir = config_dir / run
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "test.xml").write_text(
        '<testsuite errors="0" failures="0" tests="1"><testcase name="t"/></testsuite>')
    return run_dir


def _rows(config_dir: Path, *run_ids):
    """``{"nav2_behaviors": rows}`` with a row for each of *run_ids*."""
    return {"nav2_behaviors": pd.DataFrame(
        [{"campaign_id": "camp", "config_name": config_dir.name, "run_id": i, "v": 1.0}
         for i in run_ids], columns=["campaign_id", "config_name", "run_id", "v"])}


class _Constant(Extractor):
    """The shape of the defect: a missing table becomes a number, quietly."""

    def extract(self, config_dir: Path, rows) -> ExtractResult:
        held = rows.get("nav2_behaviors")
        return ExtractResult(objectives={"score": float(0 if held is None else len(held))})


class _Declaring(_Constant):
    requires_tables = ("nav2_behaviors",)


def _evaluator(extractor_cls, tmp_path, monkeypatch, plugin="tests:Extractor"):
    monkeypatch.setattr("robovast.search.evaluator.load_ref",
                        lambda ref, group, vast_dir: extractor_cls)
    return Evaluator(_cfg(plugin=plugin), str(tmp_path))


def _evaluate(evaluator, config_dir, rows):
    return evaluator.evaluate(config_dir, ParamSet(id=1, values={"x": 0.5}), rows)


def test_a_cell_with_no_runs_at_all_refuses_a_declared_table(tmp_path, monkeypatch):
    config_dir = tmp_path / "camp" / "c1"
    config_dir.mkdir(parents=True)
    with pytest.raises(NoSampleError, match="nav2_behaviors"):
        _evaluate(_evaluator(_Declaring, tmp_path, monkeypatch), config_dir, {})


def test_a_declared_table_with_no_row_for_any_run_is_a_refusal(tmp_path, monkeypatch):
    config_dir = tmp_path / "camp" / "c1"
    _run(config_dir, "0")
    _run(config_dir, "1")
    with pytest.raises(NoSampleError) as excinfo:
        _evaluate(_evaluator(_Declaring, tmp_path, monkeypatch), config_dir,
                  _rows(config_dir))
    message = str(excinfo.value)
    assert "nav2_behaviors" in message and "postprocessing" in message


def test_the_same_cell_without_the_declaration_scores_a_constant(tmp_path, monkeypatch):
    """What the declaration buys, stated as the behaviour it replaces."""
    config_dir = tmp_path / "camp" / "c1"
    _run(config_dir, "0")
    result = _evaluate(_evaluator(_Constant, tmp_path, monkeypatch), config_dir, {})
    assert result.objectives == {"score": 0.0}


def test_a_declared_table_that_is_handed_over_scores_normally(tmp_path, monkeypatch):
    config_dir = tmp_path / "camp" / "c1"
    _run(config_dir, "0")
    _run(config_dir, "1")
    result = _evaluate(_evaluator(_Declaring, tmp_path, monkeypatch), config_dir,
                       _rows(config_dir, 0, 1))
    assert result.objectives == {"score": 2.0}
    assert result.n_samples == 2


def test_a_declared_table_missing_for_only_some_runs_is_left_to_the_extractor(
        tmp_path, monkeypatch):
    config_dir = tmp_path / "camp" / "c1"
    _run(config_dir, "0")
    _run(config_dir, "1")
    result = _evaluate(_evaluator(_Declaring, tmp_path, monkeypatch), config_dir,
                       _rows(config_dir, 0))
    assert result.objectives == {"score": 1.0}


def test_rows_of_a_run_that_did_not_complete_do_not_count(tmp_path, monkeypatch):
    config_dir = tmp_path / "camp" / "c1"
    _run(config_dir, "0")
    with pytest.raises(NoSampleError):
        _evaluate(_evaluator(_Declaring, tmp_path, monkeypatch), config_dir,
                  _rows(config_dir, 7))


def test_a_bare_string_declaration_is_read_as_one_name_at_runtime(tmp_path, monkeypatch):
    class _Stringly(_Constant):
        requires_tables = "nav2_behaviors"

    config_dir = tmp_path / "camp" / "c1"
    _run(config_dir, "0")
    with pytest.raises(NoSampleError, match="nav2_behaviors"):
        _evaluate(_evaluator(_Stringly, tmp_path, monkeypatch), config_dir, {})


# -- the declaration itself is checked --------------------------------------


def _validate(extractor_cls):
    from robovast.common.config_validation import _requires_tables_problems

    return _requires_tables_problems(extractor_cls, "./e.py:E")


def test_a_well_formed_declaration_raises_no_problem():
    assert _validate(_Declaring) == []
    assert _validate(_Constant) == []


def test_a_string_declaration_is_refused_with_the_tuple_that_was_meant():
    class _Stringly(_Constant):
        requires_tables = "poses"

    problems = _validate(_Stringly)
    assert len(problems) == 1
    assert "poses" in str(problems[0]) and "tuple" in str(problems[0])


def test_a_declaration_that_cannot_be_iterated_is_refused():
    class _Numbered(_Constant):
        requires_tables = 7

    assert len(_validate(_Numbered)) == 1


def test_an_entry_that_is_not_a_table_name_is_refused():
    class _Odd(_Constant):
        requires_tables = ("poses", None, "", "a/b")

    assert len(_validate(_Odd)) == 3


def test_an_extractor_of_the_earlier_form_is_refused_by_name():
    from robovast.common.config_validation import _extract_signature_problems

    class _Files(_Constant):
        requires_run_files = ("nav_metrics.csv",)

    class _NoRows(Extractor):
        def extract(self, config_dir):  # pylint: disable=arguments-differ
            return ExtractResult(objectives={})

    (files,) = _extract_signature_problems(_Files, "./e.py:Files")
    assert "requires_run_files" in str(files) and "requires_tables" in str(files)
    (no_rows,) = _extract_signature_problems(_NoRows, "./e.py:NoRows")
    assert "takes no rows" in str(no_rows)
    assert _extract_signature_problems(_Declaring, "./e.py:Declaring") == []


def test_a_table_no_step_of_the_search_hands_over_is_refused():
    from robovast.common.config_validation import _requires_tables_problems

    (problem,) = _requires_tables_problems(_Declaring, "./e.py:Declaring", {"speeds"})
    assert "nav2_behaviors" in str(problem) and "speeds" in str(problem)
    assert _requires_tables_problems(_Declaring, "./e.py:Declaring", {"nav2_behaviors"}) == []


@pytest.mark.parametrize("body, said", [
    ("outputs = ('t',)", "has no derive()"),
    ("outputs = 'run'\n    def derive(self, data, runs, config_dir): return {}", "single string"),
    ("outputs = 5\n    def derive(self, data, runs, config_dir): return {}", "a tuple"),
    ("outputs = ('t',)\n    def derive(self, data, runs): return {}", "cannot be called"),
    ("outputs = ('t',)\n    def derive(self, data, runs, config_dir, needed): return {}",
     "needs the parameter 'needed'"),
])
def test_a_step_that_cannot_hand_its_rows_over_is_refused_by_validation(tmp_path, body, said):
    from robovast.common.config_validation import _postprocessing_problems

    (tmp_path / "s.py").write_text(
        "from robovast.results_processing.postprocessing_plugins import "
        f"BasePostprocessingPlugin\n\nclass S(BasePostprocessingPlugin):\n    {body}\n")
    (problem,) = _postprocessing_problems(["./s.py:S"], str(tmp_path), "search.postprocessing",
                                          rows_only=True)
    assert said in str(problem)


def test_a_table_a_staged_plugins_step_may_hand_over_is_not_refused(tmp_path):
    from robovast.common.config_plugins import plugin_site_dir
    from robovast.common.config_validation import _plugin_ref_problems

    site = Path(plugin_site_dir(str(tmp_path)))
    dist = site / "stepspkg-0.1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: stepspkg\nVersion: 0.1.0\n")
    (dist / "entry_points.txt").write_text(
        "[robovast.postprocessing_commands]\nstaged_speeds = stepspkg:Speeds\n")
    (tmp_path / "e.py").write_text(
        "from robovast.search.extractor import Extractor, ExtractResult\n\n"
        "class E(Extractor):\n    requires_tables = ('speeds',)\n\n"
        "    def extract(self, config_dir, rows):\n"
        "        return ExtractResult(objectives={'o': 1.0})\n")
    search = {"strategy": "random", "search_space": {"x": {"type": "float", "low": 0, "high": 1}},
              "extract": {"plugin": "./e.py:E"}, "budget": [{"batches": 1}],
              "objectives": [{"name": "o", "direction": "maximize"}]}

    def said(*steps):
        return " ".join(str(p) for p in _plugin_ref_problems(
            {"plugins": ["stepspkg"], "search": {**search, "postprocessing": list(steps)}},
            str(tmp_path)))

    assert "no step of search.postprocessing" not in said("staged_speeds")
    assert "no step of search.postprocessing" in said()


@pytest.mark.parametrize("made", [property, functools.cached_property])
def test_a_declaration_made_with_the_extractor_is_left_to_the_batch(made):
    class _Made(_Constant):
        @made
        def requires_tables(self):
            return ("speeds",)

    assert _validate(_Made) == []


@pytest.mark.parametrize("outputs", ["None", "{}"])
def test_a_step_that_names_no_outputs_is_an_ordinary_one(tmp_path, outputs):
    from robovast.common.config_validation import _postprocessing_problems

    (tmp_path / "s.py").write_text(
        "from robovast.results_processing.postprocessing_plugins import "
        f"BasePostprocessingPlugin\n\nclass S(BasePostprocessingPlugin):\n    outputs = {outputs}\n"
        "    def __call__(self, results_dir, config_dir): return True, ''\n")
    assert _postprocessing_problems(["./s.py:S"], str(tmp_path),
                                    "results_processing.postprocessing") == []
