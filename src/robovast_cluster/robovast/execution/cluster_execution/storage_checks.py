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

"""Refusing storage that is not where the operator put it.

Both checks here exist because the failure they catch reports success. A node-local
directory under a disk that is not mounted is a directory on the root filesystem, and the
service starts there on an empty registry and empty results. A claim nothing binds leaves the
pods that mount it ``Pending`` while the others run.

* :func:`check_node_anchors` runs one short pod on the node and checks that every directory
  the operator named is there, before anything mounts it. It creates the tenant directories
  under a root, so the pods can mount them as ``Directory`` (:func:`.data_paths.host_path_type`)
  and never create one themselves.
* :func:`refuse_unbindable_claims` reads, before any claim is created, whether a class with no
  provisioner has a volume for every claim it is about to receive.
* :func:`wait_for_claims_bound` is the bounded wait every setup and upgrade ends with, so a
  claim still not bound is reported with its class, size and the reason Kubernetes gives.

Everything is read from the Kubernetes API and from the node's kernel, never from what a
particular distribution or provisioner is known to do, so it holds on any cluster.
"""

import logging
import re
import shlex
import time

from . import data_paths

logger = logging.getLogger(__name__)

#: The probe pod's name. One at a time per namespace: setup is the only caller.
PROBE_NAME = "robovast-storage-check"

#: Busybox: the probe is a shell loop over ``mkdir`` and ``/proc/self/mountinfo``.
PROBE_IMAGE = "busybox:1.36"

#: How long the probe may take before setup says it does not know. A probe that cannot start
#: for a reason other than a missing path (an image pull, say) is reported with that reason.
PROBE_TIMEOUT_SECONDS = 120

#: How long a claim may stay unbound before setup or upgrade fails over it. Long enough for a
#: provisioner to create a volume and for a ``WaitForFirstConsumer`` claim to bind once its
#: pod is scheduled; a claim that has not bound by then is waiting for something that is
#: not coming.
CLAIM_BIND_TIMEOUT_SECONDS = 120

#: The provisioner Kubernetes documents for a class whose volumes are created by hand.
NO_PROVISIONER = "kubernetes.io/no-provisioner"


class StorageNotThere(RuntimeError):
    """A directory or a volume this deployment needs is not where it was put."""

    #: The message is the whole diagnosis; a traceback would only bury it.
    include_traceback = False


# -- node-local directories ----------------------------------------------------------------


def _probe_manifest(namespace, anchors, node):
    """The pod that checks *anchors* on *node*.

    Bound to the node by name rather than by the placement label: setup checks a node before
    it records its decision as that label, so a refused setup leaves no label behind.

    One volume per distinct anchor, each a ``Directory`` hostPath, so a missing anchor is a
    pod the kubelet refuses to start -- the check is the kubelet's own, and nothing is created
    outside a directory that already exists. Inside, the tenant directories are made and each
    anchor's mount is read back from ``/proc/self/mountinfo``: its root field is ``/`` exactly
    when the anchor is the root of a filesystem of its own.
    """
    paths = list(dict.fromkeys(a.path for a in anchors))
    volumes, mounts, lines = [], [], []
    for i, path in enumerate(paths):
        name, target = f"anchor-{i}", f"/anchor/{i}"
        volumes.append({"name": name, "hostPath": {"path": path, "type": "Directory"}})
        mounts.append({"name": name, "mountPath": target})
        lines.append(f"r=$(awk '$5 == \"{target}\" {{print $4}}' /proc/self/mountinfo)")
        lines.append(f'echo {name} "$r"')
        here = [a for a in anchors if a.path == path and a.create]
        for create in dict.fromkeys(a.create for a in here):
            mkdir = f"mkdir -p {shlex.quote(f'{target}/{create}')}"
            # Inside a --data-root only once it is a filesystem of its own: one that is not
            # is refused, and must not be left holding directories made on the one beneath.
            lines.append(f'if [ "$r" = / ]; then {mkdir}; fi'
                         if any(a.root for a in here) else mkdir)
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": PROBE_NAME, "namespace": namespace,
                     "labels": {"app": PROBE_NAME}},
        "spec": {
            "restartPolicy": "Never",
            # Whatever taints the node carries, the check has to run where the data goes.
            "tolerations": [{"operator": "Exists"}],
            "nodeName": node,
            "containers": [{"name": "check", "image": PROBE_IMAGE,
                            "command": ["sh", "-ec", "\n".join(lines)],
                            "volumeMounts": mounts}],
            "volumes": volumes,
        },
    }


