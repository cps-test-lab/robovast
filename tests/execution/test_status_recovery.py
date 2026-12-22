# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Phase B: one canonical Status-from-disk reconstruction + no terminal-vocab drift."""

from pathlib import Path

from robovast.common.campaign_data import write_execution_outcome, write_import_marker
from robovast.execution.control_server import TERMINAL_PHASES, Phase, Status, is_terminal
from robovast.execution.status_recovery import reconstruct_status_from_disk


def test_missing_dir_is_unknown(tmp_path):
    st = reconstruct_status_from_disk(tmp_path / "camp-does-not-exist")
    assert st.phase == Phase.UNKNOWN


def test_outcome_json_wins(tmp_path):
    """The durable terminal record is preferred over any derived 'finished'."""
    campaign = tmp_path / "camp-2026-01-01-000000"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.FAILED, campaign_id=campaign.name,
                         error="boom"))
    st = reconstruct_status_from_disk(campaign)
    assert st.phase == Phase.FAILED
    assert st.error == "boom"


def test_stopped_outcome_survives_reconstruction(tmp_path):
    """A cooperatively-stopped campaign reconstructs as 'stopped', not 'finished'."""
    campaign = tmp_path / "camp-2026-01-01-000001"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.STOPPED, campaign_id=campaign.name))
    assert reconstruct_status_from_disk(campaign).phase == Phase.STOPPED


def test_incomplete_artifacts_without_outcome_are_crashed(tmp_path):
    """No durable record and missing verdicts: the campaign did not finish.

    Deriving ``finished`` regardless mislabels what a campaign looks like after its
    service is restarted out from under it — jobs still running, most runs without a
    verdict yet. Reported as finished, a reader (and a waiter) stops looking.
    """
    campaign = tmp_path / "camp-2026-01-01-000002"
    campaign.mkdir()
    st = reconstruct_status_from_disk(campaign, expected_total=5)
    assert st.phase == Phase.CRASHED
    assert st.runs.total == 5  # expected_total surfaced when no artifacts counted
    # Nothing on disk delivered a verdict, so nothing may be reported as passing:
    # the five runs are resultless, not silently complete.
    assert (st.runs.completed, st.runs.failed, st.runs.no_result) == (0, 0, 5)


def test_complete_artifacts_without_outcome_are_finished(tmp_path):
    """A full set of verdicts *is* evidence of an ending, so it still derives one.

    This is the campaign that predates the durable record, or whose record was never
    uploaded — it plainly ran to completion, and must not be relabelled crashed.
    """
    campaign = tmp_path / "camp-2026-01-01-000005"
    campaign.mkdir()
    _store_with_runs(campaign, {"passed": 3, "failed": 1})
    st = reconstruct_status_from_disk(campaign)
    assert st.phase == Phase.FINISHED
    assert (st.runs.completed, st.runs.failed, st.runs.no_result) == (4, 1, 0)


def test_a_non_terminal_record_is_crashed(tmp_path):
    """The finish tail journals a record *before* the worker that owns the ending ends
    the campaign. Reconstruction only runs when nothing is driving the
    campaign, so such a record means the driver died mid-flight — reporting its phase
    verbatim would block every waiter on a campaign nobody will advance."""
    campaign = tmp_path / "camp-2026-01-01-000006"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.FINISHING, campaign_id=campaign.name))
    assert reconstruct_status_from_disk(campaign).phase == Phase.CRASHED


# -- the run tally comes from the run table, not from the journal --------------

def _store_with_runs(campaign: Path, statuses: dict[str, int]) -> None:
    """Write a minimal ``campaign.db`` whose ``run`` rows carry *statuses*.

    Only the columns :func:`read_run_counts` reads are needed — it aggregates
    ``run.status`` alone — so this stays independent of the full store schema.
    """
    import sqlite3
    with sqlite3.connect(campaign / "campaign.db") as conn:
        conn.execute("CREATE TABLE run (id INTEGER PRIMARY KEY, status TEXT)")
        conn.executemany("INSERT INTO run (status) VALUES (?)",
                         [(s,) for s, n in statuses.items() for _ in range(n)])


def test_run_table_supersedes_a_stale_outcome_tally(tmp_path):
    """A journal claiming no failures cannot outvote the runs that failed.

    The regression: an ``outcome.json`` written before the controller tallied failing
    trials reports ``failed: 0`` for a campaign whose trials failed, and every reader
    of the status then presents it as clean.
    """
    campaign = tmp_path / "camp-2026-01-01-000003"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.FINISHED, campaign_id=campaign.name,
                         runs={"completed": 80, "total": 80, "failed": 0}))
    _store_with_runs(campaign, {"passed": 31, "failed": 47, "error": 2})
    st = reconstruct_status_from_disk(campaign)
    assert st.phase == Phase.FINISHED          # the journal still owns the phase
    # ...and an errored run is a failure like any other, as CampaignSummary tallies it.
    assert (st.runs.completed, st.runs.total) == (80, 80)
    assert (st.runs.failed, st.runs.no_result) == (49, 0)


