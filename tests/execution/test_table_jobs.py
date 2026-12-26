# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A campaign's tables built by Jobs, one part each, answer as the campaign built whole.

The cluster is a fake whose "pods" really run: a Job created stages its part through the
archive generator, runs the pod's own command line, and delivers what it built into the
campaign as the outputs route does.
"""

import io
import os
import re
import shlex
import shutil
import tarfile
import types

import pytest

from robovast.execution import campaign_archive
from robovast.execution.cluster_execution.table_jobs import (TablePods, job_name,
                                                              recorded_sizing)
from robovast.results_processing import table_parts
from robovast_data import Campaign
from robovast_decode.tables import read_manifest, compacted_runs
from tests.robovast_data.conftest import nav_campaign

RUNS = tuple((c, r) for c in ("cfg-a", "cfg-b") for r in range(4))
QUERY = ("SELECT config_name, run_id, count(*) n, sum(\"position.x\") x FROM poses "
         "GROUP BY 1, 2 ORDER BY 1, 2")
MIB = 1024 * 1024


class _Cluster:
    """Jobs that run their pod in this process when created, and end on the next listing."""

    def __init__(self, campaign, tmp_path, oom=lambda part, level: False):
        self.campaign = campaign
        self.tmp = tmp_path
        self.oom = oom
        self.jobs = {}
        self.manifests = []
        self.killed = set()
        self.deleted = []

    def create(self, manifest):
        self.manifests.append(manifest)
        name = manifest["metadata"]["name"]
        build = manifest["spec"]["template"]["spec"]["containers"][0]["command"][2]
        args = shlex.split(build.split(" && ")[0])
        part = args[args.index("--part") + 1]
        level = int(args[args.index("--generation") + 1])
        if self.oom(part, level):
            self.killed.add(name)
            self.jobs[name] = types.SimpleNamespace(active=None, succeeded=None, failed=1,
                                                    completion_time=None)
            return
        work = self.tmp / "pods" / name
        payload = b"".join(campaign_archive.iter_campaign_tar(
            str(self.campaign), campaign_archive.RAW, part=part, compress=False))
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r|") as tar:
            tar.extractall(work, filter="data")
        out = work / "out"
        args = [a.replace("/work", str(work)) for a in args]
        assert table_parts.main(args[3:]) == 0
        for dirpath, _dirs, names in os.walk(out):
            for n in names:
                src = os.path.join(dirpath, n)
                dst = self.campaign / os.path.relpath(src, out)
                os.makedirs(dst.parent, exist_ok=True)
                shutil.copy2(src, dst)
        self.jobs[name] = types.SimpleNamespace(active=None, succeeded=1, failed=None,
                                                completion_time="t")

    def list_namespaced_job(self, namespace, label_selector):
        return types.SimpleNamespace(items=[
            types.SimpleNamespace(metadata=types.SimpleNamespace(name=n), status=s)
            for n, s in self.jobs.items()])

    def delete_namespaced_job(self, name, namespace, propagation_policy):
        self.deleted.append(name)
        self.jobs.pop(name, None)

    def list_namespaced_pod(self, namespace, label_selector=None, **_kw):
        return types.SimpleNamespace(items=[])


@pytest.fixture
def campaign(tmp_path):
    return nav_campaign(tmp_path / "service" / "nav-2026-01-01-00000000", runs=RUNS)


def _pods(campaign, cluster, monkeypatch, runs_per_part, cpu=3.0):
    monkeypatch.setenv("ROBOVAST_TABLE_PART_RUNS", str(runs_per_part))
    pods = TablePods(campaign_id=campaign.name, campaign_dir=str(campaign), namespace="ns",
                     batch_api=cluster, core_api=cluster, admission=None,
                     images=("sidecar:1", "controller:1"), pull_secret="", started_at=0.0,
                     sizing_on=lambda node_id: (cpu, 512 * MIB), max_cpu=cpu,
                     create_job=cluster.create, poll_seconds=0)
    import robovast.execution.cluster_execution.shrinking_jobs as sj
    monkeypatch.setattr(sj, "oom_killed_job_forensics",
                        lambda core, ns, sel, job_names=None:
                        {n: {} for n in job_names if n in cluster.killed})
    return pods


def _reference(campaign, tmp_path):
    whole = tmp_path / "reference" / campaign.name
    shutil.copytree(campaign, whole, symlinks=True)
    Campaign(str(whole)).build(workers=1, progress=False)
    return Campaign(str(whole), workers=1).sql(QUERY).to_dict("records")


def test_a_part_delivers_with_the_sender_of_its_image(campaign, tmp_path, monkeypatch):
    """The build runs the controller image, which carries the sender: nothing of it is
    needed from the campaign, whichever release composed it."""
    cluster = _Cluster(campaign, tmp_path)
    _pods(campaign, cluster, monkeypatch, runs_per_part=8).run(None)
    build = cluster.manifests[0]["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert ("; python3 -m robovast.execution.data.deliver /work/out "
            f"/campaigns/{campaign.name}/outputs --status " in build)
    assert "| python3 -m robovast.execution.data.deliver --check-reply --status " in build


def test_tables_built_in_parts_by_jobs_answer_as_the_campaign_built_whole(
        campaign, tmp_path, monkeypatch):
    want = _reference(campaign, tmp_path)
    cluster = _Cluster(campaign, tmp_path)
    report = _pods(campaign, cluster, monkeypatch, runs_per_part=3).run(None)
    assert report.compacted["poses"] == len(RUNS)
    assert len(cluster.manifests) == 3
    assert compacted_runs(read_manifest(str(campaign)), "poses") == {f"{c}/{r}" for c, r in RUNS}
    assert not [p for p in (campaign / ".cache" / "parts").rglob("*") if p.is_file()]
    assert not list((campaign / "_execution" / "table_parts").glob("*"))
    assert Campaign(str(campaign), workers=1).sql(QUERY).to_dict("records") == want


def test_a_part_that_runs_out_of_memory_is_built_again_smaller(campaign, tmp_path,
                                                               monkeypatch):
    want = _reference(campaign, tmp_path)
    cluster = _Cluster(campaign, tmp_path,
                       oom=lambda part, level: level == 0 and part.endswith("-g0-p1"))
    pods = _pods(campaign, cluster, monkeypatch, runs_per_part=4)
    pods.run(None)
    levels = [int(re.search(r"-g(\d+)-", m["metadata"]["name"]).group(1))
              for m in cluster.manifests]
    assert levels.count(0) == 2 and 1 in levels
    build = [m["spec"]["template"]["spec"]["containers"][0]["command"][2]
             for m in cluster.manifests]
    assert all("--workers 3" in b for b in build[:2])
    assert all("--workers 1" in b for b in build[2:])
    cpus = [m["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"]
            for m in cluster.manifests]
    assert cpus[:2] == ["3.0", "3.0"] and set(cpus[2:]) == {"1.0"}  # CPU follows the workers
    assert Campaign(str(campaign), workers=1).sql(QUERY).to_dict("records") == want


def test_a_job_pod_is_sized_like_the_system_under_test_and_stages_its_part(
        campaign, tmp_path, monkeypatch):
    cluster = _Cluster(campaign, tmp_path)
    pods = _pods(campaign, cluster, monkeypatch, runs_per_part=8, cpu=2.5)
    pods.run(["poses"])
    (manifest,) = cluster.manifests
    pod = manifest["spec"]["template"]["spec"]
    assert manifest["metadata"]["name"] == job_name(campaign.name, pods.build, 0, 0)
    build = pod["containers"][0]
    assert build["resources"]["requests"]["cpu"] == build["resources"]["limits"]["cpu"] == "2.5"
    assert build["resources"]["limits"]["memory"] == str(512 * MIB)
    assert int(build["resources"]["requests"]["ephemeral-storage"]) > 0
    assert "--workers 3" in build["command"][2] and "--table poses" in build["command"][2]
    stage = pod["initContainers"][0]["command"][2]
    assert f"raw=true&part={pods.build}-g0-p0&uncompressed=true" in stage
    assert manifest["metadata"]["labels"]["jobgroup"] == "table-build"


def _record(root, nodes, sut=None):
    """A ``campaign.db`` holding *nodes* (``{label: calibration}``) and a declared SUT."""
    from robovast.common.store import CampaignStore
    config = {"execution": {"containers": {"sut": {"resources": sut}}}} if sut else {}
    with CampaignStore(root / "campaign.db") as store:
        cid = store.create_campaign(root.name, config, mode="batch")
        store.set_node_facts_resolver(lambda label: {"calibration": nodes[label]}
                                      if nodes.get(label) else None)
        for i, label in enumerate(nodes):
            store.upsert_job(cid, f"_jobs/job-{i}", {"node_label": label}, store._node_facts)


def _allocated(**containers):
    return {"allocated": {name: {"requests": {"cpu": cpu, "memory": memory}}
                          for name, (cpu, memory) in containers.items()}}


def test_a_part_is_sized_from_what_the_record_says_the_sut_had_on_its_node(tmp_path):
    root = tmp_path / "camp-2026-01-01-00000000"
    root.mkdir()
    _record(root, {"node-a": _allocated(sut=("2.42", "896Mi"), robovast=("1", "512Mi")),
                   "node-b": _allocated(sut=("3.95", "1Gi")),
                   "node-c": None})
    sizing_on, max_cpu = recorded_sizing(str(root))
    assert sizing_on("node-a") == (2.42, 896 * MIB)
    assert sizing_on("node-b") == (3.95, 1024 * MIB)
    # A node with no record, or none chosen yet: the largest the record holds.
    assert sizing_on("node-c") == sizing_on(None) == (3.95, 1024 * MIB)
    assert max_cpu == 3.95


def test_without_a_calibration_a_part_is_sized_from_the_declared_sut(tmp_path):
    root = tmp_path / "camp-2026-01-01-00000000"
    root.mkdir()
    _record(root, {"node-a": None}, sut={"cpu": 2, "memory": "2Gi"})
    sizing_on, _max = recorded_sizing(str(root))
    assert sizing_on("node-a") == (2.0, 2048 * MIB)


def test_a_campaign_without_a_sut_is_sized_like_its_main_container(tmp_path):
    root = tmp_path / "camp-2026-01-01-00000000"
    root.mkdir()
    _record(root, {"node-a": _allocated(robovast=("1.5", "768Mi"))})
    sizing_on, _max = recorded_sizing(str(root))
    assert sizing_on("node-a") == (1.5, 768 * MIB)


def test_a_record_that_says_nothing_about_size_builds_nothing_here(tmp_path):
    root = tmp_path / "camp-2026-01-01-00000000"
    root.mkdir()
    _record(root, {"node-a": None})
    assert recorded_sizing(str(root)) is None
    assert recorded_sizing(str(tmp_path / "missing")) is None


def test_a_second_build_of_a_campaign_does_not_collide_with_the_first(campaign, tmp_path,
                                                                     monkeypatch):
    """A later postprocessing builds again while the last build's Jobs are kept for their
    logs: the names must differ."""
    cluster = _Cluster(campaign, tmp_path)
    first = _pods(campaign, cluster, monkeypatch, runs_per_part=8)
    first.run(["poses"])
    second = _pods(campaign, cluster, monkeypatch, runs_per_part=8)
    second.run(["poses"])
    names = [m["metadata"]["name"] for m in cluster.manifests]
    assert len(names) == len(set(names)) == 2


def test_a_batch_of_runs_is_built_in_jobs_and_entered_as_it_is(campaign, tmp_path, monkeypatch):
    """Some runs -- a search's batch -- are built in Jobs and entered as segments of their own:
    nothing is compacted and no other run's entry is written again."""
    from robovast_decode.tables import SEGMENTS_DIR
    want = _reference(campaign, tmp_path)
    cluster = _Cluster(campaign, tmp_path)
    first = ["cfg-a/0", "cfg-a/1", "cfg-a/2"]
    entered = _pods(campaign, cluster, monkeypatch, runs_per_part=2).run(["poses"], runs=first)
    assert entered == first
    assert all("--no-compact" in m["spec"]["template"]["spec"]["containers"][0]["command"][2]
               for m in cluster.manifests)
    stages = [m["spec"]["template"]["spec"]["initContainers"][0]["command"][2]
              for m in cluster.manifests]
    assert len(stages) == 2, "three runs in parts of two"
    segments = campaign / ".cache" / SEGMENTS_DIR
    before = {p.name: p.stat().st_mtime_ns for p in segments.iterdir()}
    manifest = read_manifest(str(campaign))
    assert sorted(manifest["tables"]["poses"]["runs"]) == first
    assert "campaign" not in manifest["tables"]["poses"], "a batch is not compacted"

    rest = [f"{c}/{r}" for c, r in RUNS if f"{c}/{r}" not in first]
    _pods(campaign, cluster, monkeypatch, runs_per_part=8).run(["poses"], runs=rest)
    assert {n: (segments / n).stat().st_mtime_ns for n in before} == before
    assert not [p for p in (campaign / ".cache" / "parts").rglob("*") if p.is_file()]
    assert Campaign(str(campaign), workers=1).sql(QUERY).to_dict("records") == want