def _delete_probe(core, namespace):
    from kubernetes.client.rest import ApiException  # pylint: disable=import-outside-toplevel
    try:
        core.delete_namespaced_pod(PROBE_NAME, namespace, grace_period_seconds=0)
    except ApiException as exc:
        if exc.status != 404:
            raise


def _listed(items):
    items = list(items)
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


def _tenants(anchors, path):
    return _listed(a.tenant for a in anchors if a.path == path)


def _go(tenants, plural, singular):
    """*plural* or *singular*, as the verb agrees with *tenants* (``workspaces`` is plural)."""
    return singular if tenants in ("registry", "buildkit") else plural


def _missing_message(node, path, tenants, node_flag):
    return (f"{path} does not exist on node {node}, where this deployment's {tenants} "
            f"{_go(tenants, 'go', 'goes')}. "
            f"If a disk belongs there, mount it; if it is on another node, name that node "
            f"with {node_flag}; otherwise create the directory on {node} "
            f"('mkdir -p {path}'). Then run setup again. Nothing was created: a directory "
            f"made in its place would put the data on the node's root filesystem.")


def found_anchors(settings) -> list:
    """The anchors for the node directories a live deployment mounts, as they are found.

    *settings* is what the recovery readers return (``workspaces_storage_path``,
    ``storage_path`` of the build daemon); the results are beside the workspaces. The rule is
    setup's (:func:`data_paths.node_anchors`), so an upgrade accepts what setup accepted: a
    directory found is checked as a named one -- it must exist and must not be a mount point
    itself -- but the results, which follow the workspaces and are never named, are checked
    through their parent. A default directory is not checked; the kubelet creates it.
    """
    workspaces = settings.get("workspaces_storage_path", "")
    return data_paths.node_anchors({
        "workspaces": workspaces,
        "results": (data_paths.derive_sibling(workspaces, "workspaces", "results")
                    if workspaces else ""),
        "buildkit": settings.get("storage_path", "")})


def check_found_storage(namespace, kube_context=None) -> None:
    """Probe the node directories the live service and build daemon mount, where they are.

    What ``vast service upgrade`` re-renders it takes from the live Deployments, so this checks
    those directories, on the nodes their placement labels name, before the upgrade changes
    anything. A node directory with no labelled node is not pinned and has no node to check.
    """
    # pylint: disable=import-outside-toplevel
    from kubernetes import client

    from .buildkitd_deploy import buildkitd_storage_from_cluster
    from .kube_client import load_kube_config
    from .node_placement import BUILD_NODE_LABEL, DATA_NODE_LABEL, labeled_nodes
    from .service_deploy import service_storage_from_cluster

    load_kube_config(context=kube_context)
    core = client.CoreV1Api()
    for label, settings, flag in (
            (DATA_NODE_LABEL, service_storage_from_cluster(namespace, kube_context),
             "--data-node"),
            (BUILD_NODE_LABEL, buildkitd_storage_from_cluster(namespace, kube_context),
             "--buildkit-node")):
        anchors = found_anchors({k: v for k, v in settings.items()
                                 if k in ("workspaces_storage_path", "storage_path")})
        if not anchors:
            continue
        nodes = labeled_nodes(core, label)
        if len(nodes) != 1:
            logger.warning("%s is not on one labelled node, so it is not checked: run "
                           "`vast cluster setup` to place it.", _listed(a.path for a in anchors))
            continue
        for note in check_node_anchors(core, namespace, nodes[0], anchors, node_flag=flag):
            logger.warning("%s", note)


