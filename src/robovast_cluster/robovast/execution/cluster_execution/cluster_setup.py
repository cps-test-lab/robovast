#!/usr/bin/env python3
# Copyright (C) 2025 Frederik Pasch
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

"""Setup utilities for cluster execution."""

import logging
from importlib.metadata import entry_points


from .kubernetes_gpu import ensure_nvidia_device_plugin, uninstall_nvidia_device_plugin
from .node_placement import apply_job_node_aliases, apply_node_id_labels

logger = logging.getLogger(__name__)

def _controller_cluster_role_name(namespace):
    """Name for the cluster-scoped controller RBAC objects.

    ClusterRole/ClusterRoleBinding are not namespaced, so the namespace is
    folded into the name to let controller setups in different namespaces
    coexist without clobbering each other.
    """
    return f"robovast-controller-nodes-{namespace}"


def _controller_rbac_manifests(namespace):
    """Cluster-scoped node access for the **robovast-service**.

    Campaigns are driven in-process by the service, so the namespaced permissions
    (jobs, pods, pods/exec) live on the service's own Role in :mod:`.service_deploy`
    together with its ServiceAccount. What is here is the read-only **ClusterRole**
    for node metadata (count/labels/CPU-manager policy) that enriches
    ``execution.yaml``: nodes are cluster-scoped, so they cannot live in that
    namespaced Role — and it is bound to the service's ServiceAccount, which is what
    does the reading.

    No ``robovast-controller`` ServiceAccount/Role is created;
    :func:`delete_controller_rbac` removes one from a cluster that still has it.
    """
    from .service_deploy import SERVICE_ACCOUNT  # pylint: disable=import-outside-toplevel
    cluster_role_name = _controller_cluster_role_name(namespace)
    return [
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRole",
            "metadata": {"name": cluster_role_name},
            "rules": [
                {"apiGroups": [""], "resources": ["nodes"],
                 "verbs": ["get", "list"]},
                # connect_get_node_proxy_with_path("configz") reads the kubelet
                # config via the nodes/proxy subresource.
                {"apiGroups": [""], "resources": ["nodes/proxy"],
                 "verbs": ["get"]},
                # Whether a `nvidia` RuntimeClass exists decides whether a GPU pod gets
                # `runtimeClassName` -- and on a cluster where nvidia is a registered
                # runtime rather than the default one, that field is the whole difference
                # between a usable GPU and a device the container cannot render on. Also
                # cluster-scoped, so it belongs here rather than on the namespaced Role.
                # Without it the check reads "no such RuntimeClass" for a 403 and the pod
                # loses the field silently.
                {"apiGroups": ["node.k8s.io"], "resources": ["runtimeclasses"],
                 "verbs": ["get", "list"]},
            ],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": cluster_role_name},
            "subjects": [{"kind": "ServiceAccount", "name": SERVICE_ACCOUNT,
                          "namespace": namespace}],
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                        "name": cluster_role_name},
        },
    ]


def apply_controller_rbac(namespace="default", kube_context=None):
    """Create/update the service's node-read ClusterRole + binding (idempotent).

    Only the cluster-scoped node access is applied here; the namespaced permissions are
    the service's own Role (see :mod:`.service_deploy`).
    """
    from kubernetes import client  # pylint: disable=import-outside-toplevel
    from kubernetes.client.rest import ApiException  # pylint: disable=import-outside-toplevel

    from .kube_client import load_kube_config  # pylint: disable=import-outside-toplevel
    from .service_deploy import SERVICE_ACCOUNT  # pylint: disable=import-outside-toplevel

    load_kube_config(context=kube_context)
    rbac = client.RbacAuthorizationV1Api()
    cluster_role, cluster_binding = _controller_rbac_manifests(namespace)

    # ClusterRole (read-only node access) — create, or replace its rules.
    try:
        rbac.create_cluster_role(cluster_role)
    except ApiException as exc:
        if exc.status != 409:
            raise
        rbac.patch_cluster_role(cluster_role["metadata"]["name"], {"rules": cluster_role["rules"]})

    # ClusterRoleBinding — create, or replace its subjects (so a binding created
    # for the old controller ServiceAccount is repointed at the service).
    try:
        rbac.create_cluster_role_binding(cluster_binding)
    except ApiException as exc:
        if exc.status != 409:
            raise
        rbac.patch_cluster_role_binding(
            cluster_binding["metadata"]["name"],
            {"subjects": cluster_binding["subjects"],
             "roleRef": cluster_binding["roleRef"]})
    logger.debug("Applied node-read RBAC (ServiceAccount %s) in namespace %s",
                 SERVICE_ACCOUNT, namespace)


def delete_controller_rbac(namespace="default", kube_context=None):
    """Remove the service's node-read ClusterRole and its binding. Best-effort."""
    from kubernetes import client  # pylint: disable=import-outside-toplevel
    from kubernetes.client.rest import ApiException  # pylint: disable=import-outside-toplevel

    from .kube_client import load_kube_config  # pylint: disable=import-outside-toplevel

    try:
        load_kube_config(context=kube_context)
    except Exception as exc:  # pragma: no cover - best-effort cleanup
        logger.warning("Failed to load kube config for RBAC cleanup: %s", exc)
        return
    rbac = client.RbacAuthorizationV1Api()
    cluster_role_name = _controller_cluster_role_name(namespace)
    deletions = [
        ("ClusterRoleBinding", lambda: rbac.delete_cluster_role_binding(cluster_role_name)),
        ("ClusterRole", lambda: rbac.delete_cluster_role(cluster_role_name)),
    ]
    for kind, call in deletions:
        try:
            call()
        except ApiException as exc:
            if exc.status != 404:
                logger.warning("Failed to delete controller %s: %s", kind, exc)
        except Exception as exc:  # pragma: no cover - best-effort cleanup
            logger.warning("Failed to delete controller %s: %s", kind, exc)