def test_run_table_fills_a_derived_tally(tmp_path):
    """No journal at all: the run table still decides passed vs failed."""
    campaign = tmp_path / "camp-2026-01-01-000004"
    campaign.mkdir()
    _store_with_runs(campaign, {"passed": 1, "failed": 1})
    st = reconstruct_status_from_disk(campaign)
    assert st.phase == Phase.FINISHED
    assert (st.runs.completed, st.runs.total, st.runs.failed) == (2, 2, 1)


def test_search_tally_grows_past_the_last_batch(tmp_path):
    """A search journal counts its last batch; the run table counts every one.

    ``total`` has to follow the larger of the two, or the recovered status reports
    more completed runs than it claims to have expected.
    """
    campaign = tmp_path / "camp-2026-01-01-000005"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.FINISHED, campaign_id=campaign.name, mode="search",
                         runs={"completed": 16, "total": 16, "failed": 0}))
    _store_with_runs(campaign, {"passed": 60, "failed": 20})
    st = reconstruct_status_from_disk(campaign)
    assert (st.runs.completed, st.runs.total, st.runs.failed) == (80, 80, 20)


def test_empty_run_table_leaves_the_journal_alone(tmp_path):
    """A store with no run rows says nothing, so the journal's tally stands."""
    campaign = tmp_path / "camp-2026-01-01-000006"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.FINISHED, campaign_id=campaign.name,
                         runs={"completed": 4, "total": 4, "failed": 1}))
    _store_with_runs(campaign, {})
    st = reconstruct_status_from_disk(campaign)
    assert (st.runs.completed, st.runs.total, st.runs.failed) == (4, 4, 1)


# -- terminal vocabulary must not drift: 'stopped' stays terminal -------------

def test_stopped_is_terminal():
    assert "stopped" in {str(p) for p in TERMINAL_PHASES}
    assert is_terminal("stopped")


def _marker(campaign: Path) -> None:
    """Write the provenance record postprocessing leaves behind, with real entries."""
    from robovast.common.campaign_data import POSTPROCESSING_RECORD

    path = campaign / POSTPROCESSING_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("generated_by: robovast\nentries:\n- output: cfg/0/out.csv\n"
                    "  sources: [cfg/0/rosbag2]\n  plugin: p\n")


def test_a_successful_rerun_clears_the_error_that_was_suppressing_the_flag(tmp_path):
    """A campaign whose postprocessing failed once and then succeeded must report its
    derived data.

    The reconstruction refuses to promote ``postprocessed`` over a recorded
    ``postprocessing_error`` -- deliberately, so a half-built database cannot hide a
    failure behind "results are ready". But the error it reads is the one this very call
    clears, so the promotion was decided on a fact that no longer held: the campaign
    reported `postprocessed: False` with no error to explain it, while its rows sat in the
    index.
    """
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-1"
    campaign.mkdir()
    write_execution_outcome(campaign, Status(phase=Phase.FINISHED, campaign_id="camp-1",
                                             postprocessing_error="an earlier attempt died"))
    _marker(campaign)

    status = record_step_outcome(campaign, postprocessing=(True, "done"))

    assert status.postprocessing_error is None
    assert status.postprocessed is True, "the derived data is there and the error is gone"
    # And durably, because that file is what every later reader reconstructs from.
    assert reconstruct_status_from_disk(campaign).postprocessed is True


def test_a_failure_with_nothing_derived_stays_unpostprocessed(tmp_path):
    """The other direction, which the re-ask must not weaken: a run that failed having
    derived nothing has no provenance record, so the flag stays False and the error says
    why. Only the record promotes it."""
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-1"
    campaign.mkdir()
    write_execution_outcome(campaign, Status(phase=Phase.FINISHED, campaign_id="camp-1"))

    status = record_step_outcome(campaign, postprocessing=(False, "it died again"))

    assert status.postprocessing_error == "it died again"
    assert status.postprocessed is False


def test_a_failure_after_an_earlier_success_keeps_the_data_it_has(tmp_path):
    """Derived data that exists is reported as existing, even when the latest attempt
    failed: the two facts are separate and a reader needs both. Saying "no results" over a
    campaign whose rows are in the index would send them to re-derive what is there.
    """
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-1"
    campaign.mkdir()
    write_execution_outcome(campaign, Status(phase=Phase.FINISHED, campaign_id="camp-1"))
    _marker(campaign)          # an earlier postprocess got this far

    status = record_step_outcome(campaign, postprocessing=(False, "the latest one died"))

    assert status.postprocessing_error == "the latest one died"
    assert status.postprocessed is True


def test_an_unestablished_outcome_leaves_the_record_alone(tmp_path):
    """``ok is None`` is an unanswered question, and a record answers only what it knows.

    The backend returns it when the driver can no longer read the Job that is doing
    the work -- so the conversion may well be finishing. Writing the reason onto
    ``postprocessing_error`` would turn "I stopped looking" into "it failed", and mark a
    campaign whose derived data is complete as carrying none.
    """
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-1"
    campaign.mkdir()
    write_execution_outcome(campaign, Status(phase=Phase.FINISHED, campaign_id="camp-1"))
    _marker(campaign)          # a postprocess did derive this campaign's data

    status = record_step_outcome(campaign, postprocessing=(None, "the Job went unread"))

    assert status.postprocessing_error is None
    assert status.postprocessed is True
    # And durably: this file is what every later reader reconstructs from.
    recovered = reconstruct_status_from_disk(campaign)
    assert recovered.postprocessing_error is None
    assert recovered.postprocessed is True