def owned_mount_failure(core, namespace, pod, volumes):
    """``(path, message)`` for a volume of *volumes* the kubelet refused to mount on *pod*.

    *volumes* maps the name of each volume the caller owns to its host path. Only *pod*'s own
    events count, by uid: an earlier pod of the same name leaves its events behind, and one
    that failed on a path since mounted must not refuse this one. A failure of a volume the
    caller does not own, such as the service-account token, is passed over for the next event:
    it names no host path. ``None`` when nothing of the caller's failed.
    """
    meta = pod.metadata
    events = core.list_namespaced_event(
        namespace, field_selector=(f"involvedObject.kind=Pod,involvedObject.name={meta.name},"
                                   f"involvedObject.uid={meta.uid}")).items
    for event in events:
        if getattr(event, "reason", None) != "FailedMount":
            continue
        if getattr(getattr(event, "involved_object", None), "uid", None) != meta.uid:
            continue
        message = (getattr(event, "message", None) or "").strip()
        match = re.search(r'volume "([^"]+)"', message)
        if match and match.group(1) in volumes:
            return volumes[match.group(1)], message
    return None


def check_node_anchors(core, namespace, node, anchors,
                       timeout_s=PROBE_TIMEOUT_SECONDS, node_flag="--data-node") -> list:
    """Check that every anchor exists on *node* and make the tenant directories in them.

    *node_flag* is the option that places these tenants on another node, for the message.

    Returns a line for each anchor that is not the root of a filesystem of its own, for the
    caller to show: if a disk is meant to be mounted there, it is not. Raises
    :class:`StorageNotThere` naming the node, the path and what to do when an anchor is
    missing, and when the check cannot finish.
    """
    from .cluster_execution import pod_block_reason  # pylint: disable=import-outside-toplevel

    if not anchors:
        return []
    manifest = _probe_manifest(namespace, anchors, node)
    volumes = {v["name"]: v["hostPath"]["path"] for v in manifest["spec"]["volumes"]}
    _delete_probe(core, namespace)
    core.create_namespaced_pod(namespace, manifest)
    try:
        deadline = time.monotonic() + timeout_s
        last = ""
        while time.monotonic() < deadline:
            pod = core.read_namespaced_pod(PROBE_NAME, namespace)
            phase = getattr(pod.status, "phase", None)
            if phase == "Succeeded":
                log = core.read_namespaced_pod_log(PROBE_NAME, namespace)
                return _not_their_own_filesystem(log, volumes, node, anchors, node_flag)
            if phase == "Failed":
                log = core.read_namespaced_pod_log(PROBE_NAME, namespace)
                raise StorageNotThere(
                    f"the storage check on node {node} failed: {log.strip() or 'no output'}")
            failure = owned_mount_failure(core, namespace, pod, volumes)
            if failure is not None:
                path, _message = failure
                raise StorageNotThere(_missing_message(node, path, _tenants(anchors, path),
                                                        node_flag))
            blocked = pod_block_reason(pod)
            if blocked is not None:
                last = ": ".join(part for part in blocked if part)
            time.sleep(2)
        raise StorageNotThere(
            f"the storage check on node {node} did not finish within {int(timeout_s)}s"
            f"{f': {last}' if last else ''}. It checks that "
            f"{', '.join(volumes.values())} exist before anything is placed there.")
    finally:
        _delete_probe(core, namespace)


