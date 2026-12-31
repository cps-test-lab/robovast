# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Characterization tests for BatchJobRunner's job-manifest construction.

The critical path is create_job_manifest / _build_job_manifest /
get_job_manifest. These tests pin the manifest shape a scenario Job is submitted
with — the container env, volumes, the init container that fetches its inputs, the
uploader that delivers its results and the deadline — so the manifest builder can be
refactored/split behind a safety net instead of blind.
"""


from kubernetes import client

from robovast.execution.backends import RunOptions  # noqa: F401  # pylint: disable=unused-import  (import parity)
from robovast.execution.cluster_execution import kubernetes_backend, pod_access, pod_upload
from robovast.execution.cluster_execution.kubernetes_backend import BatchJobRunner


class _FakeClusterConfig:
    def get_registry_config(self):
        import types
        return types.SimpleNamespace(pull_secret_name="")


def _pinned(ref):
    """What the stubbed registry fixes *ref* to: its repository, at one fixed digest.

    A ref that is a digest already is its own answer, as it is to the real resolver.
    """
    if "@sha256:" in ref:
        return ref
    return ref.rsplit(":", 1)[0] + "@sha256:" + "0" * 64


def _runner(monkeypatch, *, execution=None, configs=None, tmp_vast="/tmp/x.vast",
            cluster_gpus=0, runtime_class=None, sidecar_image=None):
    """Build a BatchJobRunner via for_batch with external calls stubbed.

    ``cluster_gpus``/``runtime_class`` stand in for the live cluster probe, which is the
    only thing that decides whether an unstated ``resources.gpu`` becomes a request. Stubbed
    rather than left real because otherwise every test here dials whatever cluster the
    developer's kubeconfig happens to point at.

    The pull-secret lookup is stubbed for exactly the same reason, and it was missed:
    ``_build_job_manifest`` falls back to reading the well-known push Secret when no pull
    secret is configured, which this fake cluster config is, so every test here issued a
    live ``read_namespaced_secret`` against the developer's kubeconfig. It is fail-soft --
    an unreachable API server ends up in the same ``pull_secret = ""`` as a 404 -- so the
    tests passed either way; they just paid a connection timeout each, which is this
    module taking sixteen minutes instead of a second. Raising ``ApiException`` is what a
    reachable cluster without that Secret returns, so the manifests under test are
    unchanged and the fallback path stays exercised, only without the socket.
    """
    monkeypatch.setattr(kubernetes_backend, "resolve_resources",
                        lambda res, ctx: dict(res) if isinstance(res, dict) else {})

    def _fake_discover(self):
        self._gpu_capacity = cluster_gpus
        self._gpu_runtime_class = runtime_class

    monkeypatch.setattr(BatchJobRunner, "_discover_gpu_support", _fake_discover)

    def _no_such_secret(self, *args, **kwargs):
        raise client.exceptions.ApiException(status=404, reason="Not Found")

    monkeypatch.setattr(kubernetes_backend.client.CoreV1Api, "read_namespaced_secret",
                        _no_such_secret)
    # And the registry, which `for_batch` dials through `_pin_image_refs`: it fixes every
    # image ref to the digest it names right now, one HEAD each, and refuses the campaign
    # when it cannot. Answered here with a fixed digest per repository (`_pinned`), so the
    # manifests under test carry what a launch writes and no test waits on a socket.
    monkeypatch.setattr(BatchJobRunner, "_resolve_digest", lambda self, ref: _pinned(ref))
    campaign_data = {
        "configs": configs or [{"name": "cfgA"}],
        "execution": execution or {},
        "scenario_file": "scenario.osc",
        "vast": tmp_vast,
    }
    return BatchJobRunner.for_batch(
        campaign_data=campaign_data, campaign_id="camp-2026-07-17-120000",
        batch_tag="batch-0", runs=1, cluster_config=_FakeClusterConfig(),
        namespace="ns", image="img:test", kube_context=None, sidecar_image=sidecar_image)


def _env_dict(container):
    # Skip valueFrom entries (e.g. AVAILABLE_CPUS via fieldRef) — we assert on
    # the plain value-carrying env vars.
    return {e["name"]: e["value"] for e in container.get("env", []) if "value" in e}


def test_base_manifest_carries_no_external_queue_label_and_has_deadline(monkeypatch):
    r = _runner(monkeypatch, execution={"timeout": 30})
    # Admission is RoboVAST's own: a Job is created only once the cluster has room for it,
    # so it must carry no label that would hand it to an external queue as well. Guarded
    # rather than merely absent, because re-adding one is silent -- a second gate in front
    # of a controller that already decided would suspend jobs the controller thinks it
    # placed, and the campaign would wait on pods that are never going to exist.
    labels = r.manifest["metadata"].get("labels", {})
    assert not [k for k in labels if k.startswith("kueue.x-k8s.io/")], labels
    # Every Job is wall-clock capped so a stuck scenario is force-killed.
    assert r.manifest["spec"]["activeDeadlineSeconds"] == 30  # the declared timeout


def test_create_job_manifest_shape(monkeypatch):
    r = _runner(monkeypatch)
    job = r._build_jobs()[0]
    m = r.create_job_manifest(job, total_jobs=1)

    spec = m["spec"]["template"]["spec"]
    assert m["metadata"]["name"]  # a concrete, K8s-safe job name

    # Volumes the run relies on.
    assert {v["name"] for v in spec["volumes"]} == {
        "config", "out", "dshm", "ipc", "tmp"}

    # The fetch-inputs init container streams the campaign's inputs onto /config
    # before the run, from the data plane and with nothing else to reach it by.
    init = spec["initContainers"][0]
    assert init["name"] == "fetch-inputs"
    assert init["env"] == pod_access.campaign_pod_env("ns", r.campaign)
    assert "/campaigns/camp-2026-07-17-120000/inputs" in " ".join(init["command"])

    # Main container per-job wiring.
    main_env = _env_dict(spec["containers"][0])
    assert main_env["SCENARIO_FILE"] == "scenario.osc"
    assert main_env["OUTPUT_RESULT_PER_SCENARIO"] == "true"
    assert main_env["SCENARIO_PARAMETER_FILE"] == f"/config/{r._job_tag(job.index)}.params.yaml"
    assert main_env["OUTPUT_DIR"] == f"/out/_jobs/{r._job_artifact_path(job.index)}"
    # The behaviour tree is recorded unless a campaign opts out, so a cluster run is
    # explainable afterwards without anyone having remembered to ask for it.
    assert main_env["BT_LOG"] == "true"


def test_every_data_plane_container_runs_the_campaigns_own_sidecar(monkeypatch):
    """The service fixes the sidecar once per campaign, before its first pod and from the
    campaign's own image project; every Job of it runs that digest in each container the
    sidecar image serves, rather than the deployment's own."""
    sidecar = "registry.example.com/dev/robovast-sidecar@sha256:" + "e" * 64
    r = _runner(monkeypatch, sidecar_image=sidecar)
    m = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)

    spec = m["spec"]["template"]["spec"]
    images = {c["name"]: c for c in spec["initContainers"] + spec["containers"]}
    for name in ("fetch-inputs", pod_upload.UPLOADER_CONTAINER, pod_upload.AGENT_CONTAINER):
        assert images[name]["image"] == sidecar, name
        assert images[name]["imagePullPolicy"] == "IfNotPresent", name


