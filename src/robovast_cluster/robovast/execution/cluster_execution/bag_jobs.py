# Copyright (C) 2026 Frederik Pasch
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions
# and limitations under the License.
#
# SPDX-License-Identifier: Apache-2.0

"""Runs' whole bags written by Jobs on the cluster, a part of the runs each, for an export.

A run whose live bag left out what the simulator's recording gives gets its whole bag in two
steps, both per run: the simulator writes the part left out from its recording, in the run's
own simulator image, and the decoder merges it with the live bag. The runs are split into
parts as a campaign's tables are (:mod:`.table_jobs`), and each part is one Job:

* ``stage`` (init container, the sidecar image) fetches the part's runs from the data plane --
  the archive route narrowed to the part -- into an ``emptyDir``;
* ``rebuild`` (init container, **the run's simulator image**, the digest the campaign's launch
  recorded) runs the backend's rebuild command for each run, one after another
  (:meth:`~robovast.common.simulators.SimulatorBackend.rebuild_bag`), on the node's own
  renderer -- a CPU node, as the runs had;
* ``merge`` (the controller image, which carries the decoder) runs :func:`finish` for each
  run (``python3 -m robovast.execution.cluster_execution.bag_jobs finish``), which merges the
  run's two bags on its live bag's clock and writes the run's result document, then delivers
  the part into the export's scratch over the outputs route.

A run that cannot be written fails alone: its result says why and the Job goes on. **Sized from
what it does**, not from the system under test: :data:`MEMORY_WITH_CAMERA` per part when a run
of it rebuilds a camera, :data:`MEMORY_WITHOUT_CAMERA` when not, and the disk to stage, write
and merge. A part writes its runs one after another, so a smaller part would need no less
memory: a run the kernel kills for memory fails alone (:data:`OOM_STATUSES`), and a Job that
fails or is killed whole fails the runs it had, each naming why, while the other parts go on.
A part that cannot start ends the writing: the runs not yet written fail, naming why.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional

from robovast.results_processing.table_parts import Part, pack_units, write_part
from robovast.service.exports import AS_RECORDED

from .campaign_job import campaign_job_manifest, pin_campaign_job
from .cluster_execution import _label_safe_campaign
from .node_admission import JobSizing
from .pod_access import DELIVER_MODULE, campaign_pod_env, deliver_command, fetch_command
from .shrinking_jobs import Item, ShrinkingFailed, ShrinkingJobs

logger = logging.getLogger(__name__)

#: The jobgroup label of a bag-writing Job.
BAGS_JOBGROUP = "bag-write"

#: Runs a part writes, one after another.
BAG_RUNS_PER_PART = 10

#: Where the part is staged and written in the pod.
WORK_DIR = "/work"

#: What a part asks for when a run of it rebuilds a camera: one CPU and more memory than
#: converting stored outputs. A software renderer does not draw faster in proportion to the CPUs
#: it is given, so one CPU reserves the least per run, and the least of all where the simulator
#: sizes the renderer's threads from its CPU limit. An export's parts start as room appears, so one
#: whose parts all start at once ends with its slowest part, later than on more CPUs; only one too
#: large to start whole ends sooner, as more of its parts run at once. A deployment measures its
#: own with ``roqsim rebuild --format rosbag`` in its simulator image.
CPU_WITH_CAMERA = 1.0
MEMORY_WITH_CAMERA = 2 * 1024 ** 3
#: And when it rebuilds no camera: the stored outputs are converted, nothing is drawn.
CPU_WITHOUT_CAMERA = 1.0
MEMORY_WITHOUT_CAMERA = 1024 ** 3

#: Disk per run, beyond what it stages: the simulator's part and the merged bag.
EPHEMERAL_PER_RUN = 2 * 1024 ** 3

#: A finished Job is kept this long, so its log can be read.
BAGS_JOB_TTL_SECONDS = 600

#: Queue priority: asked for by a person waiting on it, like a campaign's own end work.
BAGS_PRIORITY = 2

#: Exit statuses of a rebuild the kernel killed for memory: SIGKILL, as the shell and as Python
#: report it. The part's script goes on to the next run, so the Job does not end OOM-killed.
OOM_STATUSES = (137, -9)


def job_name(campaign_id: str, build: str, level: int, index: int) -> str:
    """A DNS-safe Job name, unique per campaign, build, level and part."""
    digest = hashlib.sha1(campaign_id.encode()).hexdigest()[:10]
    return f"rv-bags-{digest}-{build}-g{level}-p{index}"


def cluster_bag_writer(campaign_id: str, campaign_dir: str, *, namespace: str, kube_context,
                       cluster_config, admission, should_stop=None):
    """The bag writer of a cluster service for *campaign_id*: ``(plans, out_dir, report) ->
    {config/run: result}`` (:func:`robovast.service.exports.write_whole_bags`).

    Every image is the one the campaign's launch recorded (``_execution/launch.yaml``): the
    simulator's, so the recording is read by the simulator that wrote it, and the sidecar its
    pods transferred with. A campaign whose record lacks either is refused by name.
    """
    import yaml  # noqa: PLC0415

    from robovast.common.campaign_data import campaign_images  # noqa: PLC0415
    from robovast.common.config import SCENARIO_CONTAINER, SIMULATION_CONTAINER  # noqa: PLC0415
    from robovast.common.simulators import SIM_CONFIG_FILE  # noqa: PLC0415
    from robovast.common.results_utils import campaign_execution  # noqa: PLC0415
    from robovast.common.simulators import sim_rebuild_bag  # noqa: PLC0415

    pins = campaign_images(campaign_dir).pins
    simulator = (pins.containers.get(SIMULATION_CONTAINER)
                 or pins.containers.get(SCENARIO_CONTAINER))
    if not simulator or not pins.sidecar:
        raise RuntimeError(f"{campaign_id}'s launch record fixes no digest for its simulator "
                           "or its sidecar, so its runs' recordings cannot be read by the "
                           "simulator that wrote them; an export with bags live ships each "
                           "run's bag as recorded")
    execution = campaign_execution(campaign_dir)

    def rebuild(plan, state, out):
        path = os.path.join(campaign_dir, plan.config_name, "_config", SIM_CONFIG_FILE)
        with open(path, encoding="utf-8") as fh:
            block = yaml.safe_load(fh) or {}
        start, stop = plan.window if plan.window else (None, None)
        query = sim_rebuild_bag(execution, block, campaign_dir, state=state, out=out,
                                topics=plan.topics, start=start, stop=stop)
        if query is None:
            raise RuntimeError(f"{campaign_id}'s simulator backend cannot write a run's bag "
                               "from its recording")
        return list(query.command)

    def write(plans, out_dir, report):
        from kubernetes import client  # noqa: PLC0415

        from robovast.common.execution import resolve_controller_image  # noqa: PLC0415

        from .cluster_execution import resolve_pull_secret  # noqa: PLC0415
        from .kube_client import core_v1_client  # noqa: PLC0415
        from .node_admission import campaign_start_key  # noqa: PLC0415

        core = core_v1_client(context=kube_context)
        batch = client.BatchV1Api()
        return BagPods(
            campaign_id=campaign_id, campaign_dir=campaign_dir, namespace=namespace,
            batch_api=batch, core_api=core, admission=admission(),
            images=(pins.sidecar, resolve_controller_image(), simulator),
            pull_secret=resolve_pull_secret(cluster_config(), core, namespace),
            started_at=campaign_start_key(campaign_id), rebuild=rebuild,
            create_job=lambda manifest: batch.create_namespaced_job(namespace, manifest),
        ).run(plans, out_dir, report, should_stop)

    return write


def run_script(lines: List[str]) -> str:
    """One shell script of *lines*, each run's step its own line, none stopping the others."""
    return "set -u\n" + "\n".join(lines) + "\n"


