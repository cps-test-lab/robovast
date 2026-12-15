# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""Setup and upgrade refuse storage that is not where the operator put it.

Two shapes would otherwise report success while the deployment's data is somewhere else:

* a node-local path under a disk that is not mounted. A ``DirectoryOrCreate`` hostPath there
  is created by the kubelet on the node's root filesystem, and the service starts on an empty
  registry and empty results;
* a claim nothing binds. A class with no provisioner and one pre-created volume binds one of
  the deployment's claims and leaves the others ``Pending`` for ever.
"""

from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import mock

import pytest
from kubernetes import client
from kubernetes.client.rest import ApiException

from robovast.execution.cluster_execution import (buildkitd_deploy, cluster_setup, data_paths,
                                                  registry_deploy, service_deploy)
from robovast.execution.cluster_execution.cluster_setup import setup_server
from robovast.execution.cluster_execution.node_placement import \
    labeled_nodes as _REAL_LABELED
from robovast.execution.cluster_execution.node_placement import \
    resolve_placement as _REAL_RESOLVE


# -- fixtures ------------------------------------------------------------------------------


@pytest.fixture(name="setup_stubs")
def _setup_stubs(monkeypatch):
    """Everything ``setup_server`` touches that is not storage, stubbed."""
    from robovast.execution.cluster_execution import (image_warm, node_governor,
                                                      node_placement, tailnet_deploy)

    monkeypatch.setattr(image_warm, "warm_family_images", lambda *a, **k: [])
    monkeypatch.setattr(service_deploy, "read_service_config_from_cluster",
                        lambda *a, **k: (None, None))
    monkeypatch.setattr(service_deploy, "deploy_service", mock.Mock())
    monkeypatch.setattr(service_deploy, "wait_for_service_ready", mock.Mock())
    monkeypatch.setattr(service_deploy, "published_host", lambda *a, **k: "")
    monkeypatch.setattr(service_deploy, "ensure_registry_htpasswd", lambda *a, **k: "")
    monkeypatch.setattr(service_deploy, "verify_store_pod_infrastructure",
                        lambda *a, **k: None)
    monkeypatch.setattr(service_deploy, "deployment_image_ref", lambda *a, **k: ("", False))
    monkeypatch.setattr(service_deploy, "running_image_digest", lambda *a, **k: "")
    for name in ("apply_controller_rbac", "ensure_nvidia_device_plugin"):
        monkeypatch.setattr(cluster_setup, name, mock.Mock())
    monkeypatch.setattr(cluster_setup, "apply_node_id_labels", mock.Mock(return_value={}))
    monkeypatch.setattr(cluster_setup, "apply_job_node_aliases", mock.Mock(return_value=None))
    monkeypatch.setattr(buildkitd_deploy, "apply_buildkitd", mock.Mock())
    monkeypatch.setattr(node_governor, "ensure_cpu_governor", mock.Mock(return_value=False))
    monkeypatch.setattr(tailnet_deploy, "ensure_tailnet", lambda *a, **k: "")
    monkeypatch.setattr(node_placement, "resolve_placement",
                        lambda core, label, **kw: node_placement.Placement(
                            "node-a", node_placement.label_selector(label), "auto"))
    monkeypatch.setattr(node_placement, "labeled_nodes", lambda core, label: [])
    config = mock.Mock()
    monkeypatch.setattr(cluster_setup, "get_cluster_config", lambda name: config)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return config


def _api_404():
    return ApiException(status=404, reason="Not Found")


class _Cluster:
    """A CoreV1Api and StorageV1Api in one, holding just what the storage checks read."""

    def __init__(self, *, missing=(), mount_roots=None, storage_classes=None, volumes=(),
                 claims=None, claim_events=None, stale_events=(), pending_reads=0,
                 token_failure=False, binding_modes=None):
        self.missing = set(missing)            # host paths that do not exist on the node
        self.stale_events = list(stale_events)  # (pod, volume, path) of an earlier pod
        self.pending_reads = pending_reads     # reads that find the probe still Pending
        self.token_failure = token_failure     # a FailedMount of a volume the probe does not own
        self.uids = {}
        self.consumer_pods = []                # pods the claim wait may find mounting a claim
        self.live_store = None                 # the registry Deployment's pod template
        self.service_path = ""                 # the workspaces hostPath the live service mounts
        self.purge_job = None                  # a cleanup's purge Job, while there is one
        self.nodes = {"node-a": {}, "node-b": {}}  # node -> labels; node-a has the larger disk
        self.patched = []                      # (node, labels) the placement wrote
        self.order = []                        # probes and label writes, as they happened
        self.mount_roots = mount_roots or {}   # host path -> mountinfo root field
        self.storage_classes = storage_classes or {}
        self.binding_modes = binding_modes or {}  # class -> volumeBindingMode, else Immediate
        self.volumes = list(volumes)
        self.claims = claims or {}             # name -> claim, as the API returns it
        self.claim_events = claim_events or {}
        self.orphans = set()                   # claims no Deployment of the deployment mounts
        self.pods = {}
        self.created_claims = []

    # pods -- the node probe
    def create_namespaced_pod(self, namespace, body, **_):
        name = body["metadata"]["name"]
        self.order.append(("probe", body["spec"].get("nodeName", "")))
        self.pods[name] = body
        self.uids[name] = f"uid-{len(self.uids) + 1}"
        return NS(metadata=NS(name=name, uid=self.uids[name]))

    def delete_namespaced_pod(self, name, namespace, **_):
        if self.pods.pop(name, None) is None:
            raise _api_404()

    def _anchors(self, body):
        return {v["name"]: v["hostPath"]["path"] for v in body["spec"]["volumes"]}

    def read_namespaced_pod(self, name, namespace, **_):
        if name not in self.pods:
            raise _api_404()
        body = self.pods[name]
        failed = [n for n, p in self._anchors(body).items() if p in self.missing]
        phase = "Pending" if failed or self.pending_reads > 0 else "Succeeded"
        self.pending_reads -= 1
        return NS(metadata=NS(name=name, namespace=namespace, uid=self.uids[name]),
                  spec=NS(node_name="node-a"),
                  status=NS(phase=phase, start_time=datetime.now(timezone.utc),
                            container_statuses=[], init_container_statuses=[],
                            conditions=[]))

    def read_namespaced_pod_log(self, name, namespace, **_):
        body = self.pods[name]
        lines = []
        for volume_name, path in self._anchors(body).items():
            lines.append(f"{volume_name} {self.mount_roots.get(path, '/')}")
        return "\n".join(lines) + "\n"

    def list_namespaced_event(self, namespace, field_selector="", **_):
        def selected(name, uid):
            return (f"involvedObject.name={name}" in field_selector
                    and ("involvedObject.uid=" not in field_selector
                         or f"involvedObject.uid={uid}" in field_selector))

        def failed_mount(name, uid, volume_name, message):
            return NS(reason="FailedMount", last_timestamp=datetime.now(timezone.utc),
                      event_time=None, first_timestamp=None,
                      metadata=NS(creation_timestamp=None),
                      involved_object=NS(kind="Pod", name=name, uid=uid),
                      message=f'MountVolume.SetUp failed for volume "{volume_name}" : {message}')

        items = []
        for name, volume_name, path in self.stale_events:
            if selected(name, "uid-old"):
                items.append(failed_mount(name, "uid-old", volume_name,
                                          f"hostPath type check failed: {path} is not a "
                                          f"directory"))
        for name, body in self.pods.items():
            uid = self.uids[name]
            if not selected(name, uid):
                continue
            if self.token_failure:
                items.append(failed_mount(name, uid, "kube-api-access-x2v7q",
                                          'object "default"/"kube-root-ca.crt" not registered'))
            for volume_name, path in self._anchors(body).items():
                if path in self.missing:
                    items.append(failed_mount(name, uid, volume_name,
                                              f"hostPath type check failed: {path} is not a "
                                              f"directory"))
        for claim, events in self.claim_events.items():
            if f"involvedObject.name={claim}" in field_selector:
                items.extend(events)
        return NS(items=items)

    # the registry Deployment, when one is live; the service's mounts every claim but orphans
    def read_namespaced_deployment(self, name, namespace, **_):
        if name == "robovast-service" and self.service_path:
            volume = NS(name="workspaces-data", host_path=NS(path=self.service_path),
                        persistent_volume_claim=None)
            return NS(spec=NS(template=NS(spec=NS(volumes=[volume], node_selector=None))))
        if name == "robovast-service" and self.claims:
            volumes = [NS(persistent_volume_claim=NS(claim_name=claim))
                       for claim in self.claims if claim not in self.orphans]
            return NS(spec=NS(template=NS(spec=NS(volumes=volumes))))
        if name != "robovast" or self.live_store is None:
            raise _api_404()
        return NS(spec=NS(template=self.live_store))

    # the service Deployment -- never ready while a claim is unbound
    def read_namespaced_deployment_status(self, name, namespace, **_):
        return NS(spec=NS(replicas=1), metadata=NS(generation=2),
                  status=NS(ready_replicas=0, observed_generation=2, updated_replicas=0,
                            replicas=1, available_replicas=0))

    def list_namespaced_pod(self, namespace, **_):
        return NS(items=list(self.consumer_pods))

    # nodes -- the real placement rule reads and labels them
    def list_node(self, label_selector=None, **_):
        wanted = dict(p.split("=", 1) for p in (label_selector or "").split(",") if p)
        return NS(items=[
            NS(metadata=NS(name=name, labels=dict(labels)),
               spec=NS(unschedulable=False, taints=None),
               status=NS(conditions=[NS(type="Ready", status="True")],
                         allocatable={"ephemeral-storage":
                                      "500Gi" if name == "node-a" else "100Gi"}))
            for name, labels in sorted(self.nodes.items())
            if all(labels.get(k) == v for k, v in wanted.items())])

    def patch_node(self, name, body, **_):
        labels = body["metadata"]["labels"]
        self.patched.append((name, labels))
        self.order.append(("label", name))
        for key, value in labels.items():
            if value is None:
                self.nodes[name].pop(key, None)
            else:
                self.nodes[name][key] = value

    # the purge Job of a cleanup
    def read_namespaced_job_status(self, name, namespace, **_):
        if self.purge_job is None:
            raise _api_404()
        return self.purge_job

    # storage -- the claim checks
    def read_storage_class(self, name, **_):
        if name not in self.storage_classes:
            raise _api_404()
        return NS(metadata=NS(name=name), provisioner=self.storage_classes[name],
                  volume_binding_mode=self.binding_modes.get(name, "Immediate"))

    def list_persistent_volume(self, **_):
        return NS(items=self.volumes)

    def read_namespaced_persistent_volume_claim(self, name, namespace, **_):
        if name not in self.claims:
            raise _api_404()
        return self.claims[name]

    def list_namespaced_persistent_volume_claim(self, namespace, **_):
        return NS(items=list(self.claims.values()))


def _wire(monkeypatch, cluster):
    monkeypatch.setattr(client, "CoreV1Api", lambda *a, **k: cluster)
    monkeypatch.setattr(client, "StorageV1Api", lambda *a, **k: cluster)
    monkeypatch.setattr(client, "AppsV1Api", lambda *a, **k: cluster)
    monkeypatch.setattr(client, "BatchV1Api", lambda *a, **k: cluster)
    monkeypatch.setattr("robovast.execution.cluster_execution.kube_client.load_kube_config",
                        lambda *a, **k: None)


def _volume(name, size, storage_class="manual", claim_ref=None):
    return NS(metadata=NS(name=name),
              spec=NS(storage_class_name=storage_class, capacity={"storage": size},
                      access_modes=["ReadWriteOnce"], volume_mode="Filesystem",
                      claim_ref=claim_ref),
              status=NS(phase="Available"))


def _claim(name, storage_class, size, phase="Pending"):
    return NS(metadata=NS(name=name),
              spec=NS(storage_class_name=storage_class,
                      resources=NS(requests={"storage": size})),
              status=NS(phase=phase))


def _setup_with_root(root="/srv/data"):
    placements = data_paths.resolve({}, data_root=root)
    service_kwargs = {
        "workspaces_storage_path": placements["workspaces"].path,
        "workspaces_storage_class": "",
        "registry_storage_path": placements["registry"].path,
        "registry_storage_class": "",
    }
    buildkit_kwargs = {"storage_path": placements["buildkit"].path, "storage_class": ""}
    setup_server(config_name="rke2", namespace="default", service_kwargs=service_kwargs,
                 buildkit_kwargs=buildkit_kwargs, data_root=root)


# -- case 1: a node-local path whose disk is not there -------------------------------------


def test_setup_refuses_a_data_root_that_is_not_on_the_data_node(setup_stubs, monkeypatch):
    """The kubelet would create /srv/data/* on the root disk; setup names the node instead."""
    cluster = _Cluster(missing={"/srv/data"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_with_root("/srv/data")

    message = str(raised.value)
    assert "node-a" in message and "/srv/data" in message
    assert "mount" in message
    assert "with --data-node" in message
    service_deploy.deploy_service.assert_not_called()
    setup_stubs.setup_cluster.assert_not_called()


def test_setup_refuses_a_stated_path_that_does_not_exist(setup_stubs, monkeypatch):
    """A --*-path names the directory itself, so the directory itself has to be there."""
    cluster = _Cluster(missing={"/mnt/cache/buildkit"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        setup_server(config_name="rke2", namespace="default",
                     buildkit_kwargs={"storage_path": "/mnt/cache/buildkit",
                                      "storage_class": ""})

    assert "/mnt/cache/buildkit" in str(raised.value)
    assert "node-a" in str(raised.value)
    assert "with --buildkit-node" in str(raised.value)
    buildkitd_deploy.apply_buildkitd.assert_not_called()


def test_setup_creates_the_tenant_directories_under_an_existing_root(setup_stubs, monkeypatch):
    cluster = _Cluster(mount_roots={"/srv/data": "/"})
    _wire(monkeypatch, cluster)

    _setup_with_root("/srv/data")

    service_deploy.deploy_service.assert_called_once()
    buildkitd_deploy.apply_buildkitd.assert_called_once()


@pytest.mark.parametrize("volume", [
    lambda p: service_deploy.workspaces_volume(p),
    lambda p: service_deploy.results_volume(p),
    lambda p: registry_deploy.registry_volume(p),
    lambda p: buildkitd_deploy.buildkitd_volume(p),
])
def test_a_pod_never_creates_a_path_the_operator_placed(volume):
    """After a reboot before the mount, the pod fails visibly instead of writing beside it."""
    assert volume("/srv/data/x")["hostPath"]["type"] == "Directory"


@pytest.mark.parametrize("volume", [
    lambda: service_deploy.workspaces_volume(),
    lambda: service_deploy.results_volume(),
    lambda: registry_deploy.registry_volume(),
    lambda: buildkitd_deploy.buildkitd_volume(),
])
def test_the_default_directories_are_still_created_on_a_fresh_node(volume):
    assert volume()["hostPath"]["type"] == "DirectoryOrCreate"


def test_setup_with_no_paths_runs_no_probe(setup_stubs, monkeypatch):
    cluster = _Cluster()
    _wire(monkeypatch, cluster)

    setup_server(config_name="rke2", namespace="default")

    assert cluster.pods == {}
    service_deploy.deploy_service.assert_called_once()


# -- case 2: claims nothing binds ----------------------------------------------------------


def test_setup_refuses_more_claims_than_static_volumes(setup_stubs, monkeypatch):
    """One pre-created volume behind a class with no provisioner binds one claim of two."""
    cluster = _Cluster(storage_classes={"manual": "kubernetes.io/no-provisioner"},
                       volumes=[_volume("pv-big", "600Gi")])
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        setup_server(config_name="rke2", namespace="default",
                     service_kwargs={"workspaces_storage_class": "manual",
                                     "workspaces_storage_path": ""})

    message = str(raised.value)
    assert "manual" in message
    assert service_deploy.WORKSPACES_VOLUME_NAME in message
    assert service_deploy.RESULTS_VOLUME_NAME in message
    service_deploy.deploy_service.assert_not_called()
    setup_stubs.setup_cluster.assert_not_called()


def test_setup_accepts_one_static_volume_per_claim(setup_stubs, monkeypatch):
    cluster = _Cluster(storage_classes={"manual": "kubernetes.io/no-provisioner"},
                       volumes=[_volume("pv-small", "50Gi"), _volume("pv-big", "600Gi")])
    _wire(monkeypatch, cluster)

    setup_server(config_name="rke2", namespace="default",
                 service_kwargs={"workspaces_storage_class": "manual",
                                 "workspaces_storage_path": ""})

    service_deploy.deploy_service.assert_called_once()


def test_a_volume_reserved_for_a_claim_counts_for_that_claim_only(setup_stubs, monkeypatch):
    """A ``claimRef`` reserves a volume for one claim; it counts for it and for no other."""
    results = NS(name=service_deploy.RESULTS_VOLUME_NAME, namespace="default")
    cluster = _Cluster(storage_classes={"manual": "kubernetes.io/no-provisioner"},
                       volumes=[_volume("pv-small", "50Gi"),
                                _volume("pv-big", "600Gi", claim_ref=results)])
    _wire(monkeypatch, cluster)

    setup_server(config_name="rke2", namespace="default",
                 service_kwargs={"workspaces_storage_class": "manual",
                                 "workspaces_storage_path": ""})
    service_deploy.deploy_service.assert_called_once()

    elsewhere = NS(name=service_deploy.RESULTS_VOLUME_NAME, namespace="other")
    cluster = _Cluster(storage_classes={"manual": "kubernetes.io/no-provisioner"},
                       volumes=[_volume("pv-small", "50Gi"),
                                _volume("pv-big", "600Gi", claim_ref=elsewhere)])
    _wire(monkeypatch, cluster)
    with pytest.raises(RuntimeError, match="manual"):
        setup_server(config_name="rke2", namespace="default",
                     service_kwargs={"workspaces_storage_class": "manual",
                                     "workspaces_storage_path": ""})


def test_a_claim_left_pending_fails_the_wait_naming_class_size_and_reason(monkeypatch):
    """Setup's readiness wait reports the claim, not a pod that 'was not ready'."""
    event = NS(reason="ProvisioningFailed", message="no capacity left in pool example",
               last_timestamp=datetime.now(timezone.utc), event_time=None,
               first_timestamp=None, metadata=NS(creation_timestamp=None))
    cluster = _Cluster(
        claims={"workspaces-data": _claim("workspaces-data", "fast", "20Gi", "Bound"),
                "results-data": _claim("results-data", "fast", "500Gi")},
        claim_events={"results-data": [event]})
    _wire(monkeypatch, cluster)
    monkeypatch.setattr("time.sleep", lambda s: None)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))

    with pytest.raises(RuntimeError) as raised:
        service_deploy.wait_for_service_ready("default")

    message = str(raised.value)
    assert "results-data" in message and "fast" in message and "500Gi" in message
    assert "no capacity left in pool example" in message
    assert "workspaces-data" not in message


def test_an_upgrade_reports_a_claim_left_pending(monkeypatch):
    cluster = _Cluster(claims={"robovast-buildkitd": _claim("robovast-buildkitd", "fast",
                                                            "200Gi")})
    _wire(monkeypatch, cluster)
    monkeypatch.setattr("time.sleep", lambda s: None)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))

    with pytest.raises(RuntimeError) as raised:
        service_deploy.wait_for_rollout("default")

    assert "robovast-buildkitd" in str(raised.value) and "200Gi" in str(raised.value)


# -- the rule every tenant shares ----------------------------------------------------------


def test_under_a_root_the_root_must_exist_and_the_tenant_directories_are_made():
    placed = data_paths.resolve({}, data_root="/srv/data")
    paths = {name: p.path for name, p in placed.items()}
    anchors = data_paths.node_anchors(paths, data_root="/srv/data")
    assert {(a.path, a.create) for a in anchors} == {
        ("/srv/data", "workspaces"), ("/srv/data", "results"), ("/srv/data", "registry"),
        ("/srv/data", "buildkit")}


def test_a_named_path_must_exist_itself_and_nothing_is_made_in_it():
    anchors = data_paths.node_anchors({"registry": "/mnt/images"})
    assert anchors == [data_paths.Anchor("registry", "/mnt/images", "")]


def test_the_defaults_need_no_check():
    defaults = {t.name: t.default_path for t in data_paths.TENANTS}
    assert data_paths.node_anchors(defaults) == []


def test_the_purge_job_never_creates_a_placed_directory():
    from robovast.execution.cluster_execution.data_purge import purge_manifest

    manifest = purge_manifest("default", ["/srv/data/results",
                                          data_paths.DEFAULT_RESULTS_HOST_PATH])
    types = [v["hostPath"]["type"] for v in manifest["spec"]["template"]["spec"]["volumes"]]
    assert types == ["Directory", "DirectoryOrCreate"]


# -- only the probe's own events, of the volumes it owns -----------------------------------


@pytest.fixture(name="clock")
def _clock(monkeypatch):
    ticks = iter(range(0, 100_000, 5))
    monkeypatch.setattr("time.monotonic", lambda: next(ticks))


def test_an_event_of_an_earlier_probe_does_not_refuse_this_one(setup_stubs, monkeypatch, clock):
    """An earlier setup's probe left a FailedMount for anchor-0; this one mounts and succeeds."""
    cluster = _Cluster(stale_events=[("robovast-storage-check", "anchor-0", "/srv/data")],
                       pending_reads=2)
    _wire(monkeypatch, cluster)

    _setup_with_root("/srv/data")

    service_deploy.deploy_service.assert_called_once()


def test_a_volume_the_probe_does_not_own_does_not_hide_a_missing_path(setup_stubs, monkeypatch,
                                                                       clock):
    """A failed mount of the token volume comes first; the missing anchor is still named."""
    cluster = _Cluster(missing={"/srv/data"}, token_failure=True)
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_with_root("/srv/data")

    assert "/srv/data does not exist on node node-a" in str(raised.value)


def test_a_trailing_slash_does_not_make_a_default_path_placed():
    path = data_paths.DEFAULT_WORKSPACES_HOST_PATH + "/"
    assert data_paths.host_path_type(path) == "DirectoryOrCreate"


def test_the_probe_quotes_the_directory_it_creates():
    from robovast.execution.cluster_execution import storage_checks

    anchors = data_paths.node_anchors({"workspaces": "/srv/my ws",
                                       "results": "/srv/my ws-results"}, data_root="")
    manifest = storage_checks._probe_manifest("default", anchors, "node-a")
    command = manifest["spec"]["containers"][0]["command"][2]
    assert "mkdir -p '/anchor/1/my ws-results'" in command


class _PurgeCore:
    """The job's pod and the events the kubelet recorded, for the purge's mount check."""

    def __init__(self, events):
        self.events = events

    def list_namespaced_pod(self, namespace, label_selector="", **_):
        return NS(items=[NS(metadata=NS(name="robovast-purge-abcde", uid="uid-now"))])

    def list_namespaced_event(self, namespace, field_selector="", **_):
        return NS(items=[e for e in self.events
                         if "involvedObject.uid=" not in field_selector
                         or f"involvedObject.uid={e.involved_object.uid}" in field_selector])


def _purge_event(volume, uid="uid-now"):
    return NS(reason="FailedMount", involved_object=NS(name="robovast-purge-abcde", uid=uid),
              message=f'MountVolume.SetUp failed for volume "{volume}" : hostPath type check '
                      f'failed: /srv/data/results is not a directory')


@pytest.mark.parametrize("events, refused", [
    ([_purge_event("target-0")], "/srv/data/results"),
    ([_purge_event("kube-api-access-x2v7q")], ""),
    ([_purge_event("target-0", uid="uid-old")], ""),
    ([_purge_event("kube-api-access-x2v7q"), _purge_event("target-0")], "/srv/data/results"),
])
def test_the_purge_reads_only_its_own_pod_and_volumes(monkeypatch, events, refused):
    from robovast.execution.cluster_execution import data_purge

    monkeypatch.setattr(client, "CoreV1Api", lambda *a, **k: _PurgeCore(events))
    path, _message = data_purge._refused_mount("default", ["/srv/data/results"])
    assert path == refused


def test_a_purge_that_cannot_mount_says_the_job_finishes_it_not_a_re_run(monkeypatch):
    """Cleanup has removed what named the paths, so a re-run would empty nothing."""
    from robovast.execution.cluster_execution import data_purge

    batch = mock.Mock()
    batch.read_namespaced_job_status.return_value = NS(status=NS(succeeded=0, failed=0))
    monkeypatch.setattr(client, "BatchV1Api", lambda *a, **k: batch)
    monkeypatch.setattr("robovast.execution.cluster_execution.kube_client.load_kube_config",
                        lambda *a, **k: None)
    monkeypatch.setattr(data_purge, "_refused_mount", lambda ns, paths: (
        "/srv/data/results", "hostPath type check failed: /srv/data/results is not a directory"))
    monkeypatch.setattr("time.sleep", lambda s: None)

    with pytest.raises(RuntimeError) as raised:
        data_purge.purge_node_paths("default", ["/srv/data/results"], {"robovast/data": "true"})

    message = str(raised.value)
    assert "/srv/data/results" in message and "once the disk is mounted" in message
    assert "re-run cleanup with --delete-data" not in message


# -- a registry on a node directory beside workspaces on a class ---------------------------


@pytest.fixture(name="real_rule")
def _real_rule(monkeypatch, setup_stubs):
    """Placement as setup decides it: the real rule where nothing is node-local, a node else."""
    from robovast.execution.cluster_execution import node_placement

    def resolve(core, label, **kw):
        if not kw.get("node_local", True):
            return _REAL_RESOLVE(core, label, **kw)
        return node_placement.Placement("node-a", node_placement.label_selector(label), "auto")

    monkeypatch.setattr(node_placement, "resolve_placement", resolve)
    return setup_stubs


def _setup_registry_on_root_workspaces_on_class():
    placements = data_paths.resolve({"workspaces_class": "fast"}, data_root="/srv/data")
    setup_server(config_name="rke2", namespace="default", data_root="/srv/data",
                 service_kwargs={
                     "workspaces_storage_class": placements["workspaces"].storage_class,
                     "workspaces_storage_path": "",
                     "registry_storage_path": placements["registry"].path,
                     "registry_storage_class": ""},
                 buildkit_kwargs={"storage_class": "fast", "storage_path": ""})


def test_a_registry_root_beside_classed_workspaces_is_checked(real_rule, monkeypatch):
    cluster = _Cluster(missing={"/srv/data"}, storage_classes={"fast": "example.com/csi"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_registry_on_root_workspaces_on_class()

    assert "/srv/data does not exist on node node-a" in str(raised.value)
    assert "registry" in str(raised.value)
    real_rule.setup_cluster.assert_not_called()


def test_the_registry_is_pinned_and_the_service_is_not(real_rule, monkeypatch):
    from robovast.execution.cluster_execution import node_placement

    cluster = _Cluster(storage_classes={"fast": "example.com/csi"})
    _wire(monkeypatch, cluster)

    _setup_registry_on_root_workspaces_on_class()

    labels = real_rule.setup_cluster.call_args.kwargs["control_node_labels"]
    assert labels == node_placement.label_selector(node_placement.DATA_NODE_LABEL)
    assert service_deploy.deploy_service.call_args.kwargs["node_selector"] == {}
    assert cluster.uids, "the probe ran on the data node"


def test_a_claim_waiting_for_an_unschedulable_pod_reports_the_pod(monkeypatch):
    """WaitForFirstConsumer: the claim is Pending because its pod has nowhere to go."""
    event = NS(reason="WaitForFirstConsumer",
               message="waiting for first consumer to be created before binding",
               last_timestamp=datetime.now(timezone.utc), event_time=None,
               first_timestamp=None, metadata=NS(creation_timestamp=None))
    cluster = _Cluster(claims={"workspaces-data": _claim("workspaces-data", "local", "20Gi")},
                       claim_events={"workspaces-data": [event]},
                       storage_classes={"local": "kubernetes.io/no-provisioner"},
                       binding_modes={"local": "WaitForFirstConsumer"})
    cluster.consumer_pods = [NS(
        metadata=NS(name="robovast-service-7d9f"),
        spec=NS(volumes=[NS(persistent_volume_claim=NS(claim_name="workspaces-data"))]),
        status=NS(conditions=[NS(type="PodScheduled", status="False", reason="Unschedulable",
                                 message="0/3 nodes are available: 3 node(s) didn't match "
                                         "Pod's node affinity/selector.")]))]
    _wire(monkeypatch, cluster)
    monkeypatch.setattr("time.sleep", lambda s: None)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))

    with pytest.raises(RuntimeError) as raised:
        service_deploy.wait_for_service_ready("default")

    message = str(raised.value)
    assert "robovast-service-7d9f" in message
    assert "didn't match Pod's node affinity/selector" in message
    assert "PersistentVolume per claim" not in message


def test_a_claim_nothing_mounts_any_more_is_not_waited_for(monkeypatch):
    """Cleanup keeps the claims; one an earlier layout left does not block the next setup."""
    from robovast.execution.cluster_execution import storage_checks
    cluster = _Cluster(claims={"workspaces-data": _claim("workspaces-data", "fast", "20Gi",
                                                         "Bound"),
                               "results-data": _claim("results-data", "local", "500Gi")})
    cluster.orphans = {"results-data"}
    _wire(monkeypatch, cluster)
    monkeypatch.setattr("time.sleep", lambda s: None)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))

    storage_checks.wait_for_claims_bound(cluster, "default")


def test_an_immediate_claim_reports_its_own_reason_not_its_blocked_pod(monkeypatch):
    """An unbound Immediate claim keeps its pod unscheduled; the claim's event says why."""
    event = NS(reason="ProvisioningFailed", message="no capacity left in pool example",
               last_timestamp=datetime.now(timezone.utc), event_time=None,
               first_timestamp=None, metadata=NS(creation_timestamp=None))
    cluster = _Cluster(claims={"results-data": _claim("results-data", "fast", "500Gi")},
                       claim_events={"results-data": [event]},
                       storage_classes={"fast": "example.com/csi"})
    cluster.consumer_pods = [NS(
        metadata=NS(name="robovast-service-7d9f"),
        spec=NS(volumes=[NS(persistent_volume_claim=NS(claim_name="results-data"))]),
        status=NS(conditions=[NS(type="PodScheduled", status="False", reason="Unschedulable",
                                 message="0/3 nodes are available: pod has unbound immediate "
                                         "PersistentVolumeClaims.")]))]
    _wire(monkeypatch, cluster)
    monkeypatch.setattr("time.sleep", lambda s: None)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))

    with pytest.raises(RuntimeError) as raised:
        service_deploy.wait_for_service_ready("default")

    message = str(raised.value)
    assert "ProvisioningFailed: no capacity left in pool example" in message
    assert "robovast-service-7d9f" not in message
    assert "WaitForFirstConsumer class binds once" not in message


# -- a named path that is a mount point; a registry setup would move -----------------------


def test_a_named_path_that_is_a_mount_point_is_refused(setup_stubs, monkeypatch):
    """An empty mount point passes a Directory check while its disk is not mounted."""
    cluster = _Cluster(mount_roots={"/mnt/images": "/"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        setup_server(config_name="rke2", namespace="default",
                     service_kwargs={"registry_storage_path": "/mnt/images",
                                     "registry_storage_class": "",
                                     "workspaces_storage_path": "",
                                     "workspaces_storage_class": ""})

    assert "--registry-path /mnt/images/registry" in str(raised.value)
    assert "what is in /mnt/images into /mnt/images/registry" in str(raised.value)
    setup_stubs.setup_cluster.assert_not_called()


def test_a_workspaces_mount_point_says_the_results_beside_it_move_too(setup_stubs, monkeypatch):
    """The results are derived beside the workspaces, so naming a new directory moves both."""
    cluster = _Cluster(mount_roots={"/mnt/ws": "/"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        setup_server(config_name="rke2", namespace="default",
                     service_kwargs={"workspaces_storage_path": "/mnt/ws",
                                     "workspaces_storage_class": "",
                                     "registry_storage_path": "",
                                     "registry_storage_class": ""})

    message = str(raised.value)
    assert "--workspaces-path /mnt/ws/workspaces" in message
    assert "the results from /mnt/ws-results into /mnt/ws/results" in message


def test_a_named_directory_inside_a_mount_is_accepted(setup_stubs, monkeypatch, caplog):
    """The layout the mount-point refusal asks for, accepted without a warning against it."""
    cluster = _Cluster(mount_roots={"/mnt/images/registry": "/registry"})
    _wire(monkeypatch, cluster)

    with caplog.at_level("WARNING"):
        setup_server(config_name="rke2", namespace="default",
                     service_kwargs={"registry_storage_path": "/mnt/images/registry",
                                     "registry_storage_class": "",
                                     "workspaces_storage_path": "",
                                     "workspaces_storage_class": ""})

    setup_stubs.setup_cluster.assert_called_once()
    assert "larger filesystem" not in caplog.text


def test_a_root_on_a_larger_filesystem_is_noted_in_agreement_with_what_it_holds():
    from robovast.execution.cluster_execution import storage_checks
    anchors = [data_paths.Anchor("registry", "/srv/data", "registry")]
    notes = storage_checks._not_their_own_filesystem(  # pylint: disable=protected-access
        "anchor-0 /srv/data\n", {"anchor-0": "/srv/data"}, "node-a", anchors)
    assert notes == ["/srv/data on node node-a is a directory of a larger filesystem, not one "
                     "of its own: if a disk is meant to be mounted there, it is not, and the "
                     "registry is going onto that larger filesystem."]


def test_an_unpinned_registry_setup_would_pin_is_refused_before_anything_changes(
        real_rule, monkeypatch):
    """A registry Deployment from before the pinning keeps its spec on re-apply."""
    from robovast.execution.cluster_execution import node_governor

    cluster = _Cluster(storage_classes={"fast": "example.com/csi"})
    cluster.live_store = NS(spec=NS(node_selector=None))
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_registry_on_root_workspaces_on_class()

    assert "kubectl delete deployment robovast" in str(raised.value)
    node_governor.ensure_cpu_governor.assert_not_called()
    cluster_setup.apply_node_id_labels.assert_not_called()
    assert cluster.uids == {}, "no probe ran, so no directory was made"


def test_a_registry_already_on_the_data_node_passes(real_rule, monkeypatch):
    from robovast.execution.cluster_execution import node_placement

    cluster = _Cluster(storage_classes={"fast": "example.com/csi"})
    cluster.live_store = NS(spec=NS(
        node_selector=node_placement.label_selector(node_placement.DATA_NODE_LABEL)))
    _wire(monkeypatch, cluster)

    _setup_registry_on_root_workspaces_on_class()

    real_rule.setup_cluster.assert_called_once()


# -- the storage is checked before setup labels a node or applies anything ------------------


@pytest.fixture(name="real_placement")
def _real_placement(monkeypatch, setup_stubs):
    """Setup with the real placement rule: it reads the nodes and writes their labels."""
    from robovast.execution.cluster_execution import node_placement

    monkeypatch.setattr(node_placement, "resolve_placement", _REAL_RESOLVE)
    monkeypatch.setattr(node_placement, "labeled_nodes", _REAL_LABELED)
    return setup_stubs


def _data_label():
    from robovast.execution.cluster_execution import node_placement
    return node_placement.DATA_NODE_LABEL


def test_a_refused_root_leaves_no_label_and_nothing_applied(real_placement, monkeypatch):
    from robovast.execution.cluster_execution import node_governor

    cluster = _Cluster(missing={"/srv/data"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_with_root("/srv/data")

    assert "/srv/data does not exist on node node-a" in str(raised.value)
    assert cluster.patched == [], "no placement label was written"
    node_governor.ensure_cpu_governor.assert_not_called()
    real_placement.setup_cluster.assert_not_called()


def test_the_label_is_written_after_the_probe_passed(real_placement, monkeypatch):
    cluster = _Cluster(mount_roots={"/srv/data": "/"})
    _wire(monkeypatch, cluster)

    _setup_with_root("/srv/data")

    assert cluster.nodes["node-a"].get(_data_label()) == "true"
    first_label = next(i for i, step in enumerate(cluster.order) if step[0] == "label")
    assert all(step[0] == "probe" for step in cluster.order[:first_label])
    assert cluster.order[0] == ("probe", "node-a")


def test_a_data_root_that_is_not_its_own_filesystem_is_refused(real_placement, monkeypatch):
    cluster = _Cluster(mount_roots={"/srv/data": "/srv/data"})
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_with_root("/srv/data")

    assert "--data-root /srv/data on node node-a is a directory of a larger filesystem" in \
        str(raised.value)
    assert cluster.patched == []


def test_the_probe_makes_tenant_directories_only_in_a_root_of_its_own():
    from robovast.execution.cluster_execution import storage_checks

    anchors = data_paths.node_anchors({"workspaces": "/srv/data/workspaces"},
                                      data_root="/srv/data")
    command = storage_checks._probe_manifest("default", anchors, "node-a")[
        "spec"]["containers"][0]["command"][2]
    assert 'if [ "$r" = / ]; then mkdir -p /anchor/0/workspaces; fi' in command


def test_a_rerun_checks_the_workspaces_it_recovers(real_placement, monkeypatch):
    """No path stated: the live service's directory is what the re-rendered pod mounts."""
    cluster = _Cluster(missing={"/srv/data/workspaces"})
    cluster.service_path = "/srv/data/workspaces"
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        setup_server(config_name="rke2", namespace="default")

    assert "/srv/data/workspaces does not exist on node node-a" in str(raised.value)
    assert cluster.patched == []


def test_an_upgrade_checks_the_workspaces_it_recovers(monkeypatch):
    from robovast.execution.cluster_execution import storage_checks

    cluster = _Cluster(missing={"/srv/data/workspaces"})
    cluster.service_path = "/srv/data/workspaces"
    cluster.nodes["node-b"][_data_label()] = "true"
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        storage_checks.check_found_storage("default")

    assert "/srv/data/workspaces does not exist on node node-b" in str(raised.value)


def _purge_job(succeeded=None, failed=None):
    volume = NS(host_path=NS(path="/srv/data/results"))
    return NS(status=NS(succeeded=succeeded, failed=failed),
              spec=NS(template=NS(spec=NS(volumes=[volume]))))


def test_setup_waits_for_a_pending_purge(real_placement, monkeypatch):
    cluster = _Cluster(mount_roots={"/srv/data": "/"})
    cluster.purge_job = _purge_job()
    _wire(monkeypatch, cluster)

    with pytest.raises(RuntimeError) as raised:
        _setup_with_root("/srv/data")

    assert "purge Job" in str(raised.value) and "/srv/data/results" in str(raised.value)
    assert cluster.order == [], "no probe and no label"


def test_a_finished_purge_does_not_hold_setup(real_placement, monkeypatch):
    cluster = _Cluster(mount_roots={"/srv/data": "/"})
    cluster.purge_job = _purge_job(succeeded=1)
    _wire(monkeypatch, cluster)

    _setup_with_root("/srv/data")

    real_placement.setup_cluster.assert_called_once()


def test_an_upgrade_accepts_a_results_directory_that_is_a_mount_point(monkeypatch):
    """The results follow the workspaces and are never named, so setup checks them through
    their parent; an upgrade holds them to the same rule rather than refusing what setup
    accepted."""
    from robovast.execution.cluster_execution import storage_checks

    cluster = _Cluster(mount_roots={"/srv/data/workspaces": "/workspaces",
                                    "/srv/data": "/data",
                                    "/srv/data/results": "/"})
    cluster.service_path = "/srv/data/workspaces"
    cluster.nodes["node-b"][_data_label()] = "true"
    _wire(monkeypatch, cluster)

    storage_checks.check_found_storage("default")