def test_the_pod_is_told_which_node_it_landed_on(monkeypatch):
    """Only the downward API can answer it: a pod cannot see its own node, and
    ``instance_type`` is the same string on every node of a bare-metal cluster. Without
    this a heterogeneous cluster's slow machine reads as run-to-run variance."""
    r = _runner(monkeypatch)
    m = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    env = {e["name"]: e for e in m["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["NODE_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "spec.nodeName"
    # It must carry no literal value: a hardcoded node name would be recorded as the host
    # of every run in the campaign, on whatever machine they actually ran.
    assert "value" not in env["NODE_NAME"]


def test_bt_log_is_always_on_and_always_stated(monkeypatch):
    """Stated rather than omitted: the pod spec says what the run did, instead of deferring
    to a container default that may differ between image versions.

    There is no way to turn it off -- a run whose tree state was not recorded cannot be
    explained afterwards, and the file is small beside the rosbag.
    """
    r = _runner(monkeypatch)
    job = r._build_jobs()[0]
    m = r.create_job_manifest(job, total_jobs=1)
    main_env = _env_dict(m["spec"]["template"]["spec"]["containers"][0])
    assert main_env["BT_LOG"] == "true"


def _sidecar(manifest, name):
    """Sidecars are NATIVE sidecars: init containers with restartPolicy Always.

    That is what makes the pod's lifetime track the scenario. As ordinary containers a
    simulator sidecar never exits, so the Job stayed at 0/1 after the scenario had
    finished and uploaded its results. Asserting the location, not just the content, is
    the point -- put one back in spec.containers and the campaign hangs at the end.
    """
    spec = manifest["spec"]["template"]["spec"]
    assert name not in [c["name"] for c in spec["containers"]], \
        f"{name} must be a native sidecar, not a regular container"
    sc = next(c for c in spec["initContainers"] if c["name"] == name)
    assert sc["restartPolicy"] == "Always"
    return sc


def test_a_sidecar_is_appended_with_its_own_image(monkeypatch):
    """A sidecar does not inherit the main container's image: it states one, which is
    what lets the system under test be a vanilla vendor image."""
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "sut": {"image": "nav2:humble", "resources": {"cpu": 2, "memory": "1Gi"}}}})
    job = r._build_jobs()[0]
    m = r.create_job_manifest(job, total_jobs=1)

    sut = _sidecar(m, "sut")
    assert sut["image"] == _pinned("nav2:humble")
    # No command declared -> the scenario-execution server, so a scenario can drive it
    # with remote("ipc:///ipc/sut").
    assert sut["command"][-1].endswith("secondary_entrypoint.sh")
    assert sut["resources"]["requests"]["cpu"] == "2"


def test_a_sidecar_with_a_command_runs_it_through_the_entrypoint(monkeypatch):
    """How a simulator, or any stack RoboVAST does not drive, is started.

    Through secondary_entrypoint.sh, not as the container's argv. The entrypoint sources
    the ROS overlay, tees stdout into the job's log dir and starts the resource monitor;
    a command exec'd directly as the entrypoint got none of them. That is not cosmetic --
    a colcon-built plugin only reaches PYTHONPATH once /opt/ros and /ws/install are
    sourced, so `roqsim sim --ros` died on an unregistered `ros2_bridge` while the scenario
    sat out its /scan timeout with no log anywhere explaining why.

    The command travels by env so ONE entrypoint serves both kinds of sidecar, and under
    a name of its own: `SECONDARY_COMMAND` is already a host-shell variable that compose
    substitutes into the service's `command:`, and one name meaning two things either
    side of that boundary is a trap.
    """
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "simulation": {"image": "roqsim-ros:jazzy",
                       "command": ["roqsim", "sim", "w.yaml", "--ros", "--headless"]}}})
    m = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    sim = _sidecar(m, "simulation")
    assert sim["command"] == ["/usr/bin/tini", "--", "/bin/bash",
                              "/config/secondary_entrypoint.sh"]
    env = {e["name"]: e["value"] for e in sim["env"]}
    assert env["ROBOVAST_CONTAINER_COMMAND"] == "roqsim sim w.yaml --ros --headless"