class BagPods:
    """Write the whole bag of each run of *plans* in Jobs; what a cluster service's bag writer
    does for an export (``ServiceBase._bag_writer``).

    *images* is ``(sidecar, controller, simulator)``, each a digest. *rebuild* ``(plan, state,
    out) -> argv`` is the simulator backend's rebuild command for a run, its paths as the pod
    sees them.
    """

    def __init__(self, *, campaign_id: str, campaign_dir: str, namespace: str, batch_api,
                 core_api, admission, images, pull_secret: str, started_at: float,
                 rebuild: Callable, create_job: Callable, poll_seconds: float = 5.0):
        self.campaign_id = campaign_id
        self.campaign_dir = campaign_dir
        self.namespace = namespace
        self.batch_api = batch_api
        self.core_api = core_api
        self.admission = admission
        self.sidecar_image, self.controller_image, self.simulator_image = images
        self.pull_secret = pull_secret
        self.started_at = started_at
        self.rebuild = rebuild
        self.create_job = create_job
        #: Runs that rebuild a camera: a stream the simulator draws, rather than one it stored.
        self.camera_runs: set = set()
        self.poll_seconds = poll_seconds
        self.label_selector = (f"jobgroup={BAGS_JOBGROUP},"
                               f"campaign-id={_label_safe_campaign(campaign_id)}")
        self.build = uuid.uuid4().hex[:6]
        #: ``{job name: [run keys]}`` of every Job submitted.
        self.parts: Dict[str, List[str]] = {}

    def size(self, runs: List[str]):
        """``(cpu, memory, ephemeral)`` of a part of *runs*."""
        camera = any(r in self.camera_runs for r in runs)
        cpu = CPU_WITH_CAMERA if camera else CPU_WITHOUT_CAMERA
        memory = MEMORY_WITH_CAMERA if camera else MEMORY_WITHOUT_CAMERA
        staged = 0
        for key in runs:
            for root, _dirs, names in os.walk(os.path.join(self.campaign_dir, key)):
                for name in names:
                    try:
                        staged += os.lstat(os.path.join(root, name)).st_size
                    except OSError:
                        pass
        return cpu, memory, staged + EPHEMERAL_PER_RUN * len(runs)

    def _manifest(self, name: str, part: Part, plans: Dict, out_rel: str, node_id) -> dict:
        cpu, memory, ephemeral = self.size(part.runs)
        env = campaign_pod_env(self.namespace, self.campaign_id)
        root = f"{WORK_DIR}/{self.campaign_id}"
        stage = fetch_command(f"/campaigns/{self.campaign_id}/archive", WORK_DIR,
                              f"raw=true&part={part.name}&uncompressed=true")
        rebuild, merge = [], []
        for key in part.runs:
            plan = plans[key]
            sim = f"{WORK_DIR}/sim/{key}"
            live = f"{root}/{os.path.relpath(plan.live, self.campaign_dir)}"
            state = f"{root}/{os.path.relpath(plan.recording, self.campaign_dir)}/roqsim.mcap"
            whole = f"{WORK_DIR}/out/{out_rel}/{key}"
            argv = self.rebuild(plan, state, sim)
            rebuild.append(
                f"mkdir -p {shlex.quote(os.path.dirname(sim))}; "
                f"{' '.join(shlex.quote(a) for a in argv)} > {shlex.quote(sim + '.json')}"
                f" 2> {shlex.quote(sim + '.err')}; echo $? > {shlex.quote(sim + '.status')}")
            config = f"{root}/{plan.config_name}/_config/recording.config"
            recording = f"{root}/{os.path.relpath(plan.recording, self.campaign_dir)}"
            merge.append(" ".join([
                "python3", "-m", "robovast.execution.cluster_execution.bag_jobs", "finish",
                shlex.quote(sim), shlex.quote(live), shlex.quote(whole), shlex.quote(config),
                shlex.quote(recording)]))
        # The merge container runs the controller image, which carries robovast and so the
        # sender of the service that made this Job.
        deliver = deliver_command(["python3", "-m", DELIVER_MODULE], f"{WORK_DIR}/out",
                                  f"/campaigns/{self.campaign_id}/outputs")
        mount = [{"name": "work", "mountPath": WORK_DIR}]
        resources = {"requests": {"cpu": str(cpu), "memory": str(memory),
                                  "ephemeral-storage": str(ephemeral)},
                     "limits": {"cpu": str(cpu), "memory": str(memory)}}
        manifest = campaign_job_manifest(
            name=name, namespace=self.namespace, jobgroup=BAGS_JOBGROUP,
            campaign_id=self.campaign_id, ttl_seconds=BAGS_JOB_TTL_SECONDS,
            pull_secret=self.pull_secret, pod_name="bag-write",
            pod_spec={
                "initContainers": [
                    {"name": "stage", "image": self.sidecar_image,
                     "command": ["sh", "-c", stage], "env": env, "volumeMounts": mount},
                    {"name": "rebuild", "image": self.simulator_image,
                     "command": ["bash", "-c", run_script(rebuild)], "env": env,
                     "resources": resources, "volumeMounts": mount}],
                "containers": [
                    {"name": "merge", "image": self.controller_image,
                     "command": ["sh", "-c", run_script(merge) + deliver],
                     "env": env, "resources": resources, "volumeMounts": mount}],
                "volumes": [{"name": "work", "emptyDir": {}}],
            })
        return pin_campaign_job(manifest, node_id)

    def run(self, plans: List, out_dir: Path, report: Callable,
            should_stop: Optional[Callable[[], bool]] = None) -> Dict[str, dict]:
        """Write each run's whole bag under *out_dir*; ``{config/run: result}``."""
        by_key = {plan.run_key: plan for plan in plans}
        self.camera_runs = {plan.run_key for plan in plans
                            if any(g in ("rebuilt", "on_demand") for g in plan.given_as.values())}
        out_rel = os.path.relpath(out_dir, self.campaign_dir)
        units = [Part(name="", runs=[plan.run_key]) for plan in plans]

        def make_items(units_left, level) -> List[Item]:
            items = []
            budget = max(1, BAG_RUNS_PER_PART >> level)
            for index, (part, members) in enumerate(pack_units(list(units_left), budget)):
                part.name = f"bags-{self.build}-g{level}-p{index}"
                write_part(self.campaign_dir, part)
                name = job_name(self.campaign_id, self.build, level, index)
                self.parts[name] = list(part.runs)
                cpu, memory, _ = self.size(part.runs)

                def create(node_id=None, name=name, part=part):
                    self.create_job(self._manifest(name, part, by_key, out_rel, node_id))

                items.append(Item(name, JobSizing(cpu, memory), create, members))
            return items

        results: Dict[str, dict] = {}

        def delivered(name, _units):
            update = {key: read_result(out_dir, key) for key in self.parts.get(name, [])}
            results.update(update)
            report(update)

        def failed(name, _units, why):
            update = {key: {"failed": f"{why} ({name}){AS_RECORDED}"}
                      for key in self.parts.get(name, [])}
            results.update(update)
            report(update)

        work = ShrinkingJobs(
            admission=self.admission, owner_prefix=f"{self.campaign_id}#bags-{self.build}",
            batch_api=self.batch_api, core_api=self.core_api, namespace=self.namespace,
            label_selector=self.label_selector, make_items=make_items,
            # A part writes its runs one after another, so a smaller part needs no less memory:
            # a run the kernel kills for memory fails alone (OOM_STATUSES), and a part whose
            # Job is killed or fails fails its own runs (on_failed), not tried again smaller,
            # while the other parts go on.
            at_floor=lambda item, level: True,
            submit_kwargs={"started_at": self.started_at, "priority": BAGS_PRIORITY,
                           "campaign": self.campaign_id},
            poll_seconds=self.poll_seconds, on_delivered=delivered, on_failed=failed)
        try:
            work.run(units, should_stop=should_stop)
        except ShrinkingFailed as exc:
            # A part that cannot start, or a stop, ends the writing: the runs no Job delivered
            # fail with the reason; what was delivered stands.
            update = {key: {"failed": f"its part was not written: {exc}{AS_RECORDED}"}
                      for keys in self.parts.values() for key in keys if key not in results}
            results.update(update)
            report(update)
        return results


