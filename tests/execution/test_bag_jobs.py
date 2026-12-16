# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Runs' whole bags written by Jobs, a part of the runs each: the simulator's part in the run's
own simulator image, the merge and the delivery in the controller image.

The fake cluster runs each pod in this process when it is created: it stages the part through
the archive route as the stage container does, stands in for the simulator with a fixed bag of
what the run's bridge published (``bridge_run/rosbag2_all``), and runs the merge container's own
script.
"""

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest
import yaml

from robovast.execution import campaign_archive
from robovast.execution.cluster_execution.bag_jobs import (BAG_RUNS_PER_PART, MEMORY_WITH_CAMERA,
                                                            MEMORY_WITHOUT_CAMERA, BagPods,
                                                            cluster_bag_writer, finish,
                                                            read_result)
from robovast.service.exports import AS_RECORDED, plan_run_bags, span_run_bags
from tests.robovast_data.conftest import nav_campaign

FIXTURE = Path(__file__).parents[1] / "robovast_decode" / "fixtures" / "bridge_run"
RUNS = tuple(("cfg-a", r) for r in range(3))


class _Cluster:
    """Jobs whose pod runs here when created and ends on the next listing."""

    def __init__(self, campaign, tmp_path, oom=lambda name: False, refuse=(), killed=(),
                 fail=lambda name: False):
        self.campaign = campaign
        self.tmp = tmp_path
        self.oom = oom
        #: Jobs that fail for another reason than memory, their pod never run.
        self.fail = fail
        self.refuse = set(refuse)
        #: Runs whose rebuild the kernel kills for memory inside the part's script.
        self.oom_runs = set(killed)
        self.jobs = {}
        self.manifests = []
        self.killed = set()
        self.deleted = []
        #: Jobs that still run at the next listing, ending only at the one after.
        self.slow = set()

    def create(self, manifest):
        self.manifests.append(manifest)
        name = manifest["metadata"]["name"]
        if self.oom(name) or self.fail(name):
            if self.oom(name):
                self.killed.add(name)
            self.jobs[name] = types.SimpleNamespace(active=None, succeeded=None, failed=1,
                                                    completion_time=None)
            return
        spec = manifest["spec"]["template"]["spec"]
        stage, rebuild = spec["initContainers"]
        part = re.search(r"part=([a-z0-9-]+)", stage["command"][2]).group(1)
        work = self.tmp / "pods" / name
        payload = b"".join(campaign_archive.iter_campaign_tar(
            str(self.campaign), campaign_archive.RAW, part=part, compress=False))
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r|") as tar:
            tar.extractall(work, filter="data")
        for line in rebuild["command"][2].splitlines()[1:]:
            argv = shlex.split(line.split(";")[1].split(">")[0])
            state, out = (a.replace("/work", str(work)) for a in argv[1:3])
            run_key = os.path.relpath(Path(state).parents[1], work / self.campaign.name)
            status = 2 if run_key in self.refuse else 137 if run_key in self.oom_runs else 0
            if not status:
                shutil.copytree(FIXTURE / "rosbag2_all", out)
                Path(out + ".json").write_text(json.dumps({
                    "topics": [], "refused": [], "gl": {"same_device": None}}) + "\n")
            Path(out + ".err").write_text("refused by the stand-in\n" if status else "")
            Path(out + ".status").write_text(f"{status}\n")
        script = spec["containers"][0]["command"][2]
        for line in script.splitlines():
            if "bag_jobs finish" in line:
                argv = [a.replace("/work", str(work)) for a in shlex.split(line)]
                subprocess.run([sys.executable, *argv[1:]], check=True,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        out = work / "out"
        for dirpath, _dirs, names in os.walk(out):
            for n in names:
                src = os.path.join(dirpath, n)
                dst = self.campaign / os.path.relpath(src, out)
                os.makedirs(dst.parent, exist_ok=True)
                shutil.copy2(src, dst)
        self.jobs[name] = types.SimpleNamespace(active=None, succeeded=1, failed=None,
                                                completion_time="t")

    def list_namespaced_job(self, namespace, label_selector):
        running = types.SimpleNamespace(active=1, succeeded=None, failed=None,
                                        completion_time=None)
        items = [types.SimpleNamespace(metadata=types.SimpleNamespace(name=n),
                                       status=running if n in self.slow else s)
                 for n, s in self.jobs.items()]
        self.slow.clear()
        return types.SimpleNamespace(items=items)

    def delete_namespaced_job(self, name, namespace, propagation_policy):
        self.deleted.append(name)
        self.jobs.pop(name, None)

    def list_namespaced_pod(self, namespace, label_selector=None, **_kw):
        return types.SimpleNamespace(items=[])


@pytest.fixture
def campaign(tmp_path):
    root = nav_campaign(tmp_path / "service" / "nav-2026-01-01-00000000", runs=RUNS)
    for config, run in RUNS:
        recording = root / config / str(run) / "roqsim_bag"
        recording.mkdir()
        shutil.copy(FIXTURE / "roqsim.mcap", recording / "roqsim.mcap")
    (root / "cfg-a" / "_config").mkdir(parents=True, exist_ok=True)
    (root / "cfg-a" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"},
                     {"topic": "/cam/image", "type": "sensor_msgs/msg/Image",
                      "given_as": "rebuilt"}]}}))
    return root


def _plans(campaign):
    """The runs' plans as the export has them: planned in the request, spanned as it runs."""
    plans = plan_run_bags(campaign, None)
    span_run_bags(plans)
    return plans