def test_a_sidecar_without_a_command_still_runs_the_server(monkeypatch):
    """The remote() case: no command, no ROBOVAST_CONTAINER_COMMAND, same entrypoint."""
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "sut": {"image": "nav2:jazzy"}}})
    m = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    sut = _sidecar(m, "sut")
    assert sut["command"] == ["/usr/bin/tini", "--", "/bin/bash",
                              "/config/secondary_entrypoint.sh"]
    assert "ROBOVAST_CONTAINER_COMMAND" not in {e["name"] for e in sut["env"]}


def test_job_tag_and_artifact_path_are_batch_namespaced(monkeypatch):
    r = _runner(monkeypatch)
    # Flat, slash-free job tag (K8s name / param file) vs nested artifact path.
    assert r._job_tag(3) == "batch-0-job-3"
    assert r._job_artifact_path(3) == "batch-0/job-3"
    # Unbatched runner: flat everywhere.
    r._batch_tag = None
    assert r._job_tag(3) == "job-3"
    assert r._job_artifact_path(3) == "job-3"


def test_a_sidecar_knows_where_its_run_writes(monkeypatch):
    """The anchor a relative artifact path resolves against, so a per-run file lands in
    the run's own directory rather than at the campaign root.

    A sidecar uploads nothing itself: it writes ``/ipc/done.<name>`` once it has finished
    writing, and the pod's uploader container delivers ``/out`` after every marker exists.
    """
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "simulation": {"image": "roqsim-ros:jazzy", "command": ["roqsim", "sim", "w.yaml"]}}})
    m = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    env = _env_dict(_sidecar(m, "simulation"))
    assert env["RUN_OUTPUT_DIR"] == "/out/cfgA/0"


def test_the_pod_carries_one_uploader_that_waits_for_every_container(monkeypatch):
    """One container delivers what the campaign does not hold of the pod's ``/out``, once,
    after every container of the pod has written its marker -- so a Job is complete exactly
    when its results are home. It runs the sender from ``/config``, read-only.

    A regular container rather than a native sidecar, because a Job is finished when its
    regular containers have exited and that is what the driver's wait loop reads.
    """
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "sut": {"image": "sut:test"},
        "simulation": {"image": "roqsim-ros:jazzy", "command": ["roqsim", "sim", "w.yaml"]}}})
    spec = r.create_job_manifest(r._build_jobs()[0],
                                 total_jobs=1)["spec"]["template"]["spec"]

    uploader = next(c for c in spec["containers"]
                    if c["name"] == pod_upload.UPLOADER_CONTAINER)
    assert "restartPolicy" not in uploader
    assert uploader["command"] == pod_upload.uploader_command(
        r.campaign, [sc.name for sc in r.plan.sidecars])
    assert uploader["env"] == pod_access.campaign_pod_env("ns", r.campaign)
    assert {m["name"]: m["mountPath"] for m in uploader["volumeMounts"]} == {
        "out": "/out", "ipc": "/ipc", "config": pod_upload.CONFIG_DIR}
    assert next(m for m in uploader["volumeMounts"] if m["name"] == "config")["readOnly"]
    # The window its TERM handler has to deliver what /out holds when a stop or a
    # deadline tears the pod down.
    assert spec["terminationGracePeriodSeconds"] >= pod_upload.UPLOAD_TERMINATION_GRACE


def test_the_pod_carries_a_file_agent_the_uploader_waits_for(monkeypatch):
    """The file agent ships the growth of the run's line files while it runs; the uploader
    waits for its marker, so the run-end tar is the pod's last delivery."""
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "sut": {"image": "sut:test"},
        "simulation": {"image": "roqsim-ros:jazzy", "command": ["roqsim", "sim", "w.yaml"]}}})
    spec = r.create_job_manifest(r._build_jobs()[0],
                                 total_jobs=1)["spec"]["template"]["spec"]

    agent = next(c for c in spec["containers"] if c["name"] == pod_upload.AGENT_CONTAINER)
    uploader = next(c for c in spec["containers"]
                    if c["name"] == pod_upload.UPLOADER_CONTAINER)
    sidecars = [sc.name for sc in r.plan.sidecars]
    assert "restartPolicy" not in agent
    assert agent["image"] == uploader["image"]
    assert agent["command"] == pod_upload.agent_command(sidecars)
    assert agent["command"][:2] == ["python3", "/config/file_agent.py"]
    assert agent["env"] == pod_access.campaign_pod_env("ns", r.campaign)
    assert agent["resources"] == pod_upload.AGENT_RESOURCES
    mounts = {m["name"]: m for m in agent["volumeMounts"]}
    assert {n: m["mountPath"] for n, m in mounts.items()} == {
        "out": "/out", "ipc": "/ipc", "config": "/config"}
    assert mounts["config"].get("readOnly") is True
    assert f"WAIT_FOR=\"main {' '.join(sidecars)} {pod_upload.AGENT_CONTAINER}\"" \
        in uploader["command"][2]


