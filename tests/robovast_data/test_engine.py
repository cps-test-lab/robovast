# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""SQL over campaign directories: tables built when named, answered by a locked connection."""

import pytest
import yaml

import robovast_decode
from robovast_data import Engine, QueryError, Scope
from robovast_decode import build as decode_build
from robovast_decode.tables import clear_catalog, live_update, manifest_lock, read_manifest
from tests.robovast_decode.conftest import is_run_file, run_table_file

from .conftest import nav_campaign, write_store


def _manifest(campaign):
    return read_manifest(str(campaign))


def _built(campaign, table):
    return sorted(_manifest(campaign)["tables"].get(table, {}).get("runs", {}))


def test_a_table_is_built_on_first_use_and_read_on_the_second(campaign, monkeypatch):
    engine = Engine([Scope(str(campaign))], workers=1)
    assert engine.arrow("SELECT count(*) AS n FROM poses").column("n")[0].as_py() == 3 * 244
    assert _built(campaign, "poses") == ["cfg-a/0", "cfg-a/1", "cfg-b/0"]

    def refuse(*_args, **_kwargs):
        raise AssertionError("a finished run's table is not looked at again")
    monkeypatch.setattr("robovast_data.engine.build", refuse)
    assert engine.arrow("SELECT count(*) AS n FROM poses").column("n")[0].as_py() == 3 * 244


def test_a_query_for_one_run_builds_that_run_only(campaign):
    engine = Engine([Scope(str(campaign))], workers=1)
    engine.arrow("SELECT * FROM poses WHERE config_name = 'cfg-a' AND run_id = 1")
    assert _built(campaign, "poses") == ["cfg-a/1"]


def test_a_query_naming_no_run_builds_every_run_in_scope_in_workers(campaign):
    seen = []
    engine = Engine([Scope(str(campaign))], workers=2,
                    progress=lambda done, total: seen.append((done, total)))
    engine.arrow("SELECT count(*) FROM rosbag2_collision")
    assert _built(campaign, "rosbag2_collision") == ["cfg-a/0", "cfg-a/1", "cfg-b/0"]
    assert seen[-1] == (3, 3)


def test_a_run_scope_sees_and_builds_its_run_only(campaign):
    engine = Engine([Scope(str(campaign), "cfg-b", 0)], workers=1)
    rows = engine.arrow("SELECT DISTINCT config_name, run_id FROM poses").to_pylist()
    assert rows == [{"config_name": "cfg-b", "run_id": 0}]
    assert _built(campaign, "poses") == ["cfg-b/0"]
    assert engine.arrow("SELECT config_name FROM runs").to_pylist() == [
        {"config_name": "cfg-b"}]
    assert engine.arrow("SELECT count(*) AS n FROM run_view").column("n")[0].as_py() == 1


def test_a_narrow_scope_on_a_campaign_with_no_runs_answers_empty(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    write_store(root, {})
    engine = Engine([Scope(str(root), "cfg", 0)], workers=1)
    assert engine.arrow("SELECT config_name FROM runs").to_pylist() == []


def test_several_campaigns_are_one_query_with_their_ids(tmp_path):
    first = nav_campaign(tmp_path / "c1")
    second = nav_campaign(tmp_path / "c2")
    engine = Engine([Scope(str(first)), Scope(str(second))], workers=1)
    rows = engine.arrow("SELECT campaign_id, count(*) AS n FROM poses GROUP BY 1 ORDER BY 1")
    assert rows.to_pylist() == [{"campaign_id": "c1", "n": 244}, {"campaign_id": "c2", "n": 244}]
    ids = engine.arrow("SELECT DISTINCT campaign_id FROM campaign.run ORDER BY 1")
    assert ids.column(0).to_pylist() == ["c1", "c2"]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM read_text('/etc/hostname')",
])
def test_a_query_reads_nothing_outside_the_campaigns_tables(campaign, sql):
    with pytest.raises(QueryError, match="disabled by configuration|Permission"):
        Engine([Scope(str(campaign))], workers=1).arrow(sql)


def test_a_query_past_its_time_is_stopped(campaign):
    engine = Engine([Scope(str(campaign))], workers=1, timeout_s=0.2)
    with pytest.raises(QueryError, match="ran past"):
        engine.arrow("SELECT count(*) FROM range(1000000000) a, range(1000000) b")