def read_result(out_dir: Path, key: str) -> dict:
    """One run's result as the Job delivered it: ``{"bag", "failed", "incomplete"}``."""
    doc_path = Path(out_dir) / f"{key}.json"
    if not doc_path.is_file():
        return {"failed": "the job delivered no result for this run" + AS_RECORDED}
    with open(doc_path, encoding="utf-8") as fh:
        doc = json.load(fh)
    bag = Path(out_dir) / key / "rosbag2"
    return {"bag": str(bag) if doc.get("written") and bag.is_dir() else None,
            "failed": doc.get("failed", ""), "incomplete": doc.get("incomplete", "")}


def finish(sim: str, live: str, whole: str, recording_config: str, recording: str) -> dict:
    """In the pod: merge one run's simulator part at *sim* with its live bag into
    ``<whole>/rosbag2``, on the live bag's clock (*recording* is the run's ``roqsim_bag/``), and
    write ``<whole>.json``, the run's result. Never raises: a run that cannot be finished says why
    in its result, and the part goes on."""
    import yaml  # noqa: PLC0415

    from robovast_decode.build import bag_clock  # noqa: PLC0415
    from robovast_decode.merge import merge_bags, simulator_part  # noqa: PLC0415
    result: dict = {"written": False}
    try:
        status = int(Path(sim + ".status").read_text().strip() or "1")
        record = {}
        text = Path(sim + ".json").read_text() if Path(sim + ".json").is_file() else ""
        if text.strip():
            record = json.loads(text.strip().splitlines()[-1])
        if status in OOM_STATUSES:
            raise RuntimeError(
                f"the simulator ran out of memory writing the run's part (exit {status}: killed "
                f"at the part's memory limit); its bag ships as recorded")
        # 4 is a bag with some topics refused only with the record that names them; without one
        # it is the recording failing part-way through, and what was written is no whole part.
        if status not in (0, 4) or (status == 4 and not record) or not os.path.isdir(sim):
            err = Path(sim + ".err").read_text() if Path(sim + ".err").is_file() else ""
            raise RuntimeError(f"the simulator wrote no bag (exit {status}): "
                               f"{err.strip()[-500:] or 'no output'}; its bag ships as "
                               f"recorded")
        refused = record.get("refused") or []
        if refused:
            result["incomplete"] = "; ".join(f"{r.get('topic')}: {r.get('why')}"
                                             for r in refused)
        given_as = {}
        if os.path.isfile(recording_config):
            with open(recording_config, encoding="utf-8") as fh:
                doc = yaml.safe_load(fh) or {}
            given_as = {row["topic"]: row.get("given_as", "on_demand")
                        for row in (doc.get("ros2") or {}).get("left_out") or []}
        clock = bag_clock(live, recording)
        result["topics"] = merge_bags(live, sim, os.path.join(whole, "rosbag2"),
                                      custom_data=simulator_part(record, given_as), clock=clock)
        result["gl"] = record.get("gl")
        result["timing"] = record.get("timing")
        result["written"] = True
    except Exception as exc:  # noqa: BLE001 - one run's failure is that run's result
        result["failed"] = f"{type(exc).__name__}: {exc}{AS_RECORDED}"
    os.makedirs(os.path.dirname(whole) or ".", exist_ok=True)
    with open(whole + ".json", "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    return result


def main(argv=None) -> int:
    import sys  # noqa: PLC0415
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 6 or args[0] != "finish":
        print("usage: python -m robovast.execution.cluster_execution.bag_jobs finish "
              "SIM LIVE WHOLE RECORDING_CONFIG RECORDING", file=sys.stderr)
        return 2
    finish(*args[1:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["BAGS_JOBGROUP", "BAG_RUNS_PER_PART", "BagPods", "cluster_bag_writer", "finish",
           "read_result"]