def test_only_the_transfer_containers_carry_the_campaigns_access(monkeypatch):
    """A pod reaches the data plane by address and scoped token, and only the three
    containers that move bytes -- the inputs fetch, the file agent and the uploader --
    carry them. The
    workload containers run images that are not ours and are given nothing to reach it."""
    r = _runner(monkeypatch, execution={"containers": {
        "scenario": {"image": "img:test"},
        "simulation": {"image": "roqsim-ros:jazzy", "command": ["roqsim", "sim", "w.yaml"]}}})
    spec = r.create_job_manifest(r._build_jobs()[0],
                                 total_jobs=1)["spec"]["template"]["spec"]

    access = {pod_access.DATA_URL_ENV, pod_access.TOKEN_ENV, pod_access.CAMPAIGN_ID_ENV}
    carriers = {c["name"] for c in spec["containers"] + spec["initContainers"]
                if access & {e["name"] for e in c.get("env", [])}}
    assert carriers == {"fetch-inputs", pod_upload.UPLOADER_CONTAINER,
                        pod_upload.AGENT_CONTAINER}


# -- GPUs ---------------------------------------------------------------------------
#
# The requirement is "if the cluster has a GPU, the simulator uses it; if not, nothing
# changes". Both halves are asserted, and the second one harder: a CPU-only cluster must
# produce the manifest it produced before any of this existed.

_ROS_SHAPE = {
    "containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"image": "img:sim", "command": ["roqsim", "sim", "w.yaml"]},
    },
}
_STEPPED_SHAPE = {
    "containers": {
        "scenario": {"image": "img:both"},
        "simulation": {"backend": "roqsim", "config": "w.yaml"},
    },
}


def _job_manifest(runner):
    job = runner._build_jobs()[0]
    return runner.create_job_manifest(job, total_jobs=1)


def _main_of(manifest):
    return manifest["spec"]["template"]["spec"]["containers"][0]


def test_a_cpu_only_cluster_produces_an_unchanged_manifest(monkeypatch):
    """The invariant. No GPU limit, no runtimeClassName, no driver-capability env -- the
    shape a campaign had before GPUs were supported at all."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE, cluster_gpus=0)
    m = _job_manifest(r)
    assert "runtimeClassName" not in m["spec"]["template"]["spec"]
    sim = _sidecar(m, "simulation")
    assert "nvidia.com/gpu" not in sim["resources"].get("limits", {})
    assert "NVIDIA_DRIVER_CAPABILITIES" not in _env_dict(sim)
    assert "NVIDIA_DRIVER_CAPABILITIES" not in _env_dict(_main_of(m))


_ROS_SHAPE_GPU = {
    "containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"image": "img:sim", "command": ["roqsim", "sim", "w.yaml"],
                       "resources": {"gpu": 1}},
    },
}


def test_a_declared_gpu_lands_on_the_simulation_sidecar(monkeypatch):
    """The ROS shape: the simulator is a sidecar, so that is where the request must land.
    Putting it on the scenario container instead would consume a replica and charge quota
    while the process that actually renders still saw no device."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE_GPU, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    sim = _sidecar(m, "simulation")
    assert sim["resources"]["limits"]["nvidia.com/gpu"] == "1"
    # Both, because admission sizes from the pod TEMPLATE -- no pod exists yet for Kubernetes to
    # default one from the other, so an empty request is accounted as zero GPUs.
    assert sim["resources"]["requests"]["nvidia.com/gpu"] == "1"
    assert _env_dict(sim)["NVIDIA_DRIVER_CAPABILITIES"] == "all"
    assert "nvidia.com/gpu" not in _main_of(m)["resources"].get("limits", {})


def test_a_gpu_on_a_sidecar_still_sets_the_pod_runtime_class(monkeypatch):
    """runtimeClassName is a pod field with no per-container form, so a sidecar's request
    has to reach it -- and this is the case a main-container-only implementation loses."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE_GPU, cluster_gpus=16, runtime_class="nvidia")
    assert _job_manifest(r)["spec"]["template"]["spec"]["runtimeClassName"] == "nvidia"


def test_the_stepped_shape_puts_the_gpu_on_the_main_container(monkeypatch):
    """A simulator stepped in-process IS the scenario container, so the request belongs on
    the main container and there is no sidecar to carry it.

    Asserted on the base manifest rather than a per-job one: building a job for a stepped
    backend runs the config expansion that feeds the backend its per-job ``sim`` block, and
    that machinery is beside the point here -- the GPU decision is made once, where the main
    container is described.
    """
    stepped = {"containers": {
        "scenario": {"image": "img:both", "resources": {"gpu": 1}},
        "simulation": {"backend": "roqsim", "config": "w.yaml"},
    }}
    r = _runner(monkeypatch, execution=stepped, cluster_gpus=16, runtime_class="nvidia")
    main = _main_of(r.manifest)
    assert main["resources"]["limits"]["nvidia.com/gpu"] == "1"
    assert main["resources"]["requests"]["nvidia.com/gpu"] == "1"
    assert _env_dict(main)["NVIDIA_DRIVER_CAPABILITIES"] == "all"
    assert r.manifest["spec"]["template"]["spec"]["runtimeClassName"] == "nvidia"


def test_a_gpu_cluster_hands_out_nothing_undeclared(monkeypatch):
    """A GPU is opt-IN. The cluster advertising devices is not a reason to charge quota for
    one: a headless simulator that renders nothing was measured to run identically without
    it, while the request capped how many runs the ClusterQueue would admit."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    assert "nvidia.com/gpu" not in _sidecar(m, "simulation")["resources"].get("limits", {})
    assert "nvidia.com/gpu" not in _sidecar(m, "simulation")["resources"].get("requests", {})
    assert "runtimeClassName" not in m["spec"]["template"]["spec"]
    assert r.gpu_resources_requested() is False