def load_cluster_config_plugins():
    """Load all available cluster config plugins from entry points.

    Returns:
        dict: Dictionary mapping plugin names to their class objects
    """
    plugins = {}
    try:
        eps = entry_points(group='robovast.cluster_configs')
        for ep in eps:
            try:
                plugin_class = ep.load()
                plugins[ep.name] = plugin_class
            except Exception as e:
                logger.warning(f"Failed to load cluster config plugin '{ep.name}': {e}")
    except Exception as e:
        logger.warning(f"Failed to load cluster config plugins: {e}")

    return plugins


def _resolve_registry_host(service_kwargs, namespace, kube_context):
    """The host this deployment's registry answers on, or ``""`` when it is unpublished.

    One lookup for two consumers that must agree: the credential the registry enforces is
    keyed by this host in the clients' ``dockerconfigjson``, and the prefix campaigns build
    into is derived from it. Resolved separately they could disagree, and the deployment
    would authenticate under one name while telling every campaign to push to another.

    Tolerant on purpose: this dials the API server, and setup must not hang or die because
    it could not *look up* something it is merely trying to preserve. No answer means the
    deployment is not published, which is a real state and not a failure.
    """
    from .service_deploy import published_host  # pylint: disable=import-outside-toplevel

    host = (service_kwargs or {}).get("registry_host") or \
        (service_kwargs or {}).get("ingress_host")
    if host:
        return host
    try:
        return published_host(namespace, kube_context)
    except Exception:  # noqa: BLE001 - unreachable, unpublished, or no RBAC
        return ""


def get_cluster_config(config_name):
    """Get a cluster configuration instance by name.

    Args:
        config_name: Name of the cluster config plugin to use.

    Returns:
        BaseConfig: Instance of the selected cluster configuration class

    Raises:
        ValueError: If config_name is not found in available plugins
    """
    if config_name is None:
        return None

    plugins = load_cluster_config_plugins()

    if config_name not in plugins:
        available = ", ".join(plugins.keys()) if plugins else "none"
        raise ValueError(
            f"Cluster config '{config_name}' not found. "
            f"Available configs: {available}"
        )

    # Instantiate and return the config class
    return plugins[config_name]()


def get_cluster_config_for_context(context_key=None, namespace="default"):
    """Get a cluster config instance, reconstructed **from the deployed service**.

    This is the way to obtain a config object for the operator commands that run *after*
    ``setup`` (``cleanup``, ``service upgrade``, ``doctor``). It reads the config
    name + setup kwargs from the in-cluster ``robovast-service`` Deployment's env — the
    authoritative record setup wrote there — and calls
    :meth:`~BaseConfig.restore_from_setup_kwargs` so that methods depending on ``-o``
    options answer without the user re-passing them, and **from any host** (no local
    flag file).

    Args:
        context_key (str | None): Kubernetes context; ``None`` uses the active one.
        namespace (str): Namespace the service Deployment runs in.

    Returns:
        BaseConfig: Configured cluster config instance, or ``None`` if the service
            is not deployed in that context/namespace.

    Raises:
        ValueError: If the stored config name is not found in the available plugins.
    """
    from .service_deploy import read_service_config_from_cluster
    name, setup_kwargs = read_service_config_from_cluster(namespace, context_key)
    if name is None:
        return None
    cfg = get_cluster_config(name)
    if cfg is not None and setup_kwargs:
        cfg.restore_from_setup_kwargs(setup_kwargs)
    return cfg