def test_a_build_removes_its_own_parts_and_no_other_builds(campaign, tmp_path, monkeypatch):
    cluster = _Cluster(campaign, tmp_path)
    other = campaign / ".cache" / "parts" / "0" / "zzzzzz-g0-p0"
    other.mkdir(parents=True)
    planned = campaign / "_execution" / "table_parts" / "zzzzzz-g0-p0.json"
    planned.parent.mkdir(parents=True)
    planned.write_text('{"runs": [], "jobs": []}')
    _pods(campaign, cluster, monkeypatch, runs_per_part=8).run(["poses"], runs=["cfg-a/0"])
    assert other.is_dir() and planned.is_file()
    assert sorted(p.name for p in planned.parent.iterdir()) == ["zzzzzz-g0-p0.json"]


def test_a_run_of_a_shared_job_built_in_a_job_takes_its_own_share(tmp_path, monkeypatch):
    """A run built alone in a Job, of a job it shared with another run, reads its own share of
    the job's records -- as the campaign built whole does -- not the whole job's."""
    from tests.robovast_data.conftest import write_store
    from tests.robovast_decode.conftest import make_campaign

    campaign = make_campaign(tmp_path / "service" / "nav-2026-01-01-00000000",
                             runs=(("cfg", 0), ("cfg", 1)), shared_job=True)
    write_store(campaign, {"cfg": {"params": {}, "runs": {0: "passed", 1: "passed"}}})
    whole = tmp_path / "reference" / campaign.name
    shutil.copytree(campaign, whole, symlinks=True)
    Campaign(str(whole)).build(tables=["run_log"], workers=1, progress=False)
    cluster = _Cluster(campaign, tmp_path)
    entered = _pods(campaign, cluster, monkeypatch, runs_per_part=1).run(["run_log"],
                                                                        runs=["cfg/0"])
    assert entered == ["cfg/0"]
    query = "SELECT count(*) n FROM run_log WHERE run_id = 0"
    assert (Campaign(str(campaign), workers=1).sql(query).to_dict("records")
            == Campaign(str(whole), workers=1).sql(query).to_dict("records"))