def _pods(campaign, cluster, monkeypatch):
    import robovast.execution.cluster_execution.shrinking_jobs as sj
    monkeypatch.setattr(sj, "oom_killed_job_forensics",
                        lambda core, ns, sel, job_names=None:
                        {n: {} for n in job_names if n in cluster.killed})
    return BagPods(campaign_id=campaign.name, campaign_dir=str(campaign), namespace="ns",
                   batch_api=cluster, core_api=cluster, admission=None,
                   images=("sidecar@sha256:1", "controller@sha256:2", "simulator@sha256:3"),
                   pull_secret="", started_at=0.0, poll_seconds=0,
                   rebuild=lambda plan, state, out: ["fake-rebuild", state, out, *plan.topics],
                   create_job=cluster.create)


def test_each_run_gets_its_whole_bag_written_in_its_simulator_image(campaign, tmp_path,
                                                                    monkeypatch):
    cluster = _Cluster(campaign, tmp_path)
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    told = {}
    results = _pods(campaign, cluster, monkeypatch).run(
        _plans(campaign), out, told.update)
    assert set(results) == set(told) == {f"cfg-a/{r}" for r in range(3)}
    for key, result in results.items():
        assert not result["failed"], result
        bag = Path(result["bag"])
        assert bag == out / key / "rosbag2"
        whole = yaml.safe_load((bag / "metadata.yaml").read_text())["rosbag2_bagfile_information"]
        assert "/odom" in {t["topic_metadata"]["name"] for t in whole["topics_with_message_count"]}
        assert whole["custom_data"]["robovast.simulator_part"].startswith("roqsim rebuild")
    (manifest,) = cluster.manifests
    spec = manifest["spec"]["template"]["spec"]
    stage, rebuild = spec["initContainers"]
    assert (stage["image"], rebuild["image"], spec["containers"][0]["image"]) == (
        "sidecar@sha256:1", "simulator@sha256:3", "controller@sha256:2")
    assert "/cam/image /odom" in rebuild["command"][2]
    # A run that rebuilds a camera is drawn in one CPU, with the memory that takes.
    assert rebuild["resources"]["limits"]["memory"] == str(MEMORY_WITH_CAMERA)
    assert rebuild["resources"]["limits"]["cpu"] == "1.0"
    assert MEMORY_WITH_CAMERA == 2 * 1024 ** 3


def test_a_run_the_simulator_cannot_write_fails_alone(campaign, tmp_path, monkeypatch):
    cluster = _Cluster(campaign, tmp_path, refuse={"cfg-a/1"})
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    results = _pods(campaign, cluster, monkeypatch).run(_plans(campaign), out,
                                                        lambda update: None)
    assert "exit 2" in results["cfg-a/1"]["failed"] and results["cfg-a/1"]["bag"] is None
    assert "refused by the stand-in" in results["cfg-a/1"]["failed"]
    # What the user does to have every run's bag regardless.
    assert "bags live" in results["cfg-a/1"]["failed"]
    assert results["cfg-a/0"]["bag"] and results["cfg-a/2"]["bag"]


def test_a_rebuild_the_kernel_kills_for_memory_is_said_to_have_run_out_of_it(
        campaign, tmp_path, monkeypatch):
    """The part's script goes on past a killed rebuild, so the Job is not OOM-killed: the run's
    result says it ran out of memory, and the others are written."""
    cluster = _Cluster(campaign, tmp_path, killed={"cfg-a/2"})
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    results = _pods(campaign, cluster, monkeypatch).run(_plans(campaign), out,
                                                        lambda update: None)
    assert "ran out of memory" in results["cfg-a/2"]["failed"]
    assert results["cfg-a/0"]["bag"] and results["cfg-a/1"]["bag"]


def test_a_part_whose_job_is_killed_fails_its_runs_and_is_not_tried_smaller(
        campaign, tmp_path, monkeypatch):
    """A part writes its runs one after another, so a smaller part needs no less memory: a Job
    killed whole fails the runs it had, each naming why, and the export goes on."""
    cluster = _Cluster(campaign, tmp_path, oom=lambda name: True)
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    told = {}
    results = _pods(campaign, cluster, monkeypatch).run(_plans(campaign), out,
                                                        told.update)
    assert set(results) == set(told) == {f"cfg-a/{r}" for r in range(3)}
    assert all("ran out of memory" in r["failed"] and "bags live" in r["failed"]
               for r in results.values())
    levels = [int(re.search(r"-g(\d+)-", m["metadata"]["name"]).group(1))
              for m in cluster.manifests]
    assert levels == [0] and BAG_RUNS_PER_PART >= len(RUNS)