def _not_their_own_filesystem(log, volumes, node, anchors, node_flag="--data-node"):
    """Refuses a root or a named path the pods could not tell apart from an unmounted disk.

    A path named with ``--<tenant>-path`` is mounted as it is, and an empty mount point
    exists while its disk is not mounted, so the pods' ``Directory`` check would pass and they
    would write onto the filesystem beneath. A directory inside the mount is missing then, and
    is refused; that is what such a path is asked to be, so it gets no note either.

    A ``--data-root`` that is not a filesystem of its own is refused for the same reason: the
    tenant directories made in it would be made on the filesystem beneath, and found there
    after every reboot whether the disk is mounted or not. The probe has made nothing in it.

    A results directory set beside a named workspaces path is noted when its parent is not a
    filesystem of its own: if a disk is meant to be mounted there, it goes onto the one beneath.
    """
    notes = []
    for line in log.splitlines():
        name, _, root = line.strip().partition(" ")
        if name not in volumes or not root:
            continue
        path = volumes[name]
        named = [a.tenant for a in anchors if a.path == path and not a.create]
        if root == "/" and named:
            tenant = named[0]
            inside = f"{path.rstrip('/')}/{tenant}"
            moved = f"{path} into {inside}"
            if tenant == "workspaces":
                # The results are derived beside the workspaces, so they move with them.
                moved += (f", and the results from "
                          f"{data_paths.derive_sibling(path, 'workspaces', 'results')} into "
                          f"{data_paths.derive_sibling(inside, 'workspaces', 'results')}")
            raise StorageNotThere(
                f"{path} on node {node} is a mount point, and --{tenant}-path names it "
                f"itself: while its disk is not mounted the empty mount point is still there, "
                f"so the {tenant} would be written onto the filesystem beneath. Name a "
                f"directory inside it (--{tenant}-path {inside}), create it, and run setup "
                f"again. Nothing was placed there. If this deployment already keeps data "
                f"there, move it first: what is in {moved}.")
        if root != "/" and any(a.root for a in anchors if a.path == path):
            tenants = _tenants(anchors, path)
            raise StorageNotThere(
                f"--data-root {path} on node {node} is a directory of a larger filesystem, "
                f"not a filesystem of its own: if a disk belongs there it is not mounted, and "
                f"the {tenants} would go onto the filesystem beneath. Mount it; if the disk "
                f"is on another node, name that node with {node_flag}. To keep the data on "
                f"that filesystem, leave --data-root out or name each directory with its "
                f"--*-path. Nothing was created.")
        if root != "/" and any(a.create for a in anchors if a.path == path):
            tenants = _tenants(anchors, path)
            notes.append(
                f"{path} on node {node} is a directory of a larger filesystem, not one of its "
                f"own: if a disk is meant to be mounted there, it is not, and the "
                f"{tenants} {_go(tenants, 'are', 'is')} going onto that larger filesystem.")
    return notes


# -- claims --------------------------------------------------------------------------------


def _size(claim):
    return claim["spec"]["resources"]["requests"]["storage"]


def _reserved_for(volume, namespace, claim):
    """Whether *volume* is reserved for *claim*, by a ``claimRef`` naming it, or for nobody.

    ``None`` when the volume is free for any claim, ``True`` when its ``claimRef`` names
    *claim* in *namespace* -- how an operator reserves a volume for one claim -- and ``False``
    when it is kept for another.
    """
    ref = volume.spec.claim_ref
    if ref is None:
        return None
    return (getattr(ref, "name", None) == claim["metadata"]["name"]
            and getattr(ref, "namespace", None) == namespace)


def _volume_fits(volume, size_bytes, parse_quantity):
    spec = volume.spec
    capacity = (spec.capacity or {}).get("storage", "")
    return (getattr(volume.status, "phase", None) == "Available"
            and "ReadWriteOnce" in (spec.access_modes or [])
            and (spec.volume_mode or "Filesystem") == "Filesystem"
            and bool(capacity) and parse_quantity(capacity) >= size_bytes)


def _is_static(storage, storage_class):
    """Whether only volumes created by hand can bind a claim of *storage_class*.

    True for the provisioner Kubernetes documents for that, and for a class name no
    StorageClass carries: such a claim binds only to a volume that names the class itself.
    """
    from kubernetes.client.rest import ApiException  # pylint: disable=import-outside-toplevel
    try:
        return storage.read_storage_class(storage_class).provisioner == NO_PROVISIONER
    except ApiException as exc:
        if exc.status != 404:
            raise
        return True