def setup_server(config_name=None, list_configs=False, force=False,
                 service_kwargs=None, gpu_replicas=None, no_gpu=False,
                 buildkit_kwargs=None, data_node="", buildkit_node="",
                 jobs_node_labels=None, control_node_labels=None, cpu_governor=None,
                 tailnet=False, job_node_aliases=None, data_root="",
                 **cluster_kwargs):
    """Set up transfer mechanism for cluster execution.

    Args:
        config_name (str, optional): Name of the cluster config plugin to use
        list_configs (bool): If True, list available configs and exit
        gpu_replicas (int, optional): Time-slicing replicas to advertise per physical GPU.
            ``None`` provisions GPUs opportunistically (the default) and never fails over
            a cluster that has none; a value makes GPU support an explicit requirement.
        no_gpu (bool): Skip GPU provisioning entirely.
        buildkit_kwargs (dict, optional): Storage and sizing for the shared build daemon
            (see ``buildkitd_deploy.apply_buildkitd``). Its own channel rather than a
            ``cluster_kwargs`` entry for the reason below: these are not provider options and
            must not be splatted into ``setup_cluster``.
        data_node (str): Node to hold the workspaces, the results and the
            registry -- and, unless *buildkit_node* says otherwise, the build cache too, so
            one name moves the whole deployment's on-disk state. Naming a node moves it off
            whatever node holds it now, without a second confirming flag; the bytes are not
            migrated, and the node they stay on is reported. Empty means "keep the labelled
            one, or pick the emptiest disk the first time" -- see :mod:`.node_placement`.
        buildkit_node (str): Node to hold the build cache, where it belongs on a different
            disk from the rest. Empty follows the data node rather than auto-separating,
            because separating puts a 150 GB cache on whichever node was left over.
        job_node_aliases (dict, optional): The whole job node alias registry,
            ``{alias: node}``, as :data:`.node_placement.JOB_NODE_ALIASES_ENV` states it.
            ``None`` and ``{}`` both mean "no aliases" and remove any a previous run
            registered. Every alias is checked against *jobs_node_labels* before the cluster
            is changed at all, and one problem refuses the whole set.
        data_root (str): The ``--data-root`` the paths in *service_kwargs* and
            *buildkit_kwargs* were resolved from, or empty. It tells a tenant directory setup
            creates under the root apart from a path the operator named, which must exist
            (:func:`.data_paths.node_anchors`).
        **cluster_kwargs: Cluster-specific options to pass to setup_cluster()

    Named parameters rather than ``cluster_kwargs`` entries on purpose: ``cluster_kwargs``
    is the ``-o key=value`` channel, splatted into the provider's ``setup_cluster`` and
    persisted as the cluster's recorded config. GPU provisioning is neither
    provider-specific nor worth recording -- the node's advertised capacity is the record,
    and unlike a stored number it cannot go stale.

    Returns:
        dict: ``{"data_node", "data_tenants", "data_source", "data_previous", "build_node",
            "build_source", "build_previous"}`` -- where this deployment's node-local state
            was placed, which rule decided it, and the node it was taken off if this run
            moved it, so the caller can state all three. Values are ``None`` where nothing
            is pinned (a provisioned volume keeps nothing on a node) or where nothing
            moved. ``"data_tenants"`` lists what the data node holds. ``"job_node_aliases"`` is the
            :class:`.node_placement.AliasChanges` the registry reconcile made.

    Raises:
        RuntimeError: If cluster is already set up
    """
    if list_configs:
        plugins = load_cluster_config_plugins()
        if plugins:
            logger.info("Available cluster configurations:")
            for name in sorted(plugins.keys()):
                logger.info(f"  - {name}")
        else:
            logger.info("No cluster configurations available.")
        return None

    if config_name is None:
        raise ValueError(
            "No cluster config specified. Use --config <name> to select a config, "
            "or --list to see available configs."
        )

    # Check if cluster is already set up — the deployed service's env is the
    # record (no local flag file), so this is correct even from another host.
    kube_context = cluster_kwargs.pop('kube_context', None)
    context_key = kube_context
    namespace = cluster_kwargs.get("namespace", "default")

    from .service_deploy import read_service_config_from_cluster
    existing_config, _ = read_service_config_from_cluster(namespace, kube_context)
    if existing_config and not force:
        key_label = f" for context '{context_key}'" if context_key else ""
        # Point at `upgrade` first, because it is what almost everyone reaching this
        # message actually wants. `setup` *provisions*: it re-runs the device plugin and
        # the registry pod, and it takes its ingress/registry/storage options as
        # arguments -- so a re-run without the flags of the original run re-provisions
        # with different ones. `upgrade` reads those back from the live
        # cluster and touches only the image, RBAC and the env-derived Secrets.
        raise RuntimeError(
            f"Cluster is already set up with '{existing_config}' config{key_label}.\n"
            "To roll out a new image or refresh credentials, use:\n"
            "    vast service upgrade\n"
            "It recovers this cluster's own settings and cannot lose them, which a\n"
            "re-run of `setup` can: setup takes --ingress-host/--registry-* as\n"
            "arguments and re-provisions with whatever it is given this time.\n"
            "To genuinely re-provision, pass --force (supply the original flags too),\n"
            "or 'vast cluster cleanup' first to start from nothing."
        )

    # Before anything is installed or deployed. A refused Ingress combination is a pure
    # argument error; raising it inside deploy_service instead -- after the cluster's
    # storage has been deployed -- leaves a half-set-up cluster behind for a mistake that
    # costs nothing to catch here.
    from .service_deploy import validate_ingress_options  # pylint: disable=import-outside-toplevel
    validate_ingress_options(**{k: v for k, v in (service_kwargs or {}).items()
                                if k in ("ingress_host", "tls_secret", "issuer",
                                         "insecure_http")})

    if no_gpu and gpu_replicas is not None:
        raise ValueError("--no-gpu and --gpu-replicas are contradictory; pass one.")
    if gpu_replicas is not None and gpu_replicas < 1:
        raise ValueError("--gpu-replicas must be at least 1 (use --no-gpu to skip GPUs).")

    cluster_config = get_cluster_config(config_name)

    # Both come from the SETUP COMMAND, never from a .vast. A .vast describes a campaign;
    # which machines a cluster's pods may run on is a property of the cluster, and mixing
    # the two put a deploy's lasting, cluster-wide decisions in a file that travels with an
    # experiment. It also forced an awkward rule -- read only from a config named with
    # `vast -V`, never an ambient project -- to stop a `.robovast_project` ten directories
    # above an unrelated CWD from deciding a cluster's node pools. With no file read at all,
    # that whole class of accident is gone rather than guarded against.
    if jobs_node_labels:
        # The campaign job pool: counted by the admission controller and stamped on every
        # job pod, which is what `docs/configuration.rst` describes.
        logger.info("Campaign job node pool (nodeSelector): %s", jobs_node_labels)
    if control_node_labels:
        logger.info("Control pod node labels (nodeSelector): %s", control_node_labels)

    # Confined to the campaign node pool when there is one, so a cluster that runs campaigns
    # on a subset does not have its other machines reconfigured as a side effect of a
    # RoboVAST setup. See node_governor for the default and the failure policy.
    from kubernetes import client  # pylint: disable=import-outside-toplevel
    from .node_governor import ensure_cpu_governor  # noqa: PLC0415

    # A live registry Deployment this setup would pin elsewhere is refused before anything
    # changes: an existing Deployment is kept on re-apply, so its placement cannot move, and
    # finding that out after a node was labelled and directories made leaves both behind.
    # The selector is the constant label, so it is known before the node is.
    from . import store_pod  # pylint: disable=import-outside-toplevel
    from .node_placement import \
        DATA_NODE_LABEL as _DATA_LABEL  # pylint: disable=import-outside-toplevel
    from .node_placement import label_selector  # pylint: disable=import-outside-toplevel
    wanted_store_selector = dict(control_node_labels or {})
    if _data_node_tenants(dict(service_kwargs or {})):
        wanted_store_selector.update(label_selector(_DATA_LABEL))
    store_pod.refuse_a_pod_on_the_wrong_node(namespace, wanted_store_selector)

    # The aliases are checked here, before the first thing setup changes, because a refused
    # alias is an argument error and must not leave a governor, RBAC or half a registry
    # behind it. Only a named alias needs the node list; "no aliases" is checked by nothing.
    job_node_aliases = dict(job_node_aliases or {})
    if job_node_aliases:
        from .node_placement import \
            refuse_job_node_aliases  # pylint: disable=import-outside-toplevel
        refuse_job_node_aliases(client.CoreV1Api(), job_node_aliases,
                                jobs_node_labels or {})

    # Where this deployment's node-local state lives, decided ONCE, here, for every workload
    # that keeps something on a node -- and recorded as a node label so a later `cleanup` +
    # `setup` returns to the same machine instead of letting the scheduler choose again. That
    # re-choice is the bug: the service came up elsewhere with an empty registry, the old
    # blobs stranded and unreachable, while setup reported success.
    #
    # Decided before setup changes anything, and without labelling yet: the storage on the
    # chosen nodes is checked first, and the label is recorded once the check has passed.
    from .node_placement import (  # pylint: disable=import-outside-toplevel
        BUILD_NODE_LABEL, DATA_NODE_LABEL, labeled_nodes, resolve_placement)
    from .node_placement import CAMPAIGN_NODE_TOLERATIONS  # pylint: disable=import-outside-toplevel

    core = client.CoreV1Api()
    service_kwargs = dict(service_kwargs or {})
    buildkit_kwargs = dict(buildkit_kwargs or {})
    # Node-local unless a StorageClass backs the volume: a nodeSelector on a provisioned
    # volume is noise at best, and with a zonal disk it is unschedulable. The data node holds
    # whichever of the workspaces (with the results beside them) and the registry are on a
    # node directory, so it is resolved when either is; each pod is pinned only for its own.
    data_tenants = _data_node_tenants(service_kwargs)
    data_placement = resolve_placement(
        core, DATA_NODE_LABEL, node_local=bool(data_tenants),
        requested=data_node, extra_labels=control_node_labels, dry_run=True)
    service_kwargs["node_selector"] = (
        data_placement.selector
        if data_placement and not service_kwargs.get("workspaces_storage_class") else {})

    # The build daemon tolerates the batch taint, so it is eligible on nodes the service is
    # not -- but with nothing said it goes to the data node rather than to "the other one",
    # because auto-separating puts a 150 GB cache on whichever node was left over.
    #
    # It follows the data node when the operator named one -- `--data-node` moves the whole
    # of this deployment's on-disk state, cache included, because a cache left behind on the
    # old node is exactly the stranded-bytes surprise the flag exists to make visible. With
    # no flag at all it is a default for a cluster that has no build label yet, and nothing
    # more: feeding it in as `requested` on every run would turn "the operator passed no
    # flag" into "the operator asked for this node" and quietly drag back a cache someone
    # put on its own disk on purpose.
    if not buildkit_node and data_placement is not None \
            and (data_node or not labeled_nodes(core, BUILD_NODE_LABEL)):
        buildkit_node = data_placement.node
        logger.info("build cache follows the data node; pass --buildkit-node to "
                    "keep it on a different disk")
    build_placement = resolve_placement(
        core, BUILD_NODE_LABEL, node_local=not buildkit_kwargs.get("storage_class"),
        requested=buildkit_node, tolerations=CAMPAIGN_NODE_TOLERATIONS, dry_run=True)
    buildkit_kwargs["node_selector"] = build_placement.selector if build_placement else {}

    # The storage is checked once the nodes are known and before setup changes anything: a
    # claim nothing will bind and a directory that is not there both leave a deployment
    # reporting success with its data somewhere else. So is a purge still emptying the
    # directories this deployment would use.
    from .data_purge import refuse_while_purging  # pylint: disable=import-outside-toplevel
    refuse_while_purging(namespace)
    _check_storage(core, namespace, service_kwargs, buildkit_kwargs,
                   data_placement, build_placement, data_root, kube_context=kube_context)


    # None means "nobody said": on by default, and a cluster that refuses it is warned
    # about rather than failed, so setup stays possible on managed Kubernetes. Naming the
    # flag either way is explicit and is obeyed exactly -- including the refusal becoming an
    # error, because someone who asked for a fixed clock and silently did not get one would
    # go on to trust measurements taken on a scaling one.
    #
    # A provider whose nodes cannot take a governor at all moves the DEFAULT only. Attempting
    # it there costs a readiness wait every run to rediscover the same answer, so it is not
    # attempted and the reason is stated once. An explicit flag still reaches
    # `ensure_cpu_governor` and still fails loudly: provider policy decides what happens when
    # nobody said, never what happens when somebody did.
    from .node_governor import PERFORMANCE, unavailable_message  # noqa: PLC0415
    want_governor = True if cpu_governor is None else cpu_governor
    if cpu_governor is None and not getattr(
            get_cluster_config(config_name), "governor_is_settable", True):
        logger.info("%s", unavailable_message(PERFORMANCE, config_name))
        # Still reconciled to absent rather than skipped: setup writes the cluster's whole
        # configuration on every run, so a DaemonSet an earlier setup left behind goes.
        want_governor = False
    ensure_cpu_governor(client.AppsV1Api(), namespace, want_governor,
                        explicit=cpu_governor is not None,
                        node_selector=jobs_node_labels)

    # No longer ordered against a queue install, but still first: a node advertises no GPU
    # until this DaemonSet runs, and admission sizes GPU capacity from what the nodes
    # advertise. Installing it late meant measuring zero GPUs and refusing every GPU job.
    ensure_nvidia_device_plugin(kube_context=kube_context, gpu_replicas=gpu_replicas,
                                skip=no_gpu)

    # The service's cluster-scoped node read (see _controller_rbac_manifests).
    apply_controller_rbac(namespace=namespace, kube_context=kube_context)

    # Every node's identity, as a schedulable selector, so admission can pin a job to a node
    # without putting a hostname in the pod spec. Idempotent by value: an unchanged cluster
    # patches nothing, which is what makes it safe on every setup rather than only the first.
    labelled = apply_node_id_labels(kube_context=kube_context)
    if labelled:
        logger.info("Labelled %d node(s) with their identity", len(labelled))
    # After the identity labels, which are what an alias resolves to at campaign start.
    # Reconciled on every setup, aliases stated or not: the environment states the whole
    # registry, so one a previous run registered and it no longer names is removed.
    alias_changes = apply_job_node_aliases(job_node_aliases, jobs_node_labels or {},
                                           kube_context=kube_context)

    # The placement decided above is recorded only now, once the storage on it has been
    # checked: a refused setup leaves no label it did not mean to keep.
    from .node_placement import ensure_labeled  # pylint: disable=import-outside-toplevel
    for placement, label in ((data_placement, DATA_NODE_LABEL),
                             (build_placement, BUILD_NODE_LABEL)):
        if placement is not None and placement.source != "label":
            ensure_labeled(core, placement.node, label)

    # The `robovast` pod (the registry) is a pod like any other, so it takes the data
    # node's selector -- ANDed with whatever pool the operator's `control.node_labels`
    # allows, not replaced by it: a pool selector alone lets the pod float within the pool,
    # which is the unpinned placement below at a smaller scale.
    #
    # Pinned whenever the data node is: the registry's blobs are hostPath-backed unless a
    # class says otherwise, so an unpinned pod would come back on another node with an empty
    # registry while everything reported healthy.
    store_selector = dict(control_node_labels or {})
    if data_placement is not None:
        store_selector.update(data_placement.selector)

    # The registry's password file must exist BEFORE the pod is created: the pod mounts
    # it. Empty host -> no credential, because an unpublished deployment has no
    # route to its registry and cannot build at all; publishing is what makes it reachable,
    # so publishing is what turns auth on.
    from .service_deploy import \
        ensure_registry_htpasswd  # pylint: disable=import-outside-toplevel
    registry_host = _resolve_registry_host(service_kwargs, namespace, kube_context)
    registry_password = ensure_registry_htpasswd(namespace, kube_context, registry_host)

    # The storage flags for the registry travel to the `robovast` pod, not to the service
    # Deployment: that is where its volume lives. Passed as named arguments rather than
    # through `cluster_kwargs`, which is the `-o key=value` channel and is persisted as this
    # cluster's recorded provider config.
    cluster_config.setup_cluster(
        kube_context=kube_context,
        control_node_labels=store_selector or None,
        registry_storage_path=service_kwargs.pop("registry_storage_path", ""),
        registry_storage_class=service_kwargs.pop("registry_storage_class", ""),
        registry_authenticated=bool(registry_password),
        # Read, not popped: `deploy_service` needs the same value to build the Ingress whose
        # /v2 rule names this Service as a backend. Both halves or the route is dead.
        ingress_class=service_kwargs.get("ingress_class", ""),
        **cluster_kwargs,
    )

    # An existing `robovast` pod is deliberately KEPT on a 409 (see
    # `kubernetes.apply_manifests`), so a live pod that lacks the registry -- or carries an
    # object store -- does not change here. Refuse now, naming the destructive remedy, rather
    # than deploying a service whose registry route points at a container that does not
    # exist, or whose campaigns sit in a store nothing reads.
    from .service_deploy import \
        verify_store_pod_infrastructure  # pylint: disable=import-outside-toplevel
    verify_store_pod_infrastructure(namespace, kube_context,
                                    registry_authenticated=bool(registry_password))

    # Deploy the persistent robovast-service (Deployment + ClusterIP Service +
    # its own RBAC) so clients drive campaigns over HTTP (the cluster mode), reached via
    # `kubectl port-forward svc/robovast-service`. Requires a controller image
    # that contains the `robovast.service` package + `vast serve`; set
    # ROBOVAST_PROJECT to run the family from your own registry.
    # The Deployment env carries config_name + cluster_kwargs, which is now the
    # single source of truth for every later command (read back via
    # read_service_config_from_cluster) — no local flag file to write.
    from .service_deploy import deploy_service, wait_for_service_ready
    # Keep the registry prefix a re-run cannot drop. It is baked from the Ingress host,
    # so a `setup` without --ingress-host must not make `_registry_env` return None: the
    # Secret would go unlisted from the Deployment's envFrom, the pod would lose the prefix,
    # and in-cluster builds would become impossible -- while the Ingress itself stayed
    # untouched, so nothing looks wrong until a campaign is submitted and refused.
    #
    # `deploy_service` separates registry_host from ingress_host precisely so a caller
    # can re-bake the prefix without rebuilding the Ingress; `upgrade` already used that
    # and `setup` did not. The host resolved once above is what both the password file and
    # the prefix are derived from, so the registry cannot end up authenticating under one
    # name while campaigns are told to push to another.
    if "registry_host" not in service_kwargs and registry_host:
        service_kwargs["registry_host"] = registry_host
    # The job node pool travels in the service's env because the admission controller is
    # what enforces it and the controller runs there. Passed as its own argument, NOT as
    # `env`: that parameter is the WHOLE environment rather than an addition to it, so a
    # one-element list replaced the cluster env and deployed a service with no
    # ROBOVAST_CLUSTER_CONFIG_NAME -- setup reported success and every campaign afterwards
    # failed with "the service must be deployed by 'vast exec cluster setup'".
    deploy_service(namespace=namespace, kube_context=kube_context,
                   config_name=config_name, config_kwargs=cluster_kwargs,
                   # Stated, `{}` included: setup declares the pool, so an omitted flag
                   # clears one rather than being recovered from the live Deployment.
                   job_node_labels=jobs_node_labels or {},
                   registry_password=registry_password,
                   **service_kwargs)
    # Reconciled on every setup, asked for or not, for the reason the governor DaemonSet
    # is: setup writes the cluster's whole configuration, so dropping --tailnet takes the
    # node away rather than leaving one nobody remembers configuring still answering.
    # Placed after the service exists, because it proxies to it.
    from . import tailnet_deploy  # pylint: disable=import-outside-toplevel
    from .service_deploy import SERVICE_NAME, SERVICE_PORT  # noqa: PLC0415
    try:
        tailnet_deploy.ensure_tailnet(
            namespace=namespace, kube_context=kube_context,
            node_selector=store_selector or None, enabled=tailnet,
            service_host=f"{SERVICE_NAME}.{namespace}.svc", service_port=SERVICE_PORT)
    except ValueError:
        # --tailnet with no credential in the environment is an argument error and is
        # raised; anything else here is an optional route failing to come up, which must not
        # fail a setup that otherwise succeeded -- the service is reachable by port-forward
        # regardless.
        raise
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("Could not deploy the tailnet node: %s. The service is up and "
                       "reachable with 'kubectl port-forward'; re-run setup to retry.", exc)

    logger.debug("Cluster config '%s' recorded in the robovast-service Deployment.",
                 config_name)
    # The shared build daemon, AFTER the service: it mounts the registry CA and uses the pull
    # Secret, and `deploy_service` is what creates both. Nothing can be built without it, so it
    # is part of setup rather than something a first campaign discovers is missing.
    #
    # Ordering it after the service costs nothing: admission measures committed requests
    # each cycle, so the daemon is counted as soon as it is running.
    from .buildkitd_deploy import apply_buildkitd  # pylint: disable=import-outside-toplevel
    apply_buildkitd(namespace, kube_context=kube_context, **buildkit_kwargs)

    # Only now is the cluster actually set up. Returning at "Deployment created"
    # reported success for a pod that may never start.
    wait_for_service_ready(namespace=namespace, kube_context=kube_context)
    # What identifies this deployment, and what a floating-tag warning was only
    # approximating: the ref says what was asked for, the digest says which bytes the
    # kubelet actually pulled. Only meaningful once the pod is serving, hence here rather
    # than beside the resolution. Reporting, so a field it cannot read costs a line and
    # not a setup (both helpers return "" instead of raising).
    from .service_deploy import (  # pylint: disable=import-outside-toplevel
        deployment_image_ref, running_image_digest)
    ref, _denied = deployment_image_ref(namespace, kube_context)
    digest = running_image_digest(namespace, kube_context)
    if ref or digest:
        logger.info("robovast-service running %s (%s)", ref or "?", digest or "digest unknown")
    # A fresh deployment is maximally cold: no node holds any family image, so the first
    # campaign would pay a full pull of robovast-roqsim before running anything. Last,
    # and fire-and-forget, because setup has already succeeded by this point.
    from .image_warm import warm_family_images  # pylint: disable=import-outside-toplevel
    warm_family_images(namespace, kube_context, cluster_config=cluster_config)
    return {
        "data_node": data_placement.node if data_placement else None,
        "data_tenants": data_tenants,
        "data_source": data_placement.source if data_placement else None,
        "data_previous": data_placement.previous if data_placement else None,
        "build_node": build_placement.node if build_placement else None,
        "build_source": build_placement.source if build_placement else None,
        "build_previous": build_placement.previous if build_placement else None,
        "job_node_aliases": alias_changes,
    }



