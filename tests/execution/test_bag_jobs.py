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
                                                            read_result)
from robovast.service.exports import plan_run_bags
from tests.robovast_data.conftest import nav_campaign

FIXTURE = Path(__file__).parents[1] / "robovast_decode" / "fixtures" / "bridge_run"
RUNS = tuple(("cfg-a", r) for r in range(3))


class _Cluster:
    """Jobs whose pod runs here when created and ends on the next listing."""

    def __init__(self, campaign, tmp_path, oom=lambda name: False, refuse=()):
        self.campaign = campaign
        self.tmp = tmp_path
        self.oom = oom
        self.refuse = set(refuse)
        self.jobs = {}
        self.manifests = []
        self.killed = set()
        self.deleted = []

    def create(self, manifest):
        self.manifests.append(manifest)
        name = manifest["metadata"]["name"]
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
            status = 2 if run_key in self.refuse else 0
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
        plan_run_bags(campaign, None), out, told.update)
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
    # A run that rebuilds a camera is drawn with the cores and memory that takes.
    assert rebuild["resources"]["limits"]["memory"] == str(MEMORY_WITH_CAMERA)


def test_a_run_the_simulator_cannot_write_fails_alone(campaign, tmp_path, monkeypatch):
    cluster = _Cluster(campaign, tmp_path, refuse={"cfg-a/1"})
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    results = _pods(campaign, cluster, monkeypatch).run(plan_run_bags(campaign, None), out,
                                                        lambda update: None)
    assert "exit 2" in results["cfg-a/1"]["failed"] and results["cfg-a/1"]["bag"] is None
    assert "refused by the stand-in" in results["cfg-a/1"]["failed"]
    assert results["cfg-a/0"]["bag"] and results["cfg-a/2"]["bag"]


def test_a_part_that_runs_out_of_memory_is_written_again_smaller(campaign, tmp_path,
                                                                 monkeypatch):
    cluster = _Cluster(campaign, tmp_path, oom=lambda name: "-g0-" in name)
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    results = _pods(campaign, cluster, monkeypatch).run(plan_run_bags(campaign, None), out,
                                                        lambda update: None)
    assert all(r["bag"] for r in results.values())
    levels = [int(re.search(r"-g(\d+)-", m["metadata"]["name"]).group(1))
              for m in cluster.manifests]
    assert levels == [0, 1]             # the part at level 0, then again at level 1
    assert BAG_RUNS_PER_PART >= len(RUNS)


def test_a_part_without_a_camera_asks_for_less(campaign, tmp_path, monkeypatch):
    (campaign / "cfg-a" / "_config" / "recording.config").write_text(yaml.safe_dump({"ros2": {
        "left_out": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "given_as": "stored"}]}}))
    cluster = _Cluster(campaign, tmp_path)
    out = campaign / ".cache" / "exports" / "0123456789ab" / "scratch" / "bags-whole"
    _pods(campaign, cluster, monkeypatch).run(plan_run_bags(campaign, None), out,
                                              lambda update: None)
    spec = cluster.manifests[0]["spec"]["template"]["spec"]
    assert spec["initContainers"][1]["resources"]["limits"]["memory"] == \
        str(MEMORY_WITHOUT_CAMERA)


def test_a_run_without_a_result_says_so(tmp_path):
    assert read_result(tmp_path, "cfg/0") == {
        "failed": "the job delivered no result for this run"}