def test_gpu_zero_opts_a_campaign_out(monkeypatch):
    """Still honoured, and still meaningful: it states the intent explicitly where a reader
    would otherwise wonder whether a GPU was simply forgotten."""
    execution = {"containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"image": "img:sim", "command": ["roqsim"], "resources": {"gpu": 0}},
    }}
    r = _runner(monkeypatch, execution=execution, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    assert "nvidia.com/gpu" not in _sidecar(m, "simulation")["resources"].get("limits", {})
    assert "runtimeClassName" not in m["spec"]["template"]["spec"]


def test_an_explicit_count_wins_over_the_default(monkeypatch):
    execution = {"containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"image": "img:sim", "command": ["roqsim"], "resources": {"gpu": 2}},
    }}
    r = _runner(monkeypatch, execution=execution, cluster_gpus=16, runtime_class="nvidia")
    sim = _sidecar(_job_manifest(r), "simulation")
    assert sim["resources"]["limits"]["nvidia.com/gpu"] == "2"


def test_nvidia_visible_devices_is_never_set(monkeypatch):
    """The device plugin injects the UUID it allocated into exactly the requesting
    container. Setting this to `all` ourselves would hand every container every GPU
    regardless of quota."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    for container in (_main_of(m), _sidecar(m, "simulation")):
        assert "NVIDIA_VISIBLE_DEVICES" not in _env_dict(container)


def test_mujoco_gl_is_never_set(monkeypatch):
    """roqsim's own selector decides the backend from the machine it runs on; forcing a
    value here would override the one component that owns that decision."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    for container in (_main_of(m), _sidecar(m, "simulation")):
        assert "MUJOCO_GL" not in _env_dict(container)


def test_a_cluster_without_the_runtime_class_gets_no_runtime_class(monkeypatch):
    """A managed GPU node pool advertises the resource but registers no such RuntimeClass,
    and naming one that does not exist makes the API server reject the pod -- trading a slow
    campaign for one that cannot start at all."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE_GPU, cluster_gpus=8, runtime_class=None)
    m = _job_manifest(r)
    assert "runtimeClassName" not in m["spec"]["template"]["spec"]
    # The request itself still stands: the resource is advertised, so it is schedulable.
    assert _sidecar(m, "simulation")["resources"]["limits"]["nvidia.com/gpu"] == "1"


def test_the_preflight_is_told_about_the_gpu_requirement(monkeypatch):
    """An uncovered request is suspended forever rather than rejected, so the ClusterQueue
    has to be checked before any job is created."""
    r = _runner(monkeypatch, execution=_ROS_SHAPE_GPU, cluster_gpus=16, runtime_class="nvidia")
    assert r.gpu_resources_requested() is True
    # And false when nothing declared one -- including on a cluster that has devices, which is
    # what keeps an undeclared campaign out of the GPU quota entirely.
    assert _runner(monkeypatch, execution=_ROS_SHAPE,
                   cluster_gpus=16).gpu_resources_requested() is False


def test_a_non_simulator_container_gets_a_gpu_when_it_asks_for_one(monkeypatch):
    """A system under test can be a legitimate GPU consumer -- a perception or inference stack
    -- and asking is how it says so. No role is privileged: a request is honoured on any
    container, and no container gets one it did not ask for."""
    execution = {"containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"image": "img:sim", "command": ["roqsim"]},
        "sut": {"image": "nav2:jazzy", "resources": {"cpu": 3, "gpu": 1}},
    }}
    r = _runner(monkeypatch, execution=execution, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    sut = _sidecar(m, "sut")
    assert sut["resources"]["limits"]["nvidia.com/gpu"] == "1"
    assert sut["resources"]["requests"]["nvidia.com/gpu"] == "1"
    assert _env_dict(sut)["NVIDIA_DRIVER_CAPABILITIES"] == "all"
    # And the simulator gets none, so the pod asks for exactly the one device that was asked
    # for. Auto-claiming a second halves how many such jobs a replica count admits, for a
    # renderer nobody asked to render.
    assert "nvidia.com/gpu" not in _sidecar(m, "simulation")["resources"].get("limits", {})
    assert m["spec"]["template"]["spec"]["runtimeClassName"] == "nvidia"


def test_a_sut_gpu_alone_still_sets_the_pod_runtime_class(monkeypatch):
    """Even with the simulator opted out: runtimeClassName is decided across every container,
    so a stack that needs a device does not silently lose the runtime that provides it."""
    execution = {"containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"image": "img:sim", "command": ["roqsim"], "resources": {"gpu": 0}},
        "sut": {"image": "nav2:jazzy", "resources": {"gpu": 1}},
    }}
    r = _runner(monkeypatch, execution=execution, cluster_gpus=16, runtime_class="nvidia")
    m = _job_manifest(r)
    assert m["spec"]["template"]["spec"]["runtimeClassName"] == "nvidia"
    assert "nvidia.com/gpu" not in _sidecar(m, "simulation")["resources"].get("limits", {})
    assert _sidecar(m, "sut")["resources"]["limits"]["nvidia.com/gpu"] == "1"


def test_a_sut_gpu_is_not_requested_on_a_cpu_only_cluster(monkeypatch):
    """An explicit request is honoured, but the coverage pre-flight is what stops it becoming
    a job that hangs: asking for a device no node advertises must be caught, not scheduled."""
    execution = {"containers": {
        "scenario": {"image": "img:scenario"},
        "sut": {"image": "nav2:jazzy", "resources": {"gpu": 1}},
    }}
    r = _runner(monkeypatch, execution=execution, cluster_gpus=0, runtime_class=None)
    # The declaration stands -- it is the operator's word, not a guess ...
    assert _sidecar(_job_manifest(r), "sut")["resources"]["limits"]["nvidia.com/gpu"] == "1"
    # ... and the pre-flight is told, so the queue is checked before any job is created.
    assert r.gpu_resources_requested() is True


# --- /dev/shm, and which containers the kubelet can restart -------------------------------

def _dshm(manifest):
    spec = manifest["spec"]["template"]["spec"]
    return next(v for v in spec["volumes"] if v["name"] == "dshm")


def test_dev_shm_is_unbounded_when_the_execution_block_names_no_size(monkeypatch):
    """The manifest leaves an absent key unbounded rather than inventing a size of its own.

    Composition settles `shm_size` for every campaign
    (tests/execution/test_shm_size_is_settled_by_composition.py), so the default lives there.
    """
    r = _runner(monkeypatch)
    volume = _dshm(r.create_job_manifest(r._build_jobs()[0], total_jobs=1))
    assert volume["emptyDir"] == {"medium": "Memory"}


def test_shm_size_bounds_the_shared_dev_shm(monkeypatch):
    """Without a sizeLimit a memory-backed emptyDir is sized from the pod's memory limits,
    so a campaign that declares none is handed the whole NODE's memory as its /dev/shm --
    charged to whichever container faults the page, and fatal by SIGBUS when it runs out."""
    r = _runner(monkeypatch, execution={"shm_size": "1Gi"})
    volume = _dshm(r.create_job_manifest(r._build_jobs()[0], total_jobs=1))
    assert volume["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Gi"}


def test_every_container_shares_the_one_dev_shm(monkeypatch):
    """Which is the point of it -- ROS 2's default Fast DDS uses shared memory across the
    scenario / sut / simulation boundary -- and also why sizing it is a pod-level knob
    rather than a per-container one."""
    r = _runner(monkeypatch, execution={
        "containers": {"sut": {"image": "an-image"},
                       "simulation": {"image": "another-image"}}})
    spec = r.create_job_manifest(r._build_jobs()[0],
                                 total_jobs=1)["spec"]["template"]["spec"]
    mounted = [c["name"] for c in spec["containers"] + spec["initContainers"]
               if any(m["mountPath"] == "/dev/shm" for m in c.get("volumeMounts") or [])]
    assert "robovast" in mounted and "sut" in mounted and "simulation" in mounted


def test_only_native_sidecars_can_be_restarted(monkeypatch):
    """The invariant `pod_invalidating_restart` rests on: the pod is restartPolicy Never,
    so its regular containers and the one-shot fetch-inputs are never restarted by the
    kubelet at all. Only the native sidecars carry restartPolicy Always -- which is why the
    useful filter on a restart is the EXIT CODE, not the container's name."""
    r = _runner(monkeypatch, execution={
        "containers": {"sut": {"image": "an-image"},
                       "simulation": {"image": "another-image"}}})
    spec = r.create_job_manifest(r._build_jobs()[0],
                                 total_jobs=1)["spec"]["template"]["spec"]

    assert spec["restartPolicy"] == "Never"
    assert r.campaign_data is not None
    assert spec["initContainers"][0]["name"] == "fetch-inputs"
    assert "restartPolicy" not in spec["initContainers"][0]
    sidecars = {c["name"]: c for c in spec["initContainers"][1:]}
    assert set(sidecars) == {"sut", "simulation"}
    assert all(c["restartPolicy"] == "Always" for c in sidecars.values())