def _data_node_tenants(service_kwargs) -> list:
    """What this deployment keeps on the data node: the tenants not backed by a class."""
    tenants = []
    if not service_kwargs.get("workspaces_storage_class"):
        tenants += ["workspaces", "results"]
    if not service_kwargs.get("registry_storage_class"):
        tenants.append("registry")
    return tenants


def _check_storage(core, namespace, service_kwargs, buildkit_kwargs,
                   data_placement, build_placement, data_root="", kube_context=None):
    """Refuse the claims a class cannot bind and the node directories that are not there.

    Claims first, because that check only reads; the node check then creates the tenant
    directories under a root. A tenant on a class keeps nothing on a node and is not checked
    there, and a tenant whose pod is not pinned has no node to check on.

    The workspaces a re-run states nothing for are recovered from the live service by
    :func:`.service_deploy.deploy_service`, so their directory, and the results' beside it,
    is checked here as it is found: it must exist and must not be a mount point itself.
    """
    from kubernetes import client  # pylint: disable=import-outside-toplevel

    from . import data_paths, storage_checks  # pylint: disable=import-outside-toplevel
    from .buildkitd_deploy import buildkitd_pvc_manifest  # noqa: PLC0415
    from .registry_deploy import registry_pvc_manifest  # noqa: PLC0415
    from .service_deploy import (  # pylint: disable=import-outside-toplevel
        results_pvc_manifest, workspaces_pvc_manifest)

    workspaces_class = service_kwargs.get("workspaces_storage_class", "")
    registry_class = service_kwargs.get("registry_storage_class", "")
    buildkit_class = buildkit_kwargs.get("storage_class", "")
    claims = [c for c in (
        workspaces_pvc_manifest(namespace, workspaces_class),
        results_pvc_manifest(namespace, workspaces_class,
                             service_kwargs.get("results_storage_size", "")),
        registry_pvc_manifest(namespace, registry_class),
        buildkitd_pvc_manifest(namespace, buildkit_class,
                               buildkit_kwargs.get("storage_size", "")),
    ) if c]
    if claims:
        storage_checks.refuse_unbindable_claims(core, client.StorageV1Api(), namespace, claims)

    workspaces = "" if workspaces_class else service_kwargs.get("workspaces_storage_path", "")
    data = {"workspaces": workspaces,
            "results": (data_paths.derive_sibling(workspaces, "workspaces", "results")
                        if workspaces else ""),
            "registry": "" if registry_class else service_kwargs.get("registry_storage_path", "")}
    build = {"buildkit": "" if buildkit_class else buildkit_kwargs.get("storage_path", "")}
    recovered = []
    if not workspaces_class and not workspaces:
        from .service_deploy import \
            service_storage_from_cluster  # pylint: disable=import-outside-toplevel
        recovered = storage_checks.found_anchors(
            service_storage_from_cluster(namespace, kube_context))
    for placement, anchors, flag in (
            (data_placement, data_paths.node_anchors(data, data_root=data_root) + recovered,
             "--data-node"),
            (build_placement, data_paths.node_anchors(build, data_root=data_root),
             "--buildkit-node")):
        if not anchors or placement is None:
            continue
        for note in storage_checks.check_node_anchors(core, namespace, placement.node,
                                                      anchors, node_flag=flag):
            logger.warning("%s", note)