def test_an_unestablished_outcome_does_not_erase_an_earlier_failure(tmp_path):
    """The other direction of the same rule: unknown overwrites nothing at all, so a real
    failure already on the record stays readable until something can read the Job again."""
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-1"
    campaign.mkdir()
    write_execution_outcome(campaign, Status(phase=Phase.FINISHED, campaign_id="camp-1",
                                             postprocessing_error="an attempt died"))

    status = record_step_outcome(campaign, postprocessing=(None, "the Job went unread"))

    assert status.postprocessing_error == "an attempt died"


def test_a_re_trigger_does_not_rewrite_how_the_campaign_ended(tmp_path):
    """Sharing a stopped campaign must not make it read as a completed one.

    ``record_step_outcome`` reconstructs, edits one step's field and writes back, so it
    passes over ``phase`` on the way. Normalising that to ``finished`` unconditionally
    falsifies the only record that the campaign did not run to completion -- durably, and
    published back to the object store with the rest of ``_execution``. Stopping a sweep and
    then uploading what it produced is ordinary.
    """
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-2026-01-01-000002"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.STOPPED, campaign_id=campaign.name,
                         error="stopped by user"))

    written = record_step_outcome(campaign, share=(True, "upload-to-share complete"))

    assert written.phase == Phase.STOPPED
    assert written.share_error is None
    reread = reconstruct_status_from_disk(campaign)
    assert reread.phase == Phase.STOPPED, "the rewrite would outlive the process"
    assert reread.error == "stopped by user"


def test_a_re_trigger_reports_a_crashed_campaign_as_crashed(tmp_path):
    """The other half of the same rule, on the phase nothing wrote deliberately.

    A campaign with no durable record reconstructs as ``crashed`` -- terminal, so there
    is never a non-terminal phase here for a re-trigger to "normalise". Postprocessing
    the wreckage to see what it left is a normal move, and it must not turn the wreck
    into a completed run.
    """
    from robovast.execution.status_recovery import record_step_outcome

    campaign = tmp_path / "camp-2026-01-01-000003"
    campaign.mkdir()
    assert reconstruct_status_from_disk(campaign).phase == Phase.CRASHED

    written = record_step_outcome(campaign, postprocessing=(True, "done"))

    assert written.phase == Phase.CRASHED
    assert is_terminal(written.phase)
    assert reconstruct_status_from_disk(campaign).phase == Phase.CRASHED


def test_an_interrupted_import_is_failed_whatever_the_archived_outcome_says(tmp_path):
    """An archive carries the archived campaign's own finished ``outcome.json``, and it lands
    before the runs do. A tree the importing process died in reconstructs from the marker
    the import left, not from that record: failed, naming the interruption."""
    campaign = tmp_path / "camp-2026-01-01-000002"
    campaign.mkdir()
    write_execution_outcome(
        campaign, Status(phase=Phase.FINISHED, campaign_id=campaign.name))
    write_import_marker(campaign)
    st = reconstruct_status_from_disk(campaign)
    assert st.phase == Phase.FAILED
    assert "interrupted" in st.error and campaign.name in st.error


# -- a search ends when its record says so, not when its runs so far are done ---

def _search_store(campaign: Path, *, stop_kind) -> None:
    """A search's ``campaign`` row, ended by *stop_kind* or (``None``) still running."""
    import sqlite3
    _store_with_runs(campaign, {"passed": 8})
    with sqlite3.connect(campaign / "campaign.db") as conn:
        conn.execute("CREATE TABLE campaign (id INTEGER PRIMARY KEY, mode TEXT, "
                     "stop_kind TEXT, stop_reason TEXT)")
        conn.execute("INSERT INTO campaign (mode, stop_kind) VALUES ('search', ?)",
                     (stop_kind,))


def test_a_search_whose_record_names_no_ending_is_crashed(tmp_path):
    """Every run it launched has a verdict, and the next batch was never asked for.

    Between two batches that is what a search looks like when its driver goes away: the
    complete set of verdicts is evidence only that the last batch ended. Read as
    ``finished``, the search is written up as over and no restart picks it up again.
    """
    campaign = tmp_path / "camp-2026-01-01-000007"
    campaign.mkdir()
    _search_store(campaign, stop_kind=None)
    assert reconstruct_status_from_disk(campaign).phase == Phase.CRASHED


def test_a_search_whose_record_names_its_ending_is_finished(tmp_path):
    campaign = tmp_path / "camp-2026-01-01-000008"
    campaign.mkdir()
    _search_store(campaign, stop_kind="budget")
    assert reconstruct_status_from_disk(campaign).phase == Phase.FINISHED