def test_the_main_container_is_named_as_the_constant_says(monkeypatch):
    """`_container_role` maps this one name onto the `scenario` role; it is the single
    container name that never appears in a .vast. It is the pod's first regular container,
    ahead of the uploader and the file agent that deliver what it wrote."""
    from robovast.execution.cluster_execution.manifests import MAIN_CONTAINER_NAME

    r = _runner(monkeypatch)
    spec = r.create_job_manifest(r._build_jobs()[0],
                                 total_jobs=1)["spec"]["template"]["spec"]
    assert [c["name"] for c in spec["containers"]] == [
        MAIN_CONTAINER_NAME, pod_upload.UPLOADER_CONTAINER, pod_upload.AGENT_CONTAINER]

def test_a_job_pod_tolerates_the_campaign_node_taint_itself(monkeypatch):
    """The pod itself must carry it, not whatever admits it.

    A deployment that taints its campaign nodes depends on this toleration to schedule at
    all, and the failure mode if it goes missing is silent -- pods that never place, rather
    than an error -- so it is pinned here."""
    from robovast.execution.cluster_execution.node_placement import CAMPAIGN_NODE_TOLERATIONS

    m = _job_manifest(_runner(monkeypatch))
    tolerations = m["spec"]["template"]["spec"].get("tolerations") or []
    for expected in CAMPAIGN_NODE_TOLERATIONS:
        assert dict(expected) in tolerations, f"job pod must tolerate {expected}"


def test_the_toleration_is_not_duplicated(monkeypatch):
    """Additive and idempotent: rendering twice must not accumulate copies of the same
    toleration."""
    m = _job_manifest(_runner(monkeypatch))
    tolerations = m["spec"]["template"]["spec"].get("tolerations") or []
    assert len(tolerations) == len({tuple(sorted(t.items())) for t in tolerations})


def test_a_probe_asks_the_scenario_runner_to_report_on_itself(monkeypatch):
    """`--tick-log` is what gives the scenario container its only guard, and the probe is the
    run that needs it: its measurement decides the allocation every later run gets."""
    from robovast.execution.cluster_execution.kubernetes_backend import (SCENARIO_PARAMS_ENV,
                                                                        TICK_LOG_FLAG,
                                                                        probe_manifest)

    r = _runner(monkeypatch)
    base = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    probe = probe_manifest(base, job_name="probe-n1", params_file="/config/p.yaml",
                           output_dir="/out/_calibration/n1",
                           display_name="calibration probe · n1")
    main = probe["spec"]["template"]["spec"]["containers"][0]
    params = next(e for e in main["env"] if e["name"] == SCENARIO_PARAMS_ENV)
    assert TICK_LOG_FLAG in params["value"]