def test_the_functions_older_queries_use(campaign):
    engine = Engine([Scope(str(campaign))], workers=1)
    row = engine.arrow("SELECT PERCENTILE(x, 95) AS p, PERCENTILE(x, 150) AS clamped, "
                       "MEDIAN(x) AS m, bool_or(REGEXP('^1', CAST(x AS VARCHAR))) AS r, "
                       "bool_or(REGEXP(NULL, 'x')) AS null_pattern "
                       "FROM (SELECT 1.0::DOUBLE AS x UNION ALL SELECT 3.0::DOUBLE)").to_pylist()[0]
    assert row["p"] == pytest.approx(2.9) and row["clamped"] == 3.0 and row["m"] == 2.0
    assert row["r"] is True and row["null_pattern"] is False


def test_a_missing_table_names_what_there_is(campaign):
    with pytest.raises(QueryError, match="Defined here: .*run_view"):
        Engine([Scope(str(campaign))], workers=1).arrow("SELECT * FROM nothing_like_it")


def test_a_table_that_failed_for_a_run_is_reported_with_the_answer(campaign):
    (campaign / "_execution").mkdir(exist_ok=True)
    (campaign / "_execution" / "tables.yaml").write_text(yaml.safe_dump({"groups": [
        {"bag_dir": "rosbag2", "plugins": [
            {"type": "tf_to_csv", "frames": "all", "require": ["nowhere"]}]}]}))
    engine = Engine([Scope(str(campaign), "cfg-a", 0)], workers=1)
    prepared = engine.prepare("SELECT * FROM poses")
    assert [(p.table, p.run) for p in prepared.problems] == [("poses", "cfg-a/0")]
    assert "nowhere" in prepared.problems[0].reason
    with engine.execute("SELECT * FROM poses") as (con, problems):
        assert con.fetchall() == [] and problems
    with pytest.raises(QueryError, match="nowhere"):
        engine.arrow('SELECT "position.x" FROM poses')


def test_run_view_keeps_a_unit_that_produced_no_run(tmp_path):
    root = nav_campaign(tmp_path / "c")
    import sqlite3
    db = sqlite3.connect(root / "campaign.db")
    db.execute("INSERT INTO unit (batch_id, paramset_id, config_name, params_json, status) "
               "VALUES (1, 'ps-9', NULL, '{}', 'composition_failed')")
    db.commit()
    db.close()
    rows = Engine([Scope(str(root))], workers=1).arrow(
        "SELECT config_name, run_id, status FROM run_view ORDER BY 1").to_pylist()
    assert {"config_name": "ps-9", "run_id": None, "status": "composition_failed"} in rows


def test_container_failure_view_keeps_a_failure_that_named_no_run(tmp_path):
    root = tmp_path / "c"
    nav_campaign(root)
    (root / "campaign.db").unlink()
    write_store(root, {"cfg": {"runs": {0: "passed"}}}, failures=(["cfg/0", "cfg/1"], []))
    rows = Engine([Scope(str(root))], workers=1).arrow(
        "SELECT run_key FROM container_failure_view ORDER BY run_key NULLS LAST").to_pylist()
    assert rows == [{"run_key": "cfg/0"}, {"run_key": "cfg/1"}, {"run_key": None}]


def test_config_view_has_json_trees_shape(tmp_path):
    root = tmp_path / "c"
    nav_campaign(root)
    (root / "campaign.db").unlink()
    write_store(root, {"cfg": {"runs": {0: "passed"}}}, config_json={
        "execution": {"containers": {"scenario": {"cpu": 2.5}}}, "on": True,
        "odd-key": [1, "a"]})
    rows = {r["fullkey"]: r for r in Engine([Scope(str(root))], workers=1).arrow(
        "SELECT * FROM config_view").to_pylist()}
    assert rows["$.execution.containers.scenario.cpu"]["type"] == "real"
    assert rows["$.execution.containers.scenario.cpu"]["value"] == "2.5"
    assert rows["$.on"]["type"] == "true" and rows["$.on"]["value"] == "1"
    assert rows['$."odd-key"']["type"] == "array" and rows['$."odd-key"']["value"] is None
    assert rows['$."odd-key"[1]']["value"] == "a"
    assert rows['$."odd-key"[1]']["parent"] == '$."odd-key"'


def test_run_validity_view_reads_system_usage(campaign):
    for job in (campaign / "_jobs").iterdir():
        (job / "system_usage_main.csv").write_text(
            "timestamp,nr_periods,nr_throttled,throttled_usec\n"
            "0,0,0,0\n10,1000,100,500\n")
    rows = Engine([Scope(str(campaign))], workers=1).arrow(
        "SELECT config_name, run_id, throttle_ratio, quota_bound, stalled_full_usec "
        "FROM run_validity_view ORDER BY 1, 2").to_pylist()
    assert len(rows) == 3
    assert rows[0]["throttle_ratio"] == 0.1 and rows[0]["quota_bound"] == 1
    assert rows[0]["stalled_full_usec"] is None, "not measured, never zero"