def refuse_unbindable_claims(core, storage, namespace, claims) -> None:
    """Raise if a class with no provisioner has fewer fitting volumes than claims to bind.

    *claims* are the claim manifests about to be created; one that already exists is left
    out, since it is bound or is reported by :func:`wait_for_claims_bound`. A class with a
    provisioner is not judged here: whether it can provision is learnt only by asking it.

    The volumes are matched the way the binder matches them -- class, ``ReadWriteOnce``,
    filesystem mode, enough capacity, not reserved for another claim -- largest claim first:
    a volume whose ``claimRef`` reserves it for the claim, else the smallest free volume that
    fits, so one large volume taken by a small claim is counted as the shortage it is. Node
    affinity is not read: a volume on another node than the data node is still counted.
    """
    from kubernetes.client.rest import ApiException  # pylint: disable=import-outside-toplevel

    from .service_deploy import parse_quantity  # pylint: disable=import-outside-toplevel

    pending = []
    for claim in claims:
        try:
            core.read_namespaced_persistent_volume_claim(claim["metadata"]["name"], namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
            pending.append(claim)
    by_class = {}
    for claim in pending:
        by_class.setdefault(claim["spec"]["storageClassName"], []).append(claim)
    if not by_class:
        return
    static = {name: wanted for name, wanted in by_class.items() if _is_static(storage, name)}
    if not static:
        return
    volumes = core.list_persistent_volume().items
    for storage_class, wanted in static.items():
        free = sorted((v for v in volumes if v.spec.storage_class_name == storage_class),
                      key=lambda v: parse_quantity((v.spec.capacity or {}).get("storage", "0")))
        unmatched = []
        for claim in sorted(wanted, key=lambda c: parse_quantity(_size(c)), reverse=True):
            size = parse_quantity(_size(claim))
            fitting = [v for v in free if _volume_fits(v, size, parse_quantity)]
            fit = (next((v for v in fitting if _reserved_for(v, namespace, claim)), None)
                   or next((v for v in fitting
                            if _reserved_for(v, namespace, claim) is None), None))
            if fit is None:
                unmatched.append(claim)
            else:
                free.remove(fit)
        if unmatched:
            available = [v for v in volumes if v.spec.storage_class_name == storage_class
                         and getattr(v.status, "phase", None) == "Available"]
            have = ", ".join(f"{v.metadata.name} ({(v.spec.capacity or {}).get('storage')})"
                             for v in available) or "none"
            claims_text = _listed(f"{c['metadata']['name']} ({_size(c)})" for c in wanted)
            raise StorageNotThere(
                f"class {storage_class} has no provisioner, so each claim needs a "
                f"PersistentVolume created for it, and it does not have enough. This "
                f"deployment creates {claims_text}; the available volumes of that class are: "
                f"{have}. Create one ReadWriteOnce volume per claim, each at least the "
                f"claim's size, or name a class with a provisioner. No claim was created.")


def _when(event):
    for value in (getattr(event, "last_timestamp", None), getattr(event, "event_time", None),
                  getattr(event, "first_timestamp", None),
                  getattr(getattr(event, "metadata", None), "creation_timestamp", None)):
        if value is not None:
            return value.timestamp()
    return 0.0


def _claim_reason(core, namespace, name):
    try:
        events = core.list_namespaced_event(
            namespace,
            field_selector=f"involvedObject.kind=PersistentVolumeClaim,involvedObject.name={name}"
        ).items
    except Exception as exc:  # noqa: BLE001 - the claim's state stands on its own
        logger.warning("Could not list the events of claim %s: %s", name, exc)
        return "its events could not be read"
    if not events:
        return "Kubernetes recorded no reason"
    last = max(events, key=_when)
    reason = getattr(last, "reason", None) or ""
    message = (getattr(last, "message", None) or "").strip()
    return f"{reason}: {message}" if reason and message else (reason or message)


def mounted_claim_names(namespace) -> frozenset:
    """The claims this deployment's pods mount, read from its live Deployments.

    The service, the registry and the build daemon, as their pod templates name them. A claim
    no template names is not waited for: cleanup keeps the claims, and one left from an
    earlier layout binds to nothing the current one starts. A Deployment not there names none.
    """
    # pylint: disable=import-outside-toplevel
    from kubernetes import client
    from kubernetes.client.rest import ApiException

    from .buildkitd_deploy import BUILDKITD_NAME
    from .service_deploy import SERVICE_NAME
    from .store_pod import STORE_DEPLOYMENT_NAME
    apps = client.AppsV1Api()
    names = set()
    for deployment in (SERVICE_NAME, STORE_DEPLOYMENT_NAME, BUILDKITD_NAME):
        try:
            template = apps.read_namespaced_deployment(deployment, namespace).spec.template
        except ApiException as exc:
            if exc.status != 404:
                raise
            continue
        for volume in (getattr(template.spec, "volumes", None) or []):
            claim = getattr(getattr(volume, "persistent_volume_claim", None), "claim_name", None)
            if claim:
                names.add(claim)
    return frozenset(names)


def wait_for_claims_bound(core, namespace, timeout_s=CLAIM_BIND_TIMEOUT_SECONDS) -> None:
    """Return once every claim this deployment's pods mount in *namespace* is ``Bound``.

    Raises :class:`StorageNotThere` naming each claim that is not, with its class, its size
    and the reason Kubernetes last gave for it (:func:`mounted_claim_names` says which).
    """
    names = mounted_claim_names(namespace)
    if not names:
        return
    deadline = time.monotonic() + timeout_s
    while True:
        claims = [c for c in core.list_namespaced_persistent_volume_claim(namespace).items
                  if c.metadata.name in names]
        unbound = [c for c in claims if getattr(c.status, "phase", None) != "Bound"]
        lost = [c for c in unbound if getattr(c.status, "phase", None) == "Lost"]
        if not unbound:
            return
        if lost or time.monotonic() >= deadline:
            break
        time.sleep(2)
    pods = core.list_namespaced_pod(namespace).items
    lines, storage_side, modes = [], False, {}
    for claim in sorted(unbound, key=lambda c: c.metadata.name):
        size = (claim.spec.resources.requests or {}).get("storage", "?")
        storage_class = claim.spec.storage_class_name or ""
        if storage_class not in modes:
            modes[storage_class] = _waits_for_consumer(storage_class)
        held = (_unschedulable_consumer(pods, claim.metadata.name)
                if modes[storage_class] else None)
        if held is not None:
            pod, message = held
            reason = f"waits for its pod {pod}, which cannot be scheduled: {message}"
        else:
            storage_side = True
            reason = _claim_reason(core, namespace, claim.metadata.name)
        lines.append(f"  {claim.metadata.name}  class {claim.spec.storage_class_name or '-'}  "
                     f"{size}  {claim.status.phase}: {reason}")
    advice = (f"A class without a provisioner needs one PersistentVolume per claim, each at "
              f"least the claim's size; 'kubectl -n {namespace} describe pvc' shows the rest."
              if storage_side else
              f"A claim of a WaitForFirstConsumer class binds once its pod is scheduled; "
              f"'kubectl -n {namespace} describe pod' shows what keeps it off every node.")
    raise StorageNotThere(
        f"{len(unbound)} volume claim(s) of this deployment are not bound"
        f"{'' if lost else f' after {int(timeout_s)}s'}, so the pods that mount them cannot "
        f"start:\n" + "\n".join(lines) + "\n" + advice)


def _waits_for_consumer(storage_class) -> bool:
    """Whether a claim of *storage_class* binds only once a pod using it is scheduled.

    Any other claim keeps its pod from being scheduled rather than the other way round: the
    scheduler then reports the unbound claim, and the claim's own events say why.
    """
    if not storage_class:
        return False
    from kubernetes import client  # pylint: disable=import-outside-toplevel
    from kubernetes.client.rest import ApiException  # pylint: disable=import-outside-toplevel
    try:
        found = client.StorageV1Api().read_storage_class(storage_class)
    except ApiException as exc:
        if exc.status != 404:
            raise
        return False
    return getattr(found, "volume_binding_mode", None) == "WaitForFirstConsumer"


def _unschedulable_consumer(pods, claim_name):
    """``(pod, message)`` for a pod that mounts *claim_name* and cannot be scheduled, or ``None``.

    A claim of a ``WaitForFirstConsumer`` class stays ``Pending`` until a pod using it is
    placed, so where that pod cannot be placed the scheduler's reason is the claim's.
    """
    for pod in pods:
        claims = {getattr(getattr(v, "persistent_volume_claim", None), "claim_name", None)
                  for v in (getattr(pod.spec, "volumes", None) or [])}
        if claim_name not in claims:
            continue
        for cond in (getattr(pod.status, "conditions", None) or []):
            if (getattr(cond, "type", None) == "PodScheduled"
                    and str(getattr(cond, "status", None)) == "False"):
                return pod.metadata.name, (getattr(cond, "message", None) or
                                           getattr(cond, "reason", None) or "").strip()
    return None