def test_a_probe_keeps_every_container_out_of_the_run_tree(monkeypatch):
    """Three variables name where a job writes, and a sidecar's per-run artifacts resolve against
    the third: a simulator's recording lands under ``RUN_OUTPUT_DIR``, and a probe that inherited
    the job's value put the probe's records into a real run directory -- a campaign result no
    trial produced. Every container, because the sidecars are the ones that write per run."""
    from robovast.execution.cluster_execution.kubernetes_backend import probe_manifest

    r = _runner(monkeypatch)
    base = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    probe = probe_manifest(base, job_name="probe-n1", params_file="/config/p.yaml",
                           output_dir="/out/_calibration/n1",
                           display_name="calibration probe · n1")
    spec = probe["spec"]["template"]["spec"]
    containers = list(spec.get("containers") or []) + list(spec.get("initContainers") or [])
    seen = set()
    for container in containers:
        for entry in container.get("env") or []:
            if entry["name"] in ("OUTPUT_DIR", "RUN_OUTPUT_DIR"):
                seen.add(entry["name"])
                assert entry["value"] == "/out/_calibration/n1", (container["name"], entry)
    assert seen == {"OUTPUT_DIR", "RUN_OUTPUT_DIR"}, "the base job must carry both to prove it"


def test_a_probe_derived_from_a_job_of_several_runs_still_names_its_run_directory(monkeypatch):
    """A job of several runs names no ``RUN_OUTPUT_DIR``; the probe derived from it is one run,
    so every container that has the job's ``OUTPUT_DIR`` gets the probe's directory as its run
    directory too, rather than writing the probe's records into the job's."""
    from robovast.execution.cluster_execution.kubernetes_backend import probe_manifest

    r = _runner(monkeypatch)
    base = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    for container in base["spec"]["template"]["spec"]["containers"]:
        container["env"] = [e for e in container.get("env") or []
                            if e.get("name") != "RUN_OUTPUT_DIR"]
    probe = probe_manifest(base, job_name="probe-n1", params_file="/config/p.yaml",
                           output_dir="/out/_calibration/n1",
                           display_name="calibration probe · n1")
    for container in probe["spec"]["template"]["spec"]["containers"]:
        env = _env_dict(container)
        if "OUTPUT_DIR" in env:
            assert env["RUN_OUTPUT_DIR"] == "/out/_calibration/n1", container["name"]


def test_a_campaign_run_is_not_asked_to(monkeypatch):
    """Per-tick instrumentation on the trial's hot path, so every run paying for it is a cost
    with no reader: only the probe's file is ever read."""
    from robovast.execution.cluster_execution.kubernetes_backend import (SCENARIO_PARAMS_ENV,
                                                                        TICK_LOG_FLAG)

    r = _runner(monkeypatch)
    manifest = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    main = manifest["spec"]["template"]["spec"]["containers"][0]
    values = [e.get("value", "") for e in main["env"] if e["name"] == SCENARIO_PARAMS_ENV]
    assert TICK_LOG_FLAG not in " ".join(values)


def test_a_campaigns_own_scenario_flags_survive_the_probe(monkeypatch):
    """Appended, not assigned: a campaign passing flags of its own would otherwise have them
    replaced on the one run whose behaviour must match the others'."""
    from robovast.execution.cluster_execution.kubernetes_backend import (SCENARIO_PARAMS_ENV,
                                                                        TICK_LOG_FLAG,
                                                                        probe_manifest)

    r = _runner(monkeypatch, execution={"log_tree": True})
    base = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    probe = probe_manifest(base, job_name="p", params_file="/config/p.yaml", output_dir="/out/x",
                           display_name="calibration probe · n1")
    main = probe["spec"]["template"]["spec"]["containers"][0]
    value = next(e["value"] for e in main["env"] if e["name"] == SCENARIO_PARAMS_ENV)
    assert TICK_LOG_FLAG in value and "-t" in value


#: What composition adds to a roqsim configuration: the simulator streams its recording leaves
#: out, here none.
_COMPOSED = {"recording": {"ros2": {"left_out": []}}}


def _stepped_with_baked_default(world="worlds/default.yaml"):
    """A stepped execution block as composition leaves it.

    ``_backend_env`` is what ``apply_backend`` bakes in: the backend's contribution computed
    ONCE, from the campaign's own ``sim:`` block. Present here because it is the thing a
    per-configuration axis has to win over -- without it in the fixture, a test cannot tell
    a delivered cell world from an absent one.
    """
    return {"mode": "base", "_backend_env": {"ROQSIM_WORLD": f"/config/{world}"},
            **_STEPPED_SHAPE}