def test_pose_track_view_covers_every_pose_table(campaign):
    (campaign / "cfg-a" / "0" / "sim_poses.csv").write_text(
        "timestamp,frame,position.x,position.y\n0,robot,0,0\n1,robot,3,4\n")
    rows = Engine([Scope(str(campaign))], workers=1).arrow(
        "SELECT source, frame, length_m FROM pose_track_view WHERE source = 'sim_poses'")
    assert rows.to_pylist() == [{"source": "sim_poses", "frame": "robot", "length_m": 5.0}]
    assert _built(campaign, "poses") == ["cfg-a/0", "cfg-a/1", "cfg-b/0"]


def test_the_catalog_says_what_can_be_built_and_what_is(campaign):
    engine = Engine([Scope(str(campaign))], workers=1)
    engine.arrow("SELECT * FROM poses WHERE config_name = 'cfg-b'")
    catalog = engine.catalog()
    assert catalog["poses"]["runs"] == 3 and catalog["poses"]["built"] == 1
    assert ["position.x", "double"] in catalog["poses"]["columns"]
    assert catalog["rosbag2_collision"]["built"] == 0
    assert catalog["rosbag2_collision"]["columns"] is None
    assert catalog["runs"]["kind"] == "table" and catalog["run_view"]["kind"] == "view"
    assert catalog["campaign.unit"]["kind"] == "record"
    assert catalog["pose_track_view"]["kind"] == "view"


def test_a_directory_that_is_not_a_campaign_is_refused(tmp_path):
    with pytest.raises(FileNotFoundError):
        Engine([Scope(str(tmp_path / "nope"))])


def test_the_decoder_used_is_the_one_the_manifest_names(campaign):
    Engine([Scope(str(campaign))], workers=1).arrow("SELECT count(*) FROM poses")
    entries = _manifest(campaign)["tables"]["poses"]["runs"].values()
    assert {e["decoder"] for e in entries} == {robovast_decode.__version__}


# -- a table being written in parts while its run records ----------------------------------

def _two_parts(campaign, key="cfg-a/0"):
    """The run's poses as two live parts, from a whole build's rows split in half."""
    import pyarrow.parquet as pq
    from robovast_decode.build import find_runs
    from robovast_decode.live import Batch, PartWriter

    decode_build.build(str(campaign), tables=["poses"], runs=[key])
    rows = pq.read_table(run_table_file(campaign, "poses", "cfg-a", 0))
    with manifest_lock(str(campaign)):
        clear_catalog(str(campaign))                # the run as a live session finds it
    (run,) = [r for r in find_runs(str(campaign)) if r.key == key]
    writer = PartWriter(str(campaign), run)
    half = rows.num_rows // 2
    writer.append(Batch("poses", rows.slice(0, half)))
    writer.write({"cfg-a/0/rosbag2": 1})
    writer.append(Batch("poses", rows.slice(half)))
    writer.write({"cfg-a/0/rosbag2": 2})
    return rows.num_rows


def test_a_live_entry_is_read_from_its_parts_and_not_rebuilt(campaign, monkeypatch):
    total = _two_parts(campaign)
    entry = _manifest(campaign)["tables"]["poses"]["runs"]["cfg-a/0"]
    assert len(entry["files"]) == 2 and entry["complete"] is False and "live" in entry

    def refuse(*_args, **_kwargs):
        raise AssertionError("a table a live session owns is not rebuilt")
    monkeypatch.setattr("robovast_data.engine.build", refuse)
    engine = Engine([Scope(str(campaign), "cfg-a", 0)], workers=1)
    assert not engine.prepare("SELECT * FROM poses").problems
    assert engine.arrow("SELECT count(*) AS n FROM poses").column("n")[0].as_py() == total
    catalog = engine.catalog()["poses"]
    assert catalog["built"] == 1 and catalog["rows"] == total


def test_a_stale_live_entry_is_rebuilt_whole_and_its_parts_removed(campaign):
    total = _two_parts(campaign)
    with live_update(str(campaign), "cfg-a/0") as live:
        live["tables"]["poses"]["runs"]["cfg-a/0"]["live"] -= 1000
    engine = Engine([Scope(str(campaign), "cfg-a", 0)], workers=1)
    assert engine.arrow("SELECT count(*) AS n FROM poses").column("n")[0].as_py() == total
    entry = _manifest(campaign)["tables"]["poses"]["runs"]["cfg-a/0"]
    assert len(entry["files"]) == 1 and is_run_file(entry["files"][0], "poses", "cfg-a", 0)
    assert "live" not in entry
    assert entry["complete"] is True
    assert not (campaign / ".cache" / "tables" / "poses" / "cfg-a" / "0").exists()