def _data_node_selector(core):
    """The selector pinning a purge to the node holding this deployment's data, or ``None``.

    ``None`` means no node carries the label, and the caller must not fall back to "anywhere":
    an unpinned purge lands on whichever node the scheduler likes and empties a directory
    there -- the wrong node's, or nothing at all, both silently.
    """
    from .node_placement import (  # pylint: disable=import-outside-toplevel
        DATA_NODE_LABEL, LABEL_VALUE, labeled_nodes)

    try:
        if labeled_nodes(core, DATA_NODE_LABEL):
            return {DATA_NODE_LABEL: LABEL_VALUE}
    except Exception as e:  # noqa: BLE001 - an unpinned purge is refused, not guessed
        logger.debug("could not read the data-node label: %s", e)
    return None


def _node_data_locations(namespace, kube_context):
    """Every node directory this deployment writes to, read from the live objects.

    Only hostPaths: a claim is deleted through the API by the cleanup that owns it, while a
    directory on a node can be reached from nothing but that node. Read here, before the
    teardown removes the objects that name them -- afterwards nothing does.
    """
    from kubernetes import client  # pylint: disable=import-outside-toplevel

    from .kube_client import load_kube_config  # pylint: disable=import-outside-toplevel
    from .service_deploy import SERVICE_NAME  # pylint: disable=import-outside-toplevel
    from .store_pod import STORE_DEPLOYMENT_NAME  # pylint: disable=import-outside-toplevel

    # The bare pod is the one cleanup also removes (BaseConfig.cleanup_cluster).
    reads = (lambda: client.AppsV1Api().read_namespaced_deployment(
                 STORE_DEPLOYMENT_NAME, namespace).spec.template.spec,
             lambda: client.CoreV1Api().read_namespaced_pod(
                 STORE_DEPLOYMENT_NAME, namespace).spec,
             lambda: client.AppsV1Api().read_namespaced_deployment(
                 SERVICE_NAME, namespace).spec.template.spec)
    paths = []
    try:
        load_kube_config(context=kube_context)
    except Exception as e:  # noqa: BLE001 - a teardown must finish; it reports what it saw
        logger.debug("could not read this deployment's node directories: %s", e)
        return paths
    for read in reads:
        try:
            spec = read()
        except Exception as e:  # noqa: BLE001 - absent is normal; a teardown must finish
            logger.debug("could not read a node directory owner: %s", e)
            continue
        for volume in (spec.volumes or []):
            if volume.host_path is not None and volume.host_path.path not in paths:
                paths.append(volume.host_path.path)
    return [p for p in paths if p]