def test_a_stepped_cells_own_world_reaches_the_container_that_runs_it(monkeypatch):
    """The delivery check, not the composition one.

    Under the stepped shape there is no simulation sidecar: the simulator runs in the main
    container, and the backend hands it the cell's world through the environment rather than
    argv. So the main container's env is the only place a per-configuration ``sim:`` axis can
    arrive, and this asserts it arrives there -- distinct per cell, and beating the
    campaign-level default baked in at composition.

    Everything upstream of this was already correct and tested: the resolved override
    document, the per-job overlay, the recorded ``sim.config``. That is exactly why the gap
    survived -- a sweep whose cells all ran the campaign's default world reported success at
    every layer a caller can read.
    """
    configs = [{"name": "depot", "sim": {"config": "worlds/depot.yaml"}, **_COMPOSED},
               {"name": "warehouse", "sim": {"config": "worlds/warehouse.yaml"}, **_COMPOSED}]
    r = _runner(monkeypatch, execution=_stepped_with_baked_default(), configs=configs)

    worlds = {}
    for job in r._build_jobs():
        manifest = r.create_job_manifest(job, total_jobs=2)
        spec = manifest["spec"]["template"]["spec"]
        # The premise of the shape: no separate simulator container to deliver it to --
        # the pod's other regular containers only deliver what it wrote.
        assert [c["name"] for c in spec["containers"]][1:] == [
            pod_upload.UPLOADER_CONTAINER, pod_upload.AGENT_CONTAINER]
        env = _env_dict(_main_of(manifest))
        worlds[job.first.config_name] = env["ROQSIM_WORLD"]

    assert worlds == {"depot": "/config/worlds/depot.yaml",
                      "warehouse": "/config/worlds/warehouse.yaml"}


def test_the_stepped_worlds_env_is_stated_once_per_name(monkeypatch):
    """One entry per name in the rendered manifest.

    The campaign-level contribution names ``ROQSIM_WORLD`` too, with the campaign's default.
    Appending the cell's value would leave two entries and let ordering decide, which is
    fragile and unreadable in `kubectl get job -o yaml` (see also ``scenario_env``).
    """
    configs = [{"name": "warehouse", "sim": {"config": "worlds/warehouse.yaml"}, **_COMPOSED}]
    r = _runner(monkeypatch, execution=_stepped_with_baked_default(), configs=configs)
    job = r._build_jobs()[0]
    env = _main_of(r.create_job_manifest(job, total_jobs=1))["env"]
    assert [e["name"] for e in env].count("ROQSIM_WORLD") == 1


def test_a_ros_shape_leaves_the_main_containers_world_alone(monkeypatch):
    """The other half of the condition: with a simulation sidecar, the world belongs there.

    The sidecar path already delivered correctly, so this pins that the fix did not reach
    across and start writing a simulator's world into the scenario container as well.
    """
    configs = [{"name": "depot", "sim": {"config": "worlds/depot.yaml"}, **_COMPOSED}]
    execution = {"_backend_env": {"ROQSIM_WORLD": "/config/worlds/default.yaml"}, **_ROS_SHAPE}
    r = _runner(monkeypatch, execution=execution, configs=configs)
    job = r._build_jobs()[0]
    manifest = r.create_job_manifest(job, total_jobs=1)
    main = _env_dict(_main_of(manifest))
    assert main["ROQSIM_WORLD"] == "/config/worlds/default.yaml"


def test_the_roqsim_control_socket_reaches_both_containers_on_a_shared_mount(monkeypatch):
    """The ROS shape runs ``roqsim sim`` in the simulation sidecar and the scenario in the main
    container; the scenario reaches the simulator over its control socket, so both are told the
    same URI and both mount the directory it names."""
    import pytest
    from importlib.metadata import entry_points

    from robovast.common.execution import IPC_DIR
    from robovast.common.simulators import SIMULATOR_GROUP, apply_backend

    if "roqsim" not in {ep.name for ep in entry_points().select(group=SIMULATOR_GROUP)}:
        pytest.skip("the 'roqsim' extra is not installed")
    execution = apply_backend({"mode": "ros2", "containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"backend": "roqsim", "config": "pkg:world", "image": "img:sim"}}})
    r = _runner(monkeypatch, execution=execution,
                configs=[{"name": "cfgA", "sim": {"config": "pkg:world"}, **_COMPOSED}])
    manifest = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)

    uri = f"ipc://{IPC_DIR}/roqsim-control.sock"
    for container in (_main_of(manifest), _sidecar(manifest, "simulation")):
        assert _env_dict(container)["ROQSIM_CONTROL"] == uri
        assert IPC_DIR in {m["mountPath"] for m in container["volumeMounts"]}


def test_each_job_tells_its_recorder_which_simulator_streams_to_leave_out(monkeypatch):
    """The streams composition froze into a configuration reach that configuration's recorder,
    in the main container where it runs, and a configuration composed without the answer is
    refused rather than recording what it exists to leave out."""
    import pytest
    from importlib.metadata import entry_points

    from robovast.common.errors import CampaignConfigError
    from robovast.common.simulators import SIMULATOR_GROUP, apply_backend

    if "roqsim" not in {ep.name for ep in entry_points().select(group=SIMULATOR_GROUP)}:
        pytest.skip("the 'roqsim' extra is not installed")
    execution = apply_backend({"mode": "ros2", "containers": {
        "scenario": {"image": "img:scenario"},
        "simulation": {"backend": "roqsim", "config": "pkg:world", "image": "img:sim"}}})
    camera = {"topic": "/oakd/rgb/preview/image_raw", "type": "sensor_msgs/msg/Image"}
    r = _runner(monkeypatch, execution=execution,
                configs=[{"name": "cfgA", "sim": {"config": "pkg:world"},
                          "recording": {"ros2": {"left_out": [camera]}}}])
    manifest = r.create_job_manifest(r._build_jobs()[0], total_jobs=1)
    assert _env_dict(_main_of(manifest))["RECORD_LEFT_OUT"] == camera["topic"]

    unasked = _runner(monkeypatch, execution=execution,
                      configs=[{"name": "cfgA", "sim": {"config": "pkg:world"}}])
    with pytest.raises(CampaignConfigError, match="composed without asking"):
        unasked.create_job_manifest(unasked._build_jobs()[0], total_jobs=1)