def test_a_part_without_a_camera_asks_for_less(campaign, tmp_path, monkeypatch):
    (campaign / "cfg-a" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"}]}}))
    cluster = _Cluster(campaign, tmp_path)
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    _pods(campaign, cluster, monkeypatch).run(_plans(campaign), out,
                                              lambda update: None)
    spec = cluster.manifests[0]["spec"]["template"]["spec"]
    assert spec["initContainers"][1]["resources"]["limits"]["memory"] == \
        str(MEMORY_WITHOUT_CAMERA)


def test_a_run_without_a_result_says_so(tmp_path):
    assert read_result(tmp_path, "cfg/0") == {
        "failed": "the job delivered no result for this run" + AS_RECORDED}


def test_a_part_cut_short_by_a_recording_error_is_no_bag_written(tmp_path):
    """Exit 4 without the record that names refused topics is the rebuild failing part-way:
    the bag it left is not merged into a whole one."""
    sim = tmp_path / "sim"
    shutil.copytree(FIXTURE / "rosbag2_all", sim)
    Path(f"{sim}.status").write_text("4\n")
    Path(f"{sim}.err").write_text("roqsim rebuild: the recording ends inside a chunk\n")
    result = finish(str(sim), str(FIXTURE / "rosbag2_live"), str(tmp_path / "whole"),
                    str(tmp_path / "recording.config"), str(FIXTURE))
    assert not result["written"]
    assert "exit 4" in result["failed"] and "ends inside a chunk" in result["failed"]
    assert result["failed"].endswith(AS_RECORDED)
    assert not (tmp_path / "whole" / "rosbag2").exists()


def test_a_launch_that_fixed_no_simulator_image_is_refused_naming_bags_live(campaign):
    """A campaign launched before its images were pinned cannot have its runs' parts written by
    the simulator that recorded them; the refusal says what the user can export instead."""
    with pytest.raises(RuntimeError, match="no digest") as err:
        cluster_bag_writer(campaign.name, str(campaign), namespace="ns", kube_context=None,
                           cluster_config=None, admission=None)
    assert "bags live" in str(err.value)


@pytest.mark.parametrize("how, said", [("oom", "ran out of memory"), ("fail", "Job failed")])
def test_a_part_whose_job_fails_fails_only_its_own_runs(campaign, tmp_path, monkeypatch, how,
                                                       said):
    """One run a part: the Job of cfg-a/1's part is killed for memory, or fails, while the
    others still run; that run fails naming why, and the other parts' runs are written."""
    from robovast.execution.cluster_execution import bag_jobs
    monkeypatch.setattr(bag_jobs, "BAG_RUNS_PER_PART", 1)
    holder = {}

    def hit(name):
        return holder["pods"].parts.get(name) == ["cfg-a/1"]
    cluster = _Cluster(campaign, tmp_path, **{how: hit})
    holder["pods"] = _pods(campaign, cluster, monkeypatch)
    create = cluster.create

    def create_slow(manifest):
        create(manifest)
        if not hit(manifest["metadata"]["name"]):
            cluster.slow.add(manifest["metadata"]["name"])
    holder["pods"].create_job = create_slow
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    told = {}
    results = holder["pods"].run(_plans(campaign), out, told.update)
    assert said in results["cfg-a/1"]["failed"] and "bags live" in results["cfg-a/1"]["failed"]
    assert results["cfg-a/0"]["bag"] and results["cfg-a/2"]["bag"]
    assert set(told) == {f"cfg-a/{r}" for r in range(3)} and len(cluster.manifests) == 3


def test_the_request_reads_no_recording_and_the_export_finds_the_span(campaign, monkeypatch):
    """Planning answers the request: it names the runs from their records alone. The span each
    part is cut to, which reads a wall-time run's whole recording for its clock, is found as
    the export runs."""
    from robovast_decode import build

    def reads(*_args, **_kwargs):
        raise AssertionError("a recording was read while planning")
    real = build.bag_clock
    monkeypatch.setattr(build, "bag_clock", reads)
    monkeypatch.setattr(build, "recording_clock", reads)
    plans = plan_run_bags(campaign, None)
    assert [p.run_key for p in plans] == [f"cfg-a/{r}" for r in range(3)]
    assert all(p.window is None and not p.problem for p in plans)
    monkeypatch.setattr(build, "bag_clock", real)
    span_run_bags(plans)
    assert all(p.window is not None for p in plans)


def test_the_sizing_states_no_figure_measured_on_one_deployment():
    """A part's size is a property of what it does; a figure measured on one cluster is no
    documentation of it (AGENTS.md), so the module's prose carries none."""
    import inspect

    from robovast.execution.cluster_execution import bag_jobs
    figure = re.search(r".*\d+(\.\d+)?\s*(GB|GiB|MB|MiB|CPU s)\b.*", inspect.getsource(bag_jobs))
    assert figure is None, figure.group(0)
