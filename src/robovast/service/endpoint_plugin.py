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

"""Package-provided **service data endpoints**.

A package installs a run-scoped JSON data endpoint served at
``GET /campaigns/{id}/<name>?config_name=…&run_id=…&…`` by registering a class in the
``robovast.service_endpoints`` entry-point group — no core edit, and no frontend change
(the run-view already reaches any such endpoint through ``data.fetchRun(name, params)``).

This closes the last core-coupling for a self-contained analysis package: it can ship a
**postprocessing** plugin (writes a run's file, which becomes a table), a **service endpoint** (this
module — serves that table as JSON), and a **panel** (renders it) entirely via entry points.
``robovast_nav``'s ``costmap`` is the reference across all three.

Design mirrors the MCP-plugin loader (:mod:`robovast.mcp_server.registry`): an entry-point
group + a small ``Protocol``. A handler receives a :class:`RunDataContext` (a typed facade —
``open_db()`` / ``run_dir()`` / ``params``) so it never hardcodes the on-disk layout, and the
host resolves the campaign dir behind it under its results root, giving local/cluster
transparency for free.

Scope (deliberately narrow): run-scoped **GET → JSON**. Binary/large per-run artifacts are
already served generically by ``GET /results/<campaign>/<config>/<run>/<path>`` — use that,
not this. Producing the data is a postprocessing plugin's job; this only serves it.
"""

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from robovast.service.interface import Routes

logger = logging.getLogger(__name__)

#: Entry-point group for package-provided service data endpoints.
ENDPOINT_GROUP = "robovast.service_endpoints"


def core_campaign_segments(routes) -> frozenset:
    """The first path segments under ``/campaigns/{campaign_id}/`` that *routes* already own.

    Read off the application's own routes rather than kept as a list beside them, so a core
    route added later is reserved the moment it is registered. A plugin endpoint under one of
    these segments would be registered after the core route and never reached.
    """
    prefix = Routes.campaign("{campaign_id}") + "/"
    return frozenset(path[len(prefix):].split("/", 1)[0]
                     for path in (getattr(route, "path", "") for route in routes)
                     if path.startswith(prefix))


@dataclass
class RunDataContext:
    """What a service-endpoint handler receives — a typed facade over one campaign's data,
    so handlers never touch the on-disk layout or the local/cluster distinction.

    ``params`` is the request's query string (always includes ``config_name`` + ``run_id``
    for a run-scoped endpoint, plus any endpoint-specific params). ``data_dir`` is resolved
    by the host under its results root — prefer the helpers.
    """

    campaign_id: str
    params: Mapping[str, str]
    data_dir: str

    @property
    def config_name(self) -> str:
        """The run's config name (query param). ``ValueError`` (→ 400) if absent."""
        v = self.params.get("config_name")
        if v is None:
            raise ValueError("missing required query param 'config_name'")
        return v

    @property
    def run_id(self) -> int:
        """The run id (query param), as int. ``ValueError`` (→ 400) if absent/invalid."""
        v = self.params.get("run_id")
        if v is None:
            raise ValueError("missing required query param 'run_id'")
        try:
            return int(v)
        except (TypeError, ValueError) as e:
            raise ValueError(f"run_id must be an integer, got {v!r}") from e

    @contextmanager
    def open_db(self):
        """A **read-only** connection to this campaign's tables, closed on exit
        (:class:`~robovast.results_processing.data_query.CampaignConnection`).

        ``execute(sql, params)`` builds what the statement names and returns a cursor whose
        rows read by column name and by position. Parameters are ``?``; the campaign's record
        is the schema ``campaign``, a search's trace the schema ``search``; the engine is
        DuckDB.

        **The connection is confined to this handler's campaign**, so a query scoped to
        ``config_name``/``run_id`` alone answers about *this* run. Raises
        :class:`~robovast.results_processing.data_query.DataQueryError` (→ 400) for a query
        that is refused or fails."""
        from robovast.results_processing.data_query import \
            open_data_db  # pylint: disable=import-outside-toplevel
        conn = open_data_db(self.data_dir, campaign_id=self.campaign_id)
        try:
            yield conn
        finally:
            conn.close()  # pylint: disable=no-member

    def run_dir(self, config_name: str, run_id) -> Path:
        """Absolute path to one run's artifact directory
        (``<data_dir>/<config_name>/<run_id>``), confined to the campaign dir. Raises
        ``ValueError`` (→ 400) on a ``..``/absolute escape. (For serving a run artifact
        *file* prefer the ``/results`` address space; this is for handlers that need to
        read run artifacts to compute a JSON response.)"""
        base = Path(self.data_dir).resolve()
        target = (base / str(config_name) / str(run_id)).resolve()
        if target != base and not str(target).startswith(str(base) + os.sep):
            raise ValueError("run path escapes the campaign directory")
        return target


@runtime_checkable
class ServiceEndpoint(Protocol):
    """A package-provided run-scoped data endpoint.

    ``name`` is the URL segment (== what a panel passes to ``fetchRun``); prefer a
    package-namespaced name (``"nav/costmap"``) so packages never collide. ``handle``
    returns a JSON-serializable object (dict / pydantic model / ``None``); raising
    ``KeyError`` → 404 and ``ValueError``/``DataQueryError`` → 400 via the service's guard.
    """

    name: str

    def handle(self, ctx: RunDataContext) -> Any:
        ...


def load_service_endpoints(reserved) -> "dict[str, ServiceEndpoint]":
    """Discover installed ``robovast.service_endpoints`` plugins, keyed by endpoint name.

    Best-effort (a broken plugin is logged and skipped), and it skips any name whose first
    segment is in *reserved* -- the segments core routes own, :func:`core_campaign_segments`
    -- or that duplicates an already-loaded endpoint; mirrors
    :func:`robovast.mcp_server.registry.load_plugins`.
    """
    endpoints: "dict[str, ServiceEndpoint]" = {}
    for ep in entry_points(group=ENDPOINT_GROUP):
        try:
            obj = ep.load()
            inst = obj() if isinstance(obj, type) else obj
            if not isinstance(inst, ServiceEndpoint):
                logger.warning(
                    "service endpoint %r does not satisfy ServiceEndpoint protocol; skipped",
                    ep.name)
                continue
            name = inst.name
            if name.split("/", 1)[0] in reserved:
                logger.warning(
                    "service endpoint %r shadows a core campaign route; skipped", name)
                continue
            if name in endpoints:
                logger.warning(
                    "service endpoint name %r already registered; skipping duplicate from %r",
                    name, ep.value)
                continue
            endpoints[name] = inst
            logger.debug("Loaded service endpoint %r from %r.", name, ep.value)
        except Exception:  # noqa: BLE001 - one broken plugin must not break the service
            logger.exception("Failed to load service endpoint from entry point %r.", ep.name)
    return endpoints