def test_runs_and_run_view_say_whether_a_run_is_still_being_written(tmp_path):
    root = nav_campaign(tmp_path / "c", runs=(("cfg", 0), ("cfg", 1)))
    (root / "cfg" / "1" / "test.xml").unlink()
    import sqlite3
    db = sqlite3.connect(root / "campaign.db")
    db.execute("INSERT INTO unit (batch_id, paramset_id, config_name, params_json, status) "
               "VALUES (1, 'ps-9', NULL, '{}', 'composition_failed')")
    db.commit()
    db.close()
    engine = Engine([Scope(str(root))], workers=1)
    sql = "SELECT config_name, run_id, live FROM {} ORDER BY config_name, run_id"
    assert engine.arrow(sql.format("runs")).to_pylist() == [
        {"config_name": "cfg", "run_id": 0, "live": False},
        {"config_name": "cfg", "run_id": 1, "live": True},
        {"config_name": "ps-9", "run_id": None, "live": False}]
    assert engine.arrow(sql.format("run_view")).to_pylist() == [
        {"config_name": "cfg", "run_id": 0, "live": False},
        {"config_name": "cfg", "run_id": 1, "live": True},
        {"config_name": "ps-9", "run_id": None, "live": False}]
    (root / "_execution").mkdir(exist_ok=True)
    (root / "_execution" / "outcome.json").write_text("{}")
    assert not any(r["live"] for r in engine.arrow(sql.format("run_view")).to_pylist())


def test_run_view_lists_a_run_that_has_a_directory_and_no_verdict_yet(tmp_path):
    """A run in progress is a directory before it is a store row; the tree that shows a
    running campaign must list it, live, with its unit's params and no outcome."""
    root = tmp_path / "camp-live"
    root.mkdir()
    write_store(root, {"cfg-a": {"params": {"wind": 1.0}, "runs": {0: "passed"}}})
    (root / "cfg-a" / "0").mkdir(parents=True)
    (root / "cfg-a" / "0" / "test.xml").write_text("<testsuite/>")
    (root / "cfg-a" / "1").mkdir(parents=True)          # started: no verdict, no row yet
    with Engine([Scope(str(root))]).execute(
            "SELECT run_id, status, live, params_json FROM run_view ORDER BY run_id") as (con, _):
        rows = con.fetchall()
    assert rows[0][:3] == (0, "passed", False)
    assert rows[1][:3] == (1, None, True) and '"wind"' in rows[1][3]


def test_threads_and_memory_limit_bound_the_connection(campaign):
    engine = Engine([Scope(str(campaign))], threads=1, memory_limit="256MiB")
    with engine.connect() as con:
        assert con.execute("SELECT current_setting('threads')").fetchone()[0] == 1
        limit = con.execute("SELECT current_setting('memory_limit')").fetchone()[0]
    assert limit.replace(" ", "") in ("256.0MiB", "256MiB", "268.4MB")


def test_a_table_laid_out_under_another_contract_is_built_again_not_described(campaign):
    from robovast_decode import DATA_CONTRACT
    from robovast_decode.tables import commit_segment, generation
    engine = Engine([Scope(str(campaign))], workers=1)
    assert engine.ensure(["poses"]) == []
    manifest = read_manifest(str(campaign))
    commit_segment(str(campaign), {"schemas": manifest["schemas"], "tables": {"poses": {"runs": {
        key: {**entry, "contract": DATA_CONTRACT - 1}
        for key, entry in manifest["tables"]["poses"]["runs"].items()}}}},
        generation(str(campaign)))
    catalog = engine.catalog()["poses"]
    assert (catalog["built"], catalog["rows"], catalog["columns"]) == (0, 0, None)
    engine.ensure(["poses"])
    assert all(e["contract"] == DATA_CONTRACT
               for e in read_manifest(str(campaign))["tables"]["poses"]["runs"].values())


def test_a_query_for_one_run_looks_at_no_other_configuration(tmp_path, monkeypatch):
    """Reading one run's tables costs the same in a campaign of any size: neither the engine
    nor the decoder lists another configuration's runs to find it."""
    campaign = nav_campaign(tmp_path / "nav-2026-01-01-00000000",
                            runs=(("cfg-a", 0), ("cfg-b", 0), ("cfg-b", 1)))
    listed = []
    real = decode_build.os.listdir
    monkeypatch.setattr(decode_build.os, "listdir",
                        lambda p=".": listed.append(str(p)) or real(p))
    engine = Engine([Scope(str(campaign), "cfg-a", 0)])
    assert engine.catalog()
    with engine.execute("SELECT count(*) FROM runs") as (con, _problems):
        assert con.fetchone()[0] == 1
    assert not [p for p in listed if p.rstrip("/") in (str(campaign), str(campaign / "cfg-b"))], \
        listed