def test_runs_given_as_a_generator_are_built_and_entered(campaign, tmp_path, monkeypatch):
    """The runs are read once: planned and adopted from the same keys."""
    cluster = _Cluster(campaign, tmp_path)
    first = ["cfg-a/0", "cfg-a/1"]
    entered = _pods(campaign, cluster, monkeypatch, runs_per_part=2).run(
        ["poses"], runs=(key for key in first))
    assert entered == first
    assert sorted(read_manifest(str(campaign))["tables"]["poses"]["runs"]) == first


def test_a_clear_while_a_batch_is_built_in_jobs_enters_none_of_its_parts(campaign, tmp_path,
                                                                         monkeypatch):
    """A clear after the parts were planned refuses them, even when they were delivered."""
    import pytest

    from robovast_decode.tables import CatalogCleared, clear_catalog
    from robovast.results_processing import table_parts

    cluster = _Cluster(campaign, tmp_path)
    real = table_parts._delivered

    def delivered_then_cleared(campaign_dir, parts):
        roots = real(campaign_dir, parts)
        clear_catalog(campaign_dir)
        return roots

    monkeypatch.setattr(table_parts, "_delivered", delivered_then_cleared)
    with pytest.raises(CatalogCleared):
        _pods(campaign, cluster, monkeypatch, runs_per_part=2).run(["poses"], runs=["cfg-a/0"])
    assert read_manifest(str(campaign))["tables"] == {}