def delete_server(config_name=None, forget_placement=False, delete_data=False,
                  **cluster_kwargs_override):
    """Clean up transfer mechanism for cluster execution.

    Args:
        config_name (str, optional): Name of the cluster config plugin to use.
                                     If not provided, will auto-detect from flag file.
        **cluster_kwargs_override: Optional kwargs to pass to cleanup_cluster (e.g. namespace).
                                   When auto-detecting, these override stored kwargs.
                                   When config_name is given, these are the only kwargs used.

    Returns:
        dict: what teardown did with the steps whose outcome the caller must report --
              ``cpu_governor`` is one of ``removed`` / ``absent`` / ``failed``.
    """
    cluster_kwargs = {}

    # Auto-detect config from the deployed service (read before we tear it down);
    # the cluster is the source of truth, so this works from any host.
    kube_context = cluster_kwargs_override.get('kube_context')

    if config_name is None:
        from .service_deploy import read_service_config_from_cluster
        ns = cluster_kwargs_override.get("namespace", "default")
        name, stored_kwargs = read_service_config_from_cluster(ns, kube_context)
        config_name = name

        # Use stored kwargs for cleanup; CLI overrides take precedence
        if stored_kwargs:
            cluster_kwargs = dict(stored_kwargs)
        if cluster_kwargs_override:
            cluster_kwargs.update(cluster_kwargs_override)

        if config_name:
            logger.debug(f"Auto-detected cluster config: {config_name}")
        else:
            raise ValueError(
                "No cluster config specified and no deployed service found to read "
                "it from. Use --cluster-config <name> (with -o for credentials), or "
                "check the context/namespace."
            )
    else:
        # Explicit config: use only CLI-provided kwargs (e.g. -n namespace)
        cluster_kwargs = dict(cluster_kwargs_override)

    # Clean up scenario run jobs and pods first.
    namespace = cluster_kwargs.get("namespace", "default")
    kube_context = cluster_kwargs.pop("kube_context", None)

    # Read where this deployment's data is BEFORE deleting the objects that record it: the
    # `robovast` pod's volumes and the service Deployment's are the only statement of it,
    # and once they are gone the directories on the node are unreachable and unnamed.
    kept = _node_data_locations(namespace, kube_context)
    try:
        from .cluster_execution import \
            cleanup_cluster_campaign  # pylint: disable=import-outside-toplevel,cyclic-import
        cleanup_cluster_campaign(namespace=namespace, context=kube_context)
    except Exception as e:
        logger.warning(f"Failed to clean up scenario run jobs during cluster cleanup: {e}")

    # Before the service, and unconditionally: teardown deletes named objects rather than the
    # namespace, so an image-warm DaemonSet left behind keeps a pod on every node indefinitely,
    # holding multi-GB images for a deployment that no longer exists.
    from .buildkitd_deploy import delete_buildkitd  # pylint: disable=import-outside-toplevel
    from .image_warm import delete_warm_daemonset  # pylint: disable=import-outside-toplevel
    delete_warm_daemonset(namespace, kube_context)

    # Same class as the warm DaemonSet: setup writes it, so teardown has to remove it too. A
    # teardown that left it would keep a privileged pod on every node, re-asserting a governor
    # for a deployment that no longer exists. Removing the DaemonSet does NOT restore the
    # previous governor; see `remove_daemonset` and the note the CLI prints.
    from .node_governor import delete_cpu_governor  # pylint: disable=import-outside-toplevel
    governor_removal = delete_cpu_governor(namespace, kube_context)
    # The tailnet node goes with the deployment it fronts: left behind it would answer on a
    # tailnet for a service that no longer exists, and its WireGuard identity would outlive
    # everything that justified issuing it.
    from . import tailnet_deploy  # pylint: disable=import-outside-toplevel
    tailnet_deploy.remove(namespace, kube_context)
    # Same reasoning, and the same reason it is unconditional: a Deployment left behind holds a
    # pod and its reservation forever for a deployment that no longer exists. Its volume claim
    # is deliberately kept -- see `delete_buildkitd`.
    delete_buildkitd(namespace, kube_context)

    # Remove the persistent robovast-service (Deployment + Service + RBAC). Its results
    # volume -- the durable home of every finished campaign -- is deliberately kept.
    from .service_deploy import delete_service
    delete_service(namespace=namespace, kube_context=kube_context)

    # Remove the controller RBAC created at setup.
    delete_controller_rbac(namespace=namespace, kube_context=kube_context)

    # The campaign jobs are already gone by this point, so no pod still holds a GPU
    # allocation when its advertiser disappears. A no-op
    # on every cluster that never had the plugin, which is what keeps teardown unchanged
    # for a CPU-only cluster.
    uninstall_nvidia_device_plugin(kube_context=kube_context)

    cluster_config = get_cluster_config(config_name)
    cluster_config.cleanup_cluster(kube_context=kube_context, **cluster_kwargs)

    # Last, and only when asked. The placement labels are cluster-scoped, so unlike
    # everything above they SURVIVE this teardown -- which is the whole point: a later
    # `setup` with no flags returns to the node that already holds the workspaces and the
    # registry blobs, instead of letting the scheduler choose again and coming up empty.
    # Clearing them by default would restore exactly the behaviour they exist to remove.
    if forget_placement:
        from kubernetes import client  # pylint: disable=import-outside-toplevel
        from .node_placement import clear_labels  # pylint: disable=import-outside-toplevel
        cleared = clear_labels(client.CoreV1Api())
        logger.info("placement labels cleared from %s; the data under the hostPaths is "
                    "untouched", ", ".join(cleared) if cleared else "no node")

    # The data, last: everything that could still be writing to it is gone by now. Kept
    # unless asked for, because the results hold finished campaigns and a teardown that
    # silently deleted them would be a very expensive way to free a node.
    purged = []
    if delete_data and kept:
        from kubernetes import client  # pylint: disable=import-outside-toplevel

        from .data_purge import purge_node_paths  # pylint: disable=import-outside-toplevel

        selector = _data_node_selector(client.CoreV1Api())
        if selector is None:
            raise RuntimeError(
                "--delete-data cannot run: no node carries this deployment's data label, so "
                "there is nothing to say which machine holds the directories. They are "
                f"{', '.join(kept)}; remove them on that node, or re-label it first.")
        purged = purge_node_paths(namespace, kept, selector, kube_context)

    # What the caller reports. The governor because a node left pinned is a lasting change
    # to a shared machine; the data because bytes nothing names any more are bytes nobody
    # will find, and the operator is the only one who can decide they are wanted.
    return {"cpu_governor": governor_removal, "data_kept": [] if delete_data else kept,
            "data_removed": purged}
