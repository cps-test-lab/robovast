# Copyright (C) 2026 Frederik Pasch
#
# SPDX-License-Identifier: Apache-2.0

"""Postprocessing plugins load identically from entry points or local files.

Both ``results_processing.postprocessing`` and ``search.postprocessing`` resolve
a command name as either an entry-point name or a ``./path.py:Class`` local file
reference, via the shared resolver.
"""

import textwrap

import pytest

from robovast.results_processing.postprocessing import (derive_batch,
                                                        resolve_postprocessing_plugin)

PLUGIN_SRC = textwrap.dedent("""\
    import pandas as pd
    from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

    class MarkRuns(BasePostprocessingPlugin):
        tables = ()
        outputs = ("marks",)

        def derive(self, data, runs, config_dir, tag="touched"):
            return {"marks": pd.DataFrame([{"config_name": r.config_name, "run_id": r.run_id,
                                            "tag": tag} for r in runs])}
""")


def _write_plugin(d):
    f = d / "myplugin.py"
    f.write_text(PLUGIN_SRC)
    return f


def test_resolve_file_ref_plugin(tmp_path):
    _write_plugin(tmp_path)
    plugin = resolve_postprocessing_plugin("myplugin.py:MarkRuns", str(tmp_path))
    assert plugin.__class__.__name__ == "MarkRuns"


def test_resolve_entry_point_name():
    # A built-in entry-point name resolves to its instance.
    plugin = resolve_postprocessing_plugin("command", config_dir="")
    assert plugin.__class__.__name__ == "Command"


def test_resolve_unknown_raises(tmp_path):
    with pytest.raises(KeyError):
        resolve_postprocessing_plugin("does_not_exist", str(tmp_path))


def test_a_batch_runs_file_ref_steps_and_hands_their_rows_over(tmp_path):
    _write_plugin(tmp_path)
    campaign = tmp_path / "campaign-x"
    for run in range(2):
        rd = campaign / "ca" / str(run)
        rd.mkdir(parents=True)
        (rd / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")

    ok, rows, steps = derive_batch(
        ["myplugin.py:MarkRuns", {"myplugin.py:MarkRuns": {"tag": "v2"}}],
        str(campaign), str(tmp_path), ["ca/0", "ca/1"], output=lambda *_: None)
    assert ok and steps == {"marks": "myplugin.py:MarkRuns"}
    # The last step's rows are the table's; nothing is written into the runs.
    assert rows["marks"].column("tag").to_pylist() == ["v2", "v2"]
    assert rows["marks"].column("campaign_id").to_pylist() == ["campaign-x"] * 2
    assert not list(campaign.rglob("*.csv"))


def test_a_step_that_cannot_be_resolved_fails_the_step_not_the_batch(tmp_path):
    _write_plugin(tmp_path)
    campaign = tmp_path / "campaign-x"
    (campaign / "ca" / "0").mkdir(parents=True)
    (campaign / "ca" / "0" / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")
    said = []
    ok, rows, _steps = derive_batch(["missing.py:Nope", "myplugin.py:MarkRuns"],
                                    str(campaign), str(tmp_path), ["ca/0"], output=said.append)
    assert not ok and "marks" in rows
    assert any("missing.py:Nope" in line and "✗" in line for line in said)


def test_what_a_step_reports_reaches_the_passs_output(tmp_path):
    (tmp_path / "talks.py").write_text(textwrap.dedent("""\
        import pandas as pd
        from robovast.results_processing.postprocessing_plugins import BasePostprocessingPlugin

        class Talks(BasePostprocessingPlugin):
            tables = ()
            outputs = ("said",)

            def derive(self, data, runs, config_dir):
                data.report(f"{len(runs)} run(s) had nothing to measure")
                return {"said": pd.DataFrame(columns=["config_name", "run_id"])}
    """))
    campaign = tmp_path / "campaign-x"
    (campaign / "ca" / "0").mkdir(parents=True)
    (campaign / "ca" / "0" / "test.xml").write_text("<testsuite/>")
    (campaign / "_transient").mkdir()
    (campaign / "_transient" / "job_links.yaml").write_text("{}\n")
    said = []
    ok, _rows, _steps = derive_batch(["talks.py:Talks"], str(campaign), str(tmp_path),
                                     ["ca/0"], output=said.append)
    assert ok and "  talks.py:Talks: 1 run(s) had nothing to measure" in said


        results_dir=str(campaign), config_dir=str(tmp_path), output=lambda *_: None)
    assert ok
    # Both runs got a metrics.csv, last command's tag wins.
    for run in range(2):
        p = campaign / "ca" / str(run) / "metrics.csv"
        assert p.exists() and p.read_text().strip() == "v2"


def test_a_step_that_cannot_be_resolved_reads_no_table_and_raises_nothing(tmp_path):
    from robovast.results_processing.postprocessing import tables_read

    _write_plugin(tmp_path)
    _tables, undeclared = tables_read(["missing.py:Nope", "myplugin.py:MarkRuns"],
                                      str(tmp_path))
    assert "missing.py:Nope" not in undeclared
