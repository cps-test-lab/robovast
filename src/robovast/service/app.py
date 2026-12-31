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

"""The ``robovast-service`` FastAPI app — HTTP binding of the interface.

:func:`build_app` wraps *any* :class:`~robovast.service.interface.RobovastInterface`
implementation and exposes it over the :class:`~robovast.service.interface.Routes`
contract, so the same app serves:

* a **cluster** deployment (impl = the cluster service core), which is every
  production service;
* the test suite's null service, for the routes themselves.

This generalizes the per-campaign FastAPI control channel in
:mod:`robovast.execution.control_server` into a persistent, campaign-spanning
service. FastAPI auto-emits OpenAPI at ``/docs``, so the same contract serves the
CLI, the MCP server, and a future web UI. ``fastapi``/``uvicorn`` are imported
lazily so importing this module stays cheap.
"""

import collections
import hmac
import http
import logging
import threading
import time
from pathlib import Path
from typing import List, Literal, Optional

from robovast.client import file_address
from robovast.common.errors import (STORAGE_FULL_DETAIL, ActionableError,
                                    InsufficientStorageError, is_storage_full)
from robovast.service import auth, event_log, service_log, settings_report
from robovast.service.workspaces import default_workspaces_root
from robovast.service.interface import (ActionResult, ArrowQueryRequest,
                                        BuildCampaignTablesRequest,
                                        BuildImageRequest, CampaignTablesCleared,
                                        CampaignPanelsResponse, CampaignPlotsResponse, CampaignRef,
                                        CampaignVisualizationsResponse,
                                        CreateCampaignRequest, CreateUploadRequest,
                                        CreateWorkspaceRequest, DataDescribe, DataQueryResult,
                                        DeleteCampaignsRequest, DeleteCampaignsResponse,
                                        EditFileRequest, ERROR_CODE_HEADER,
                                        EXEC_PATH_UNAVAILABLE, NEXT_STEP_HEADER,
                                        UNSUPPORTED_OPERATION, BINARY_FILE, BinaryFile,
                                        UnsupportedOperation,
                                        ExecRequest, ExecResult, ExecStopResult,
                                        ExportRef, ExportRequest, ExportStatus,
                                        FileMeta, ImageBuildRef, ImageBuildStatus, ImageResolution,
                                        ImportCampaignRequest, ShareListing,
                                        CampaignSortKey, SortOrder,
                                        ShareWorkspaceArchive,
                                        JobState, ListCampaignsResponse, ListJobsResponse,
                                        CampaignLogChunk, JobLogChunk,
                                        ListWorkspacesResponse, LogChunk,
                                        TapEnd, TAP_MAX_S,
                                        McpCall, McpCalls, McpToolStat, McpToolStats,
                                        PanelsSource, ServiceCache,
                                        UpgradeInfo, UsageHistory, UsageSample,
                                        PostprocessingSource, PreviewResponse, ResourceUsage,
                                        RetriggerReport, RobovastInterface, Routes,
                                        RunPostprocessingRequest,
                                        RunShareRequest, SceneStatus, SearchHistory,
                                        ServedContribution, ServiceConfig, ServiceEvent,
                                        ServiceEvents, ServiceSetting,
                                        StagedArchive, StatusResponse, TrackDeviation,
                                        status_response,
                                        UpdatePanelsSourceRequest, UpdatePostprocessingRequest,
                                        UpdatePostprocessingSourceRequest, UploadGrant,
                                        ValidationReport, VariationTypesResponse, VersionInfo,
                                        WorkOrder,
                                        WorkspaceInfo, WorldDescription, WriteFileRequest)

logger = logging.getLogger(__name__)

#: How long an identical refusal counts as the same one, for the durable record. A panel
#: polling an endpoint that cannot answer it, or a client retrying without a token, produces
#: one refusal per request; recorded each time, one such loop pushes everything else past the
#: event log's row bound within the hour. The repeats are counted rather than dropped -- "and
#: then 900 more" is the part of a loop worth keeping.
REFUSAL_REPEAT_S = 60.0

#: Distinct refusals tracked for the above, at most. Bounded because the key carries the
#: message, and a message can carry an id.
REFUSAL_MAX_TRACKED = 512

# deliberately after the logger, see above
# pylint: disable-next=wrong-import-position
from robovast.service.interface import (  # noqa: F401
    DEFAULT_PORT)  # re-exported: callers import it from here


def _next_step_headers(e: ActionableError) -> "dict[str, str] | None":
    """The header naming *e*'s next command, or ``None`` when it has none.

    The exception cannot cross HTTP, so its ``next_step`` travels beside the detail and the
    transport puts it back on the :class:`ServiceError` a caller receives.
    """
    return {NEXT_STEP_HEADER: e.next_step} if e.next_step else None


def _sse_pull_limiter():
    """Worker-thread budget for SSE stream pulls, separate from anyio's shared default.

    Sized well under anyio's 40-token default so the streams cannot consume the pool the
    ~56 sync routes are served from; see ``_pull_or_exit``. Created eagerly (anyio 4 binds
    the adapter to a backend on first use, not at construction) so it is one shared object
    across every request rather than a per-call limiter, which would bound nothing.

    Caveat, deliberately not papered over: this bounds *concurrent waiters*, not stalled
    threads. ``_pull_or_exit`` abandons its thread on cancellation, and anyio releases the
    token at that moment while the thread is still inside the blocking call — so a stream
    that keeps dropping and reconnecting can leave more live threads than there are tokens.
    What actually bounds those is the pull's own timeout budget; this limiter's job is
    isolation between subsystems, not a hard thread cap.
    """
    import anyio  # pylint: disable=import-outside-toplevel
    return anyio.CapacityLimiter(8)


_SSE_PULL_LIMITER = _sse_pull_limiter()


def _refusal_record_limiter():
    """Worker-thread budget for writing refusal records, apart from the shared default.

    A refusal is recorded before it is answered, so a record that waits for a worker waits
    in front of the caller. Kept off the pool the sync routes use, a burst of slow routes
    cannot delay a refusal, and a stalled record store cannot take the routes' threads.
    Small, because most refusals are repeats that return before touching the store.
    """
    import anyio  # pylint: disable=import-outside-toplevel
    return anyio.CapacityLimiter(2)


_REFUSAL_RECORD_LIMITER = _refusal_record_limiter()

#: Routes FastAPI registers for itself. Real, but they describe FastAPI, not this service.
FRAMEWORK_PATHS = frozenset({"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"})

#: Where the MCP server answers when :func:`build_app` mounts it (see ``mount_mcp``).
MCP_PATH = "/mcp"

#: ``Cache-Control`` for a response whose URL names its bytes, so a browser keeps it without
#: revalidating. Only for such URLs: on a path that names a location it would pin stale bytes.
#: ``private`` because every route is authenticated: a shared cache in between must not hand
#: what one caller was allowed to read to the next one asking for the URL.
IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"

#: The login page. Deliberately server-rendered and dependency-free: it has to work
#: before the SPA loads, and the SPA's bundle is behind the very session this page
#: issues. The name field is optional — an unattributed campaign records nothing rather
#: than an invented placeholder.
#: Its fields and button are a finger's height, at least 44 px: on a phone it is the first
#: thing the installed app shows once a session has lapsed.
_LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RoboVAST</title>
<style>
  :root { color-scheme: light dark; }
  body { font: 16px/1.5 system-ui, sans-serif; display: grid; place-items: center;
         min-height: 100vh; margin: 0; }
  form { display: grid; gap: .75rem; min-width: min(22rem, 90vw); }
  h1 { font-size: 1.25rem; margin: 0 0 .5rem; }
  label { display: grid; gap: .25rem; font-size: .875rem; }
  input { font: inherit; padding: .5rem; min-height: 44px; box-sizing: border-box; }
  button { font: inherit; padding: .5rem; min-height: 44px; cursor: pointer; }
  .hint { font-size: .8125rem; opacity: .7; margin: 0; }
  .err { color: #b3261e; font-size: .875rem; margin: 0; }
</style></head>
<body><form method="post" action="/login">
  <h1>RoboVAST</h1>
  <!--error-->
  <label>Access token
    <input type="password" name="token" autofocus required autocomplete="current-password">
  </label>
  <label>Your name <span class="hint">(optional, shown on campaigns you start)</span>
    <input type="text" name="name" autocomplete="nickname">
  </label>
  <input type="hidden" name="next" value="{{next}}">
  <button type="submit">Sign in</button>
</form></body></html>
"""


def _html_escape(value: str) -> str:
    """Escape a value interpolated into the login page (the ``next`` target)."""
    import html
    return html.escape(value, quote=True)

#: Route groups, in the order a reader wants them: what a client does first, reference
#: last. Every route carries one as its ``tags=`` — the grouping is authored at the route
#: so the generated documentation and the OpenAPI page agree, and a new route cannot land
#: ungrouped. Kept here rather than in the docs extension because it is a property of the
#: API, and :mod:`tests.service.test_route_docs` checks the two stay in step.
ROUTE_TAG_ORDER = ("meta", "authoring", "workspaces", "uploads", "files", "campaigns",
                   "image-builds", "exec", "results", "admin", "plugin-endpoints")


def api_routes(app):
    """The routes this service defines: no FastAPI extras, no SPA mount, no MCP."""
    out = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path or path in ("/", MCP_PATH) or path in FRAMEWORK_PATHS:
            continue
        if not hasattr(route, "methods"):
            continue
        out.append(route)
    return out


def route_description(route) -> str:
    """One-line description of *route*, or ``""`` when it genuinely has none.

    Three sources, in order: an explicit ``summary=`` on the decorator, the handler's own
    docstring (FastAPI puts it in ``description``), and otherwise the docstring of the
    matching :class:`RobovastInterface` method. The last one carries most routes: they are
    one-line delegations, so the description belongs beside the *contract* rather than
    copied onto every handler — and then it cannot describe the HTTP layer while the
    interface says something else.

    Returning ``""`` rather than a placeholder is deliberate: the generated route table
    fails on it, because a blank description makes a route look documented.
    """
    for text in (getattr(route, "summary", None), getattr(route, "description", None)):
        if text and text.strip():
            return text.strip().split("\n")[0].strip()
    op = getattr(RobovastInterface, getattr(route.endpoint, "__name__", ""), None)
    doc = getattr(op, "__doc__", None)
    if doc and doc.strip():
        return doc.strip().split("\n")[0].strip()
    return ""


#: The panel's page ceiling. The record retains far more (``tool_stats.MAX_ROWS``); this
#: bounds one JSON response the service has to hold in memory, which the streamed CSV
#: export does not have to and so does not share.
_MCP_CALLS_PAGE_MAX = 2000


def _page_limit(asked: int, ceiling: int) -> int:
    """The page size actually used, so a caller can be told what it got.

    Returned rather than applied silently: a request for more rows than are served came
    back looking like the whole record, and a clamp nobody reports is indistinguishable
    from a record that ended there.
    """
    return max(1, min(int(asked), ceiling))


def _read_mcp_calls(limit: int, tool: str, failed_only: bool, offset: int):
    """One page of the MCP call log with the total that page was cut from.

    Both reads go through the same filter, so the count can never describe a different
    set than the rows beside it.
    """
    from robovast.mcp_server import tool_stats  # pylint: disable=import-outside-toplevel

    calls = tool_stats.LOG.read_calls(limit=limit, tool=tool, failed_only=failed_only,
                                      offset=max(0, offset))
    total = tool_stats.LOG.count_calls(tool=tool, failed_only=failed_only)
    return ([McpCall(at=c.at, tool=c.tool, duration_ms=c.duration_ms, ok=c.ok,
                     args=c.args, answer=c.answer, actor=c.actor,
                     session=c.session) for c in calls], total)


def build_app(impl: RobovastInterface, mount_mcp: bool = True,
              auth_token: str | None = None):
    """Build the FastAPI app bound to *impl* (lazy import; needs ``fastapi``).

    ``mount_mcp`` puts the MCP server's own ASGI app at ``/mcp`` on this same app —
    see :func:`_build_mcp_app` — so a client only has one port to reach for the web UI,
    the REST API, *and* MCP tools together. It is inside the authentication gate like
    everything else, which is the reason the gate is ASGI middleware rather than a
    FastAPI dependency: a mounted sub-app does not run the parent's dependencies.

    ``auth_token`` is the shared secret. **There is no way to build an app without
    one**: an unset token is minted rather than disabling the check, so development and
    production run the same code and "reachable but open" is not a state you can reach
    by forgetting something. The resolved value is on ``app.state.auth_token`` so
    ``serve()`` can print a login URL for an ephemeral one.
    """
    from contextlib import asynccontextmanager  # pylint: disable=import-outside-toplevel
    from contextlib import AsyncExitStack

    import anyio  # pylint: disable=import-outside-toplevel
    from fastapi import (Body, FastAPI, HTTPException,  # pylint: disable=import-outside-toplevel
                         Query, Request)

    mcp_app = _build_mcp_app(impl) if mount_mcp else None

    # -- the usage recording ------------------------------------------------
    # ``/usage`` is one instant, and "is the cluster busy?" is a question about a period.
    # Nothing anywhere kept a series, so this process keeps one: 24 h at a 30 s sample.
    #
    # It lives here, in the serving layer, rather than on a transport. ``build_app(impl)``
    # is the single path every implementation takes, so one recorder covers it; a sampler
    # inside the base would instead start a thread in every in-process
    # client and every test that constructs one. The precedent is ``_sse_campaign_list``
    # below: also a server-side derivative of an interface op, also with no method of its
    # own on ``RobovastInterface``.
    #
    # Per-app, not module-level, so two apps built in one process (which tests do) record
    # separately instead of interleaving into one deque.
    # Durable, unlike the two rings below it: what a restart destroys is exactly what is worth
    # keeping, and a restart is when it is most worth having. Beside the workspace registry, in
    # a directory the cluster deployment mounts -- see the module docstring on why not a
    # sibling of it.
    try:
        _events_root = Path(impl.store.registry.root)
    except Exception:  # noqa: BLE001 - see below
        # Broad on purpose. A transport need not have a workspace store at all, and one that
        # does not is entitled to say so however it likes -- the login-route test hands in an
        # impl that raises on *any* attribute access to prove the route never reaches the
        # backend. Where it cannot be asked, the configured default is the right answer anyway:
        # it is the same ROBOVAST_WORKSPACES_ROOT the cluster manifest names when it mounts the
        # volume this has to live on.
        _events_root = default_workspaces_root()
    _events = event_log.EventLog(Path(_events_root) / event_log.EVENTS_FILENAME)

    _usage_sample_s = 30.0
    _usage_ring = collections.deque(maxlen=int(24 * 3600 / _usage_sample_s))
    _usage_started_at = time.time()
    #: Most points a reply will carry. A 24 h window is 2880 samples -- eight per pixel of
    #: the chart that draws it, and a few hundred kB on the wire every refresh.
    _usage_max_points = 360

    @asynccontextmanager
    def _open_tool_log() -> None:
        """Open the MCP tool-call log beside the event log, once, at startup.

        A failure is logged and not raised: the log describes the service's work and is not
        part of it, so a service that cannot write it still serves.
        """
        from robovast.mcp_server import tool_stats
        try:
            tool_stats.LOG.open(Path(_events_root) / tool_stats.FILENAME)
        except Exception:  # noqa: BLE001 - the accounting must not stop the service booting
            logger.exception("could not open the MCP tool call log")

    async def _lifespan(_app):
        """Run ``impl.shutdown()`` on service teardown (Ctrl+C on ``vast serve``).

        uvicorn runs the lifespan shutdown when it catches SIGINT, but it does not
        wait on the daemon worker threads a local campaign runs on. Stopping them
        here — off the event loop, since the join blocks — lets a Ctrl+C tear down
        the running campaign's containers instead of orphaning them.

        When the MCP app is mounted, its own lifespan has to run too — FastMCP's
        session manager is only started/stopped there, and a mount does not run a
        sub-app's lifespan on its own (see ``fastmcp.server.http``'s warning about
        exactly this).
        """
        async with AsyncExitStack() as stack:
            if mcp_app is not None:
                await stack.enter_async_context(mcp_app.lifespan(_app))
            await anyio.to_thread.run_sync(_open_tool_log)
            # The usage recorder runs for as long as the app serves. The cancel is
            # registered as a stack callback rather than called after the yield: the
            # ``impl.shutdown()`` below sits lexically inside the task group's cancel
            # scope, so cancelling before it would cancel the shutdown too. Registered
            # after the group is entered, it unwinds first (LIFO) -- the sampler stops,
            # then the group closes without waiting forever on a loop that never ends.
            task_group = await stack.enter_async_context(anyio.create_task_group())
            task_group.start_soon(_sample_usage)
            stack.callback(task_group.cancel_scope.cancel)
            yield
            try:
                await anyio.to_thread.run_sync(impl.shutdown)
            except Exception:  # noqa: BLE001 - teardown must never mask the real exit
                logger.exception("error during service shutdown")

    app = FastAPI(title="robovast-service", docs_url="/docs", lifespan=_lifespan)

    # On app.state beside should_exit and auth_token: the ring is per-app on purpose, so
    # this is how anything outside these closures reaches *this* app's recording rather
    # than guessing at a module global that deliberately does not exist.
    app.state.usage_ring = _usage_ring
    app.state.events = _events

    # Start recording this process's log. Here and not in ``setup_logging`` because that
    # runs in every ``vast`` invocation, and a ring is only worth filling where something
    # serves it.
    service_log.install()

    auth_token, _ephemeral = auth.resolve_token(auth_token)
    app.state.auth_token = auth_token
    # The transport mints scoped tokens for the pods it launches against the secret this
    # gate verifies -- the ephemeral one included, so a dev service and its pods agree.
    # A transport with nothing to bind (a stub, a transport that launches no pods) is not
    # degraded silently: its `scoped_token` raises at the first launch that needs one.
    try:
        binder = impl.bind_auth_token
    except Exception:  # noqa: BLE001 - as for `impl.store` above: an impl may refuse any attribute
        binder = None
    if binder is not None:
        binder(auth_token)
    # After the secret, before the port: an adopted campaign mints its pods' token from
    # what was just bound, and registering it here is what stops a launch over the API
    # racing a campaign about to be adopted.
    try:
        start_serving = impl.start_serving
    except Exception:  # noqa: BLE001 - as for the binder above: an impl may refuse any attribute
        start_serving = None
    if start_serving is not None:
        start_serving()

    def _record_auth_refusal(path: str, detail: str, status: int) -> None:
        """A caller turned away by the gate, before any route could see it.

        Reported through a hook because the gate is ASGI middleware in front of the whole
        app: its refusal is composed and sent without ever becoming an exception, so no
        handler below can record it. No actor -- a request that failed to authenticate, or
        a scoped token reaching past its scope, has said nothing about itself this service
        is willing to write down as who it was.
        """
        _record_refusal(status, detail, method="", path=path)

    app.add_middleware(auth.AuthMiddleware, token=auth_token,
                       on_reject=_record_auth_refusal)

    if mcp_app is not None:
        # Not ``app.mount()``: a ``Mount`` requires a literal trailing slash after its
        # prefix to match anything (Starlette compiles it as ``<prefix>/{path:path}``), so
        # a client hitting the bare ``/mcp`` — the URL FastMCP's own defaults and every
        # doc here use — gets a 404/405 instead of the server. A plain ``Route`` has no
        # such requirement: ``methods=None`` delegates every method straight to
        # ``mcp_app`` (itself, middleware included — nothing is unwrapped) at the exact
        # path FastMCP already anchored it to.
        from starlette.routing import Route  # pylint: disable=import-outside-toplevel
        app.router.routes.append(Route(MCP_PATH, mcp_app, methods=None))

    # Whether the service has begun shutting down. The SSE generators below loop
    # forever and only exit on client disconnect, so an open browser tab would
    # keep them alive and hang uvicorn's graceful shutdown ("Waiting for
    # connections to close") on Ctrl+C. ``serve()`` replaces this with a probe of
    # uvicorn's ``should_exit`` — set at the very start of shutdown, before the
    # connection wait — so the loops close their streams promptly. Default False
    # keeps ``build_app`` usable (e.g. in tests) without a running server.
    app.state.should_exit = lambda: False

    def _guard(fn):
        """Map interface exceptions to clean HTTP errors instead of 500s.

        Mapping only. Recording the refusal belongs to the exception handlers below, which
        see every one a client is actually sent: this covers the ~56 call sites that wrap an
        interface call, and nothing else -- not a route that raises its own ``HTTPException``,
        not the 422 FastAPI composes for a request that never reached a route, not the 500 an
        unhandled exception becomes. Recorded here, exactly those were missing from the
        record, which is to say the ones nobody could otherwise reconstruct.
        """
        from robovast.common.errors import ExecPathUnavailable  # pylint: disable=import-outside-toplevel
        try:
            try:
                return fn()
            except Exception as e:
                # Ahead of every class-based arm below: a full disk is not bad input, an
                # unknown id or a conflict, even when a layer beneath translated it into one.
                if is_storage_full(e):
                    logger.warning("storage full: %s", e)
                    raise HTTPException(status_code=507, detail=STORAGE_FULL_DETAIL) from e
                raise
        except InsufficientStorageError as e:
            # The same status as a write that already failed for lack of space, with the
            # meter and the amounts: new work is declined before the disk is full.
            raise HTTPException(status_code=507, detail=str(e),
                                headers=_next_step_headers(e)) from e
        except ActionableError as e:
            # The request is fine and the state it needs is not there yet -- an image not
            # built, a helper container nothing provides here -- and the error names the
            # command that changes that.
            raise HTTPException(status_code=409, detail=str(e),
                                headers=_next_step_headers(e)) from e
        except BinaryFile as e:
            raise HTTPException(status_code=e.status, detail=str(e),
                                headers={ERROR_CODE_HEADER: BINARY_FILE}) from e
        except ValueError as e:            # bad input / not-initialized
            raise HTTPException(status_code=400, detail=str(e)) from e
        except KeyError as e:              # unknown id
            # ``str(KeyError("x"))`` is ``"'x'"``; take the message itself so the
            # detail is not delivered wrapped in stray quotes.
            detail = e.args[0] if e.args else str(e)
            raise HTTPException(status_code=404, detail=str(detail)) from e
        except ExecPathUnavailable as e:
            # 503 like its sibling below: a deployment that cannot exec is unavailable
            # rather than in conflict with anything. The code is the point -- the clients
            # that must degrade instead of blaming the image (the MCP's image catalogs,
            # ``describe_world``) need the exception's CLASS, and it is the one thing an
            # HTTP boundary drops.
            logger.warning("%s", e)
            raise HTTPException(status_code=503, detail=str(e),
                                headers={ERROR_CODE_HEADER: EXEC_PATH_UNAVAILABLE}) from e
        except UnsupportedOperation as e:
            # 501: the operation is on the interface and this implementation does not offer
            # it. Not a 400 (the input was fine), not a 409 (nothing to retry after) and not
            # the 500 a bare NotImplementedError would become -- that one still means a bug.
            # The code lets a client tell "not offered" from every other refusal without
            # matching on the sentence.
            raise HTTPException(status_code=e.status, detail=str(e),
                                headers={ERROR_CODE_HEADER: UNSUPPORTED_OPERATION}) from e
        except RuntimeError as e:          # conflict (e.g. single-flight)
            raise HTTPException(status_code=409, detail=str(e)) from e

    # -- recording the refusals ---------------------------------------------
    # A refusal is composed in the request that refused it, rendered once, and gone; the
    # browser holds it for thirty seconds. What is recorded here is every refusal a client
    # is actually sent, so the durable panel holds the same set of sentences the UI showed
    # transiently. Successes pass through untouched: this stays a record of what did not
    # happen, not a request trace.

    #: Distinct refusals seen recently: key -> [when it was recorded, how many since]. Per
    #: app rather than module-level, like the usage ring above: two apps built in one process
    #: refuse independently. The window and the bound are module constants
    #: (:data:`REFUSAL_REPEAT_S`, :data:`REFUSAL_MAX_TRACKED`) because they are policy.
    _refusal_seen: "collections.OrderedDict[tuple, list]" = collections.OrderedDict()
    _refusal_guard = threading.Lock()

    def _refusal_repeats(key) -> Optional[int]:
        """How many identical refusals preceded this one, or ``None`` to suppress it."""
        now = time.time()
        with _refusal_guard:
            seen = _refusal_seen.get(key)
            if seen is not None and now - seen[0] < REFUSAL_REPEAT_S:
                seen[1] += 1
                return None
            repeats = seen[1] if seen is not None else 0
            _refusal_seen[key] = [now, 0]
            _refusal_seen.move_to_end(key)
            while len(_refusal_seen) > REFUSAL_MAX_TRACKED:
                _refusal_seen.popitem(last=False)
            return repeats

    def _is_composed(status: int, message: str) -> bool:
        """Whether this refusal says anything this service chose to say.

        Starlette fills a bare ``HTTPException`` with the status code's own phrase, which is
        what the router raises for a URL matching no route and a method no route allows.
        Those are a caller's mistake about the address space rather than an action this
        service considered and would not do, and anything that scans produces them without
        bound. A status this Python does not know is kept: an unrecognised code is far more
        likely to be ours than to be a phrase collision.
        """
        try:
            phrase = http.HTTPStatus(status).phrase
        except ValueError:
            return True
        return message.strip() != phrase

    def _actor_of(request) -> str:
        """Who was refused, where the request says so.

        The seam that has the ``Request`` is the seam that can attribute one -- which the
        ~56 wrapped call sites could not, being bare callables. A caller who gave no name
        stays nameless: with a shared secret, "somebody" is the honest answer.
        """
        try:
            principal = (request.scope.get("state") or {}).get("principal")
        except Exception:  # noqa: BLE001 - attribution must never be the thing that fails
            return ""
        return getattr(principal, "display_name", None) or ""

    def _record_refusal(status: int, detail, *, actor: str = "", method: str = "",
                        path: str = "") -> None:
        """Keep the reason somewhere a reload cannot take it."""
        message = str(detail)
        if not _is_composed(status, message):
            return
        repeats = _refusal_repeats((status, message))
        if repeats is None:
            return
        payload = {"status": status}
        if method:
            payload["method"] = method
        if path:
            payload["path"] = path
        if repeats:
            payload["repeated"] = repeats
        try:
            _events.append("request.refused", severity="error", message=message,
                           actor=actor, payload=payload)
        except Exception:  # noqa: BLE001 - a record of work must never break the work
            logger.debug("could not record a refusal", exc_info=True)

    # The seams every refusal inside the app leaves by -- the gate's own 401, in front of
    # all of them, reports itself through ``on_reject`` above. Registering handlers rather
    # than recording at each raise is what makes the set complete: a handler cannot be
    # forgotten by the next route, and it sees the two kinds of refusal no route composes
    # at all -- the 422 for a request that never parsed, and the 500 an unhandled
    # exception becomes.
    from fastapi.exception_handlers import (  # pylint: disable=import-outside-toplevel
        http_exception_handler, request_validation_exception_handler)
    from fastapi.exceptions import \
        RequestValidationError  # pylint: disable=import-outside-toplevel
    from fastapi.responses import (  # pylint: disable=import-outside-toplevel
        JSONResponse, PlainTextResponse)
    from starlette.exceptions import \
        HTTPException as StarletteHTTPException  # pylint: disable=import-outside-toplevel

    async def _record_refusal_off_loop(status: int, detail, request: Request) -> None:
        """:func:`_record_refusal`, on a worker thread rather than the event loop.

        The record is a SQLite commit that may wait seconds on a busy lock, and a disk that
        is full or stalled makes every such write slow at once. On the loop, each refusal
        would freeze every other request -- ``/healthz`` included, which is how a service
        that is only short of disk gets restarted by its liveness probe.
        """
        import functools  # pylint: disable=import-outside-toplevel

        import anyio  # pylint: disable=import-outside-toplevel
        await anyio.to_thread.run_sync(
            functools.partial(_record_refusal, status, detail, actor=_actor_of(request),
                              method=request.method, path=request.url.path),
            limiter=_REFUSAL_RECORD_LIMITER)

    @app.exception_handler(StarletteHTTPException)
    async def _refused_http(request: Request, exc: StarletteHTTPException):
        """Everything ``_guard`` maps, plus every ``HTTPException`` a route raises itself."""
        await _record_refusal_off_loop(exc.status_code, exc.detail, request)
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def _refused_validation(request: Request, exc: RequestValidationError):
        """FastAPI's own 422, for a request that never reached the route.

        Flattened to one line here. The response keeps the structured errors a client can
        act on; the record wants the sentence a person reads, which is which field was
        wrong and why -- a nested error list in a log panel is neither.
        """
        try:
            message = "; ".join(
                f"{'.'.join(str(part) for part in err.get('loc', ()))}: {err.get('msg', '')}"
                for err in exc.errors()) or str(exc)
        except Exception:  # noqa: BLE001 - the record must not depend on the error's shape
            message = str(exc)
        await _record_refusal_off_loop(422, message, request)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def _refused_unhandled(request: Request, exc: Exception):
        """The refusal nobody composed: a 500 the client sees as a failure like any other.

        The type and message, not the traceback -- Starlette re-raises after this, so the
        traceback still reaches the service log, which is where a traceback is readable.
        What belongs in a durable record is the one line that says which call died and how,
        for a restart that has already thrown the log away.

        A full disk is the exception: it is a 507 with the sentence ``_guard`` gives, so a
        route that wrote outside ``_guard`` tells its caller the same thing one inside does.
        """
        await _record_refusal_off_loop(500, f"{type(exc).__name__}: {exc}", request)
        if is_storage_full(exc):
            return JSONResponse({"detail": STORAGE_FULL_DETAIL}, status_code=507)
        return PlainTextResponse("Internal Server Error", status_code=500)

    # -- SSE log streaming --------------------------------------------------
    # The browser and a following CLI stream logs over Server-Sent Events; MCP keeps the
    # pull endpoints (``.../logs``, ``.../job-log``). Each stream is a server-side loop
    # over the same pull its endpoint serves -- a byte-offset ``LogChunk`` for the
    # service log, rows after a cursor for a campaign's and a job's -- so there is no
    # second implementation of a read to drift.
    import json as _json  # pylint: disable=import-outside-toplevel

    from fastapi.responses import StreamingResponse  # pylint: disable=import-outside-toplevel

    #: Poll cadence of the server-side tail loop. Sub-second, so lines reach the
    #: browser promptly, without N clients issuing their own HTTP round-trips.
    _sse_poll_s = 0.5
    #: Disable proxy/CDN buffering so events are delivered as they are produced.
    _sse_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

    def _last_event_offset(request: Request) -> int:
        """Resume offset from the browser's ``Last-Event-ID`` (0 on first connect)."""
        raw = request.headers.get("last-event-id")
        try:
            return int(raw) if raw else 0
        except (TypeError, ValueError):
            return 0

    #: How often the shutdown watchdog re-checks while a pull is in flight.
    _sse_exit_poll_s = 0.05

    #: What a stream sends on a tick that had nothing to report.
    #:
    #: A named event and not the SSE comment (``: heartbeat``) it replaces, because a
    #: comment is invisible to ``EventSource``: it holds proxies open and tells the
    #: browser nothing. Without a frame the client can see, a stream that is merely
    #: quiet and one whose socket died in a suspended laptop or a torn-down
    #: ``kubectl port-forward`` look identical — no error, ``readyState`` still OPEN,
    #: and never another byte. That zombie is what leaves a tab showing a campaign as
    #: still running long after it finished, so the cure is to keep saying "alive" and
    #: let the client reconnect when we stop.
    _sse_heartbeat = "event: heartbeat\ndata: {}\n\n"

    #: Most characters one byte-offset stream frame carries. A log panel is a *tail*: a
    #: fixed-height pane whose reader wants the end, and sending a whole ring costs the
    #: transfer, a JSON parse and a DOM node per line before the first character is
    #: visible — for output nobody scrolls back to. So an over-long frame is served from
    #: its end, with a note in place of the head.
    #:
    #: Dropping the head is free of the offset protocol: ``next_offset`` is where the *log*
    #: continues, not how much was sent, so the tail that follows is still exact and a
    #: resumed connection still resumes at the right byte. It also bounds a catch-up delta,
    #: not just the first frame — a tab left in the background for hours faces the same
    #: bytes at once.
    _sse_log_frame_cap = 256 * 1024

    def _log_frame(text: str) -> str:
        """*text* if it fits :data:`_sse_log_frame_cap`, else its tail plus a note."""
        if len(text) <= _sse_log_frame_cap:
            return text
        skipped = len(text) - _sse_log_frame_cap
        # From the first line break inside the kept window, so the frame opens on a whole
        # line rather than mid-word.
        tail = text[-_sse_log_frame_cap:].split("\n", 1)[-1]
        return (f"[… {skipped / 1e6:.1f} MB of earlier output not shown — "
                f"read the whole log with `vast service log` …]\n{tail}")

    async def _pull_or_exit(pull):
        """Run the blocking ``pull()`` off the event loop, abandoning it on shutdown.

        The pulls behind these streams are network I/O — a cluster job log is an S3
        read over a ``kubectl port-forward``, which takes tens of seconds when the
        tunnel has stalled. Simply awaiting one means a Ctrl+C is not noticed until it
        returns: the stream then misses uvicorn's graceful-shutdown deadline, uvicorn
        cancels the response task, and (because the thread cannot be cancelled) the
        cancellation only lands after the pull finally finishes, logged as an
        "Exception in ASGI application" traceback *after* the server has already
        stopped. So a watchdog cancels the wait the moment ``should_exit`` flips and
        the worker thread is abandoned — it is a daemon and dies with the process.

        Returns the pulled value, ``None`` if shutdown won the race, or the exception
        the pull raised. The exception is *returned* rather than raised because a task
        group would wrap it in an ``ExceptionGroup``, hiding the message the caller
        has to put on the wire.

        Runs against :data:`_SSE_PULL_LIMITER` rather than anyio's shared 40-token default,
        so these streams cannot starve the rest of the API. Nearly every route here is a
        sync ``def`` served from that same pool, and stream pulls are the requests most
        likely to block for a long time *and* the most numerous — one per open browser tab,
        re-issued on a timer, each auto-reconnecting when it drops. Left sharing the default
        pool, a slow object store let them take every token, at which point unrelated
        endpoints stopped answering too. A separate pool converts that into "the streams are
        slow" instead of "the service is down".
        """
        outcome = None

        async def _watch():
            while not app.state.should_exit():
                await anyio.sleep(_sse_exit_poll_s)
            task_group.cancel_scope.cancel()

        async def _run():
            nonlocal outcome
            try:
                outcome = await anyio.to_thread.run_sync(
                    pull, abandon_on_cancel=True, limiter=_SSE_PULL_LIMITER)
            except Exception as exc:  # noqa: BLE001 - handed to the caller to report
                outcome = exc
            task_group.cancel_scope.cancel()

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(_watch)
            task_group.start_soon(_run)
        return outcome

    async def _sample_usage():
        """Record one ``resource_usage()`` reading every ``_usage_sample_s``.

        Goes through ``impl.resource_usage`` rather than reaching past it to the service's
        internals, which means it runs *through* the base's 10 s usage cache: at
        a 30 s cadence that never hits, so every entry here is a fresh reading, while a UI
        poll landing between two samples is still served from the cache. One pull per
        window either way -- on the cluster that pull is a ``list_node`` plus a filtered
        ``list_pod``, and a second, independent sampler would have doubled it.

        ``_pull_or_exit`` for the same reason the streams use it: the pull is network I/O
        to the cluster, and a Ctrl+C must not wait on it.
        """
        while not app.state.should_exit():
            await anyio.sleep(_usage_sample_s)
            # A lambda, so an implementation without the method fails inside the guarded
            # call: recording usage must never be able to break serving.
            reading = await _pull_or_exit(lambda: impl.resource_usage())  # pylint: disable=unnecessary-lambda
            if reading is None:  # shutting down
                return
            if isinstance(reading, Exception):
                # A failed reading is not a reason to stop recording -- a cluster
                # is unreachable for a minute and then is not. Skipping the sample leaves a
                # gap, which is the truth; ``sample_interval_s`` is what lets a reader see
                # it as one.
                logger.debug("usage sample skipped: %s", reading)
            else:
                _usage_ring.append(UsageSample(
                    at=time.time(),
                    cpu_used=reading.cpu_used, cpu_capacity=reading.cpu_capacity,
                    memory_used_bytes=reading.memory_used_bytes,
                    memory_capacity_bytes=reading.memory_capacity_bytes,
                    # Carried as read, None included: a window whose measurement failed is a
                    # gap in the series, and recording a 0 there would draw an idle cluster.
                    cpu_reserved=reading.cpu_reserved,
                    memory_reserved_bytes=reading.memory_reserved_bytes,
                    cpu_measured=reading.cpu_measured,
                    memory_measured_bytes=reading.memory_measured_bytes))

    async def _sse_log_stream(request: Request, fetch, start_offset: int):
        """SSE generator tailing a ``fetch(offset) -> LogChunk`` pull.

        Each non-empty delta is one ``message`` event whose ``id`` is the byte
        offset to resume from — the browser echoes it as ``Last-Event-ID`` on an
        automatic reconnect, so a dropped connection resumes exactly (no gap, no
        dupe). A terminal log ends with an ``eof`` event; an application error (e.g.
        the pod is gone with no durable copy) is sent as a ``streamerror`` event so
        the client renders it instead of the panel silently freezing. Deltas are
        JSON-encoded so embedded newlines can never break SSE framing.

        A tick that produced no new bytes sends a ``heartbeat`` — see
        :data:`_sse_heartbeat`, which is what lets the client tell a log nothing is
        being written to from one whose connection has quietly died. A tick that
        produced a great many is served from its end — see :data:`_sse_log_frame_cap`.
        """
        offset = max(0, start_offset)
        yield ": open\n\n"  # prompt proxies to flush the response headers
        while not app.state.should_exit():
            if await request.is_disconnected():
                return
            chunk = await _pull_or_exit(lambda: fetch(offset))
            if chunk is None:  # shutting down — close the stream, don't wait
                return
            if isinstance(chunk, Exception):  # surface, never 500 the stream
                yield f"event: streamerror\ndata: {_json.dumps(str(chunk))}\n\n"
                yield "event: eof\ndata: {}\n\n"
                return
            if chunk.text:
                offset = chunk.next_offset
                yield f"id: {offset}\ndata: {_json.dumps(_log_frame(chunk.text))}\n\n"
            else:
                yield _sse_heartbeat
            if chunk.eof:
                yield "event: eof\ndata: {}\n\n"
                return
            await anyio.sleep(_sse_poll_s)

    #: Most rows one row-stream frame carries; a larger read is sent as several frames.
    _sse_rows_frame_rows = 2000

    #: Longest a row stream waits for its files to change before it reads again and sends
    #: a heartbeat: just past the settle time, so a record held back because its file was
    #: still being written goes out without waiting for another write.
    _sse_rows_wait_s = 2.5

    async def _sse_rows_stream(request: Request, fetch, make_watch, cursor: str):
        """SSE generator over a log read as rows after a cursor: a campaign's
        (:meth:`ServiceBase.get_campaign_logs`) and a job's (:meth:`ServiceBase.get_job_log`).

        ``fetch(cursor)`` is the pull, returning rows, the cursor to continue from and
        ``eof``; ``make_watch()`` returns something with ``wait(timeout)`` and ``close()``
        over the files the pull reads. Each read's rows go out as ``message`` events
        carrying a JSON array of rows, the last of them with ``id`` set to the cursor to
        resume from -- a browser echoes it as ``Last-Event-ID`` on an automatic reconnect,
        and the CLI sends it the same way. Between reads the stream waits on the watch, so
        rows go out as they are written, and a wait that saw nothing sends a heartbeat.
        ``eof`` ends a finished log's stream; an error (no such campaign or job, a cursor
        this service did not issue, a filter it does not know) is a ``streamerror`` event
        followed by ``eof``.
        """
        yield ": open\n\n"
        watch = await _pull_or_exit(make_watch)
        if watch is None:
            return
        if isinstance(watch, Exception):
            yield f"event: streamerror\ndata: {_json.dumps(str(watch))}\n\n"
            yield "event: eof\ndata: {}\n\n"
            return
        try:
            while not app.state.should_exit():
                if await request.is_disconnected():
                    return
                chunk = await _pull_or_exit(lambda: fetch(cursor))
                if chunk is None:
                    return
                if isinstance(chunk, Exception):
                    yield f"event: streamerror\ndata: {_json.dumps(str(chunk))}\n\n"
                    yield "event: eof\ndata: {}\n\n"
                    return
                rows = [row.model_dump() for row in chunk.rows]
                for start in range(0, len(rows), _sse_rows_frame_rows):
                    frame = rows[start:start + _sse_rows_frame_rows]
                    last = start + _sse_rows_frame_rows >= len(rows)
                    head = f"id: {chunk.cursor}\n" if last else ""
                    yield f"{head}data: {_json.dumps(frame)}\n\n"
                cursor = chunk.cursor
                if chunk.eof:
                    yield "event: eof\ndata: {}\n\n"
                    return
                if not rows:
                    yield _sse_heartbeat
                    await _pull_or_exit(lambda: watch.wait(_sse_rows_wait_s))
                else:
                    # Held-back rows settle without a write of their own; look again soon.
                    await anyio.sleep(_sse_poll_s)
        finally:
            watch.close()

    #: Longest one tap tick waits for a line before it sends a heartbeat instead.
    _sse_tap_wait_s = 1.0

    async def _sse_tap_stream(request: Request, campaign_id: str, job_name: str,
                              selection: list, max_seconds: int):
        """SSE generator over a tap on a live job (:meth:`ServiceBase.tap_job`).

        Each relayed line is a ``line`` event carrying a :class:`TapRow`; the tap's end is an
        ``eof`` event carrying a :class:`TapEnd` (the command's exit code, and whether the
        bound cut it); a refusal -- the job is not running, the backend has no tap, a tap is
        already open on the job -- is a ``streamerror`` followed by ``eof``. A tick with no
        line sends a heartbeat. The reader going away closes the tap, which is what ends the
        relay: nothing here waits for the bound on a stream nobody is reading. Not resumable,
        and no ``id``: a tap is a relay of the moment, not a record.
        """
        yield ": open\n\n"
        tap = await _pull_or_exit(lambda: impl.tap_job(campaign_id, job_name, selection,
                                                       max_seconds=max_seconds, source="api"))
        if tap is None:
            return
        if isinstance(tap, Exception):
            yield f"event: streamerror\ndata: {_json.dumps(str(tap))}\n\n"
            yield "event: eof\ndata: {}\n\n"
            return
        try:
            while not app.state.should_exit():
                if await request.is_disconnected():
                    return
                item = await _pull_or_exit(lambda: tap.poll(_sse_tap_wait_s))
                if item is None and tap.ended:
                    return
                if item is None:
                    yield _sse_heartbeat
                    continue
                if isinstance(item, Exception):
                    yield f"event: streamerror\ndata: {_json.dumps(str(item))}\n\n"
                    yield "event: eof\ndata: {}\n\n"
                    return
                if isinstance(item, TapEnd):
                    yield f"event: eof\ndata: {_json.dumps(item.model_dump())}\n\n"
                    return
                yield f"event: line\ndata: {_json.dumps(item.model_dump())}\n\n"
        finally:
            tap.close()

    #: Poll cadence of the campaign-list stream's server-side loop.
    _sse_list_poll_s = 1.0

    async def _sse_campaign_list(request: Request, sort: str, order: str):
        """SSE generator pushing the campaign list whenever it changes.

        A server-side loop over the same ``list_campaigns`` pull the CLI/MCP use, so
        the list has one source of truth (no second enumeration to drift). The full
        list is sent on connect — that is the client's initial state — and again on
        every change; quiet ticks send a ``heartbeat`` event (see
        :data:`_sse_heartbeat`). A dropped connection is resumed by the browser's
        native ``EventSource`` reconnect, which re-runs this handler and re-sends the
        list; a connection that died without the browser noticing is caught by the
        client's own heartbeat watchdog, so no polling fallback is needed either way.

        ``sort``/``order`` are those of ``GET /campaigns``, validated by the route before
        the stream opens: a value refused mid-stream would arrive as a ``streamerror``,
        which a client reads as a fault in the listing rather than in its own request.
        """
        from robovast.service.interface import \
            ListCampaignsRequest  # pylint: disable=import-outside-toplevel
        listing = ListCampaignsRequest(limit=100, offset=0, sort=sort, order=order)
        yield ": open\n\n"
        last = None
        while not app.state.should_exit():
            if await request.is_disconnected():
                return
            # Encoded on the worker thread with the pull it came from, so a
            # serialization failure takes the same streamerror path as a failed pull.
            encoded = await _pull_or_exit(
                lambda: _json.dumps(
                    impl.list_campaigns(listing).model_dump(),
                    default=str))
            if encoded is None:  # shutting down — close the stream, don't wait
                return
            if isinstance(encoded, Exception):  # surface, never 500 the stream
                yield f"event: streamerror\ndata: {_json.dumps(str(encoded))}\n\n"
                return
            if encoded != last:
                last = encoded
                yield f"data: {encoded}\n\n"
            else:
                yield _sse_heartbeat
            await anyio.sleep(_sse_list_poll_s)

    @app.get(Routes.HEALTHZ, tags=["meta"])
    def healthz() -> dict:
        """Liveness probe: answers ``{"ok": true}`` as soon as the app is serving."""
        return {"ok": True}

    @app.get(Routes.LOGIN, tags=["meta"], include_in_schema=False)
    # 'next' is the query parameter's name in the URL
    def login_page(next: str = "/", token: str = ""):  # pylint: disable=redefined-builtin
        """The browser's way in: a password box, or a ready-made ``?token=`` link.

        A page rather than a bare 401 because a person who types the URL should meet
        something they can act on. The ``token`` query parameter is what makes the URL
        ``vast serve`` prints clickable — the same shape Jupyter has used for years.
        """
        from fastapi.responses import HTMLResponse
        if token:
            return _login_response(token, next=next, name="")
        return HTMLResponse(_LOGIN_HTML.replace("{{next}}", _html_escape(next)))

    @app.post(Routes.LOGIN, tags=["meta"], include_in_schema=False)
    async def login_submit(request: Request):
        """Exchange the shared secret for a session cookie."""
        form = await request.form()
        return _login_response(str(form.get("token", "")),
                               next=str(form.get("next", "/") or "/"),
                               name=str(form.get("name", "")),
                               secure=request.url.scheme == "https")

    # matches login_page's query parameter
    def _login_response(token: str, *, next: str, name: str, secure: bool = False):  # pylint: disable=redefined-builtin
        from fastapi.responses import HTMLResponse, RedirectResponse
        if not auth_token or not hmac.compare_digest(token.encode(),
                                                     auth_token.encode()):
            return HTMLResponse(
                _LOGIN_HTML.replace("{{next}}", _html_escape(next)).replace(
                    "<!--error-->", '<p class="err">That token was not accepted.</p>'),
                status_code=401)
        # 303, so the browser follows with GET regardless of how it got here.
        response = RedirectResponse(next or "/", status_code=303)
        response.set_cookie(auth.SESSION_COOKIE, token, httponly=True, secure=secure,
                            samesite="strict", path="/")
        # Readable by the SPA on purpose: it is a label to display, not a credential.
        response.set_cookie(auth.NAME_COOKIE, name.strip(), httponly=False,
                            secure=secure, samesite="strict", path="/")
        return response

    @app.get(Routes.VERSION, response_model=VersionInfo, tags=["meta"])
    def version() -> VersionInfo:
        return _guard(impl.version)

    @app.get(Routes.USAGE, response_model=ResourceUsage, tags=["meta"])
    def resource_usage() -> ResourceUsage:
        return _guard(impl.resource_usage)

    @app.get(Routes.USAGE_HISTORY, response_model=UsageHistory, tags=["meta"])
    def usage_history(window: Literal["1h", "24h"] = "24h") -> UsageHistory:
        """Recent CPU/memory use, sampled in this process since it started.

        Strided rather than truncated: a long window keeps its whole span at a coarser
        step, because dropping the old half of a 24 h view would answer a different
        question from the one asked. ``service_started_at`` is reported so a short history
        cannot be misread as a quiet one -- see :class:`UsageHistory`.
        """
        span = 3600.0 if window == "1h" else 24 * 3600.0
        cutoff = time.time() - span
        rows = [row for row in _usage_ring if row.at >= cutoff]
        stride = max(1, -(-len(rows) // _usage_max_points))  # ceil, so the cap holds
        return UsageHistory(samples=rows[::stride],
                            sample_interval_s=_usage_sample_s,
                            service_started_at=_usage_started_at,
                            step_s=_usage_sample_s * stride)

    # -- admin: this service's own version, roll, and log --------------------

    @app.get(Routes.ADMIN_UPGRADE, response_model=UpgradeInfo, tags=["admin"])
    def upgrade_info() -> UpgradeInfo:
        """What version is running, whether something newer is published, and may we roll."""
        return _guard(impl.upgrade_info)

    @app.post(Routes.ADMIN_UPGRADE, response_model=ActionResult, tags=["admin"])
    def upgrade_service(force: bool = False) -> ActionResult:
        """Roll this service onto the newest image at its resolved tag.

        409 while campaigns are live unless *force*: the pod being replaced is where their
        controller runs. Returns as soon as the roll is asked for -- the new pod starts
        before this one stops, so watch ``upgrade_info().running_digest`` for the handover.
        """
        return _guard(lambda: impl.upgrade_service(force))

    @app.get(Routes.ADMIN_CACHE, response_model=ServiceCache, tags=["admin"])
    def service_cache() -> ServiceCache:
        """What the service's rebuildable caches hold, and what a clear would keep and why."""
        return _guard(impl.service_cache)

    @app.delete(Routes.ADMIN_CACHE, response_model=ServiceCache, tags=["admin"])
    def clear_service_cache() -> ServiceCache:
        """Remove every cache entry nothing may still be using, and say what that freed.

        Only copies of durable data: the cost is the time to rebuild what is next asked for.
        """
        return _guard(impl.clear_service_cache)

    @app.get(Routes.ADMIN_CONFIG, response_model=ServiceConfig, tags=["admin"])
    def service_config(request: Request) -> ServiceConfig:
        """What this service is configured with, read back out of its own environment.

        Not a ``RobovastInterface`` operation, for the reason ``/admin/log`` is not one: it
        describes the process that is serving rather than the campaigns it drives, and the
        process holds its settings in the environment.

        Host paths are blanked for a non-loopback caller.
        """
        loopback = _from_loopback(request)
        return ServiceConfig(
            settings=[ServiceSetting(**vars(row))
                      for row in settings_report.describe(loopback=loopback)],
            how_to_change=settings_report.how_to_change())

    @app.get(Routes.ADMIN_EVENTS, response_model=ServiceEvents, tags=["admin"])
    def get_service_events(since: Optional[int] = None, limit: int = 200,
                           newest: bool = False) -> ServiceEvents:
        """What this service did, from cursor *since* -- durable across restarts.

        ``newest=true`` answers the newest *limit* events instead, in the same order and with
        the same ``next_seq``: what a reader opening the record wants, where a reader holding a
        cursor resumes from it. The two are exclusive, so a request naming both is refused
        rather than having one of them ignored.

        A log that cannot be read answers 503, never an empty page: an empty record says
        nothing happened, which a broken log cannot know.

        Its own cursor-keyed route rather than a field on a polled payload, per the tiers in
        ``docs/http_api.rst``: this grows, and the campaign list is re-sent once a second for
        as long as any tab is open.

        Not the same thing as ``/admin/log``, which is this process's recent stderr and dies
        with it. The events worth keeping are the ones a restart destroys.
        """
        if newest and since is not None:
            raise HTTPException(
                status_code=400,
                detail="since and newest=true are exclusive: newest reads the end of the "
                       "record, since resumes from a cursor")
        since = since or 0
        try:
            rows = (_events.latest(limit=limit) if newest
                    else _events.read(since=since, limit=limit))
        except event_log.EventLogUnreadable as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
        return ServiceEvents(
            events=[ServiceEvent(seq=e.seq, at=e.at, kind=e.kind, severity=e.severity,
                                 actor=e.actor, subject_type=e.subject_type,
                                 subject_id=e.subject_id, message=e.message, payload=e.payload)
                    for e in rows],
            next_seq=rows[-1].seq if rows else int(since))

    @app.get(Routes.ADMIN_LOG, response_model=LogChunk, tags=["admin"])
    def get_service_log(offset: int = 0) -> LogChunk:
        """This service's own recent log, from byte *offset* -- what it has been doing.

        Not a ``RobovastInterface`` operation, for the reason ``/healthz`` is not one: it
        describes the process that is serving, not the campaigns it drives, and there is
        nothing a transport would implement differently. In the pod, these are the records
        ``kubectl logs`` would show.
        """
        return service_log.read(offset)

    @app.get(Routes.ADMIN_LOG_STREAM, tags=["admin"])
    async def stream_service_log(request: Request):
        """SSE: this service's own log, tailed live (``Last-Event-ID`` resumes).

        Never sends ``eof`` -- a running service's log has no end.
        """
        return StreamingResponse(
            _sse_log_stream(request, service_log.read, _last_event_offset(request)),
            media_type="text/event-stream", headers=_sse_headers)

    @app.get(Routes.ADMIN_MCP_TOOLS, response_model=McpToolStats, tags=["admin"])
    def get_mcp_tool_stats() -> McpToolStats:
        """Which MCP tools get called, how often, and how many of those calls failed.

        The ranking is an aggregate over the call log rather than a counter kept beside it,
        so it can never disagree with the rows the log below it shows.

        Every registered tool appears, including the ones with no calls at all: a tool
        nobody chooses costs an agent's context in every session, and an aggregate computed
        only over calls that happened is exactly the view that cannot show it.
        """
        from robovast.mcp_server import registry, tool_stats  # pylint: disable=import-outside-toplevel

        registered = sorted({name for names in registry.get_plugin_tools().values()
                             for name in names})
        window = {"max_age_s": float(tool_stats.MAX_AGE_S), "max_rows": tool_stats.MAX_ROWS}
        stats = tool_stats.LOG.read_stats()
        seen = {s.tool for s in stats}
        rows = [McpToolStat(tool=s.tool, calls=s.calls, errors=s.errors, mean_ms=s.mean_ms,
                            max_ms=s.max_ms, last_at=s.last_at) for s in stats]
        rows += [McpToolStat(tool=name) for name in registered if name not in seen]
        return McpToolStats(tools=rows, **window)

    @app.get(Routes.ADMIN_MCP_CALLS, response_model=McpCalls, tags=["admin"])
    def get_mcp_calls(limit: int = 200, tool: str = "", failed_only: bool = False,
                      offset: int = 0) -> McpCalls:
        """The MCP call log, newest first -- what each call was given and what it answered.

        Arguments and answers are truncated where they are recorded, not here; the cap is
        ``robovast.mcp_server.tool_stats``. The page says how many rows matched and whether
        more remain, because a page that reported neither read as the whole record.
        """
        applied = _page_limit(limit, _MCP_CALLS_PAGE_MAX)
        calls, total = _read_mcp_calls(applied, tool, failed_only, offset)
        return McpCalls(calls=calls, total=total, limit=applied, offset=max(0, offset),
                        truncated=max(0, offset) + len(calls) < total)

    @app.get(Routes.ADMIN_MCP_CALLS_CSV, tags=["admin"])
    def export_mcp_calls(limit: int = 2000, tool: str = "", failed_only: bool = False,
                         offset: int = 0):
        """The same log as a CSV download -- the repo's one export format.

        It carries what the panel carries, truncation included, and only the retained
        window: this is an export of the record, not of all history. A download has no
        field to report a bound in, so an export that did not reach the end of the record
        says so in its filename -- the one part of a saved file a reader still has.

        Bounded only by what is retained, unlike the panel's page: this streams, so asking
        for the whole record costs the reader a longer download rather than the service a
        larger response to hold.
        """
        import csv  # pylint: disable=import-outside-toplevel
        import io  # pylint: disable=import-outside-toplevel

        from fastapi.responses import StreamingResponse  # pylint: disable=import-outside-toplevel

        from robovast.mcp_server import tool_stats  # pylint: disable=import-outside-toplevel

        applied = _page_limit(limit, tool_stats.MAX_ROWS)
        calls, total = _read_mcp_calls(applied, tool, failed_only, offset)

        def rows():
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(["at", "tool", "duration_ms", "ok", "args", "answer",
                             "actor", "session"])
            for call in calls:
                writer.writerow([call.at, call.tool, round(call.duration_ms, 3), call.ok,
                                 call.args, call.answer, call.actor, call.session])
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
            yield buffer.getvalue()

        stamp = time.strftime("%Y%m%d-%H%M%S")
        partial = "" if max(0, offset) + len(calls) >= total else f"-partial-of-{total}"
        return StreamingResponse(
            rows(), media_type="text/csv",
            headers={"Content-Disposition":
                     f'attachment; filename="mcp-calls-{stamp}{partial}.csv"'})

    # -- authoring help (static; config editor) -----------------------------

    @app.get(Routes.CONFIG_SCHEMA, tags=["authoring"])
    def get_config_schema() -> dict:
        return _guard(impl.get_config_schema)

    @app.get(Routes.VARIATION_TYPES, response_model=VariationTypesResponse, tags=["authoring"])
    def list_variation_types() -> VariationTypesResponse:
        return _guard(impl.list_variation_types)

    @app.get(Routes.variation_asset("{name}", "{path:path}"), tags=["authoring"])
    def variation_asset(name: str, path: str):
        """Serve a variation plugin's web-preview asset (Module Federation remote).

        External variation plugins ship a built ``remoteEntry.js`` + chunks as
        package data under their ``WEB_PREVIEW`` dir; the config editor loads them
        at runtime. Built-in types have no assets (they render host-native).
        """
        from fastapi.responses import FileResponse  # pylint: disable=import-outside-toplevel
        return FileResponse(str(_guard(lambda: _resolve_variation_asset(name, path))))

    @app.get(Routes.panel_types_asset("{name}", "{path:path}"), tags=["authoring"])
    def panel_type_asset(name: str, path: str):
        """Serve a package-provided run-view panel's web asset (Module Federation remote).

        A panel plugin (entry-point group ``robovast.panel_types``) ships a built
        ``remoteEntry.js`` + chunks as package data under its ``WEB_PANEL`` dir; the run
        view loads them at runtime. Core built-in panels have no assets (host-native)."""
        from fastapi.responses import FileResponse  # pylint: disable=import-outside-toplevel
        return FileResponse(str(_guard(
            lambda: _resolve_plugin_asset("robovast.panel_types", name, path, "WEB_PANEL"))))

    @app.get(Routes.campaign_scene("{campaign_id}"), response_model=SceneStatus,
             tags=["results"])
    def campaign_scene_status(campaign_id: str, config_name: str = "", run_id: str = ""):
        """Is this run's 3D geometry ready, and if not what is happening about it.

        Pure by design: never starts a build (that is the POST below), because a GET that launched a
        2 GB image pull would fire on a browser prefetch or a strict-mode double render."""
        return _guard(lambda: impl.campaign_scene_status(campaign_id, config_name, run_id))

    @app.post(Routes.campaign_scene_run("{campaign_id}"), response_model=ActionResult,
              tags=["results"])
    def run_campaign_scene(campaign_id: str, config_name: str = "", run_id: str = ""):
        """Build this run's geometry unless it is cached, and return at once.

        Joins an in-flight build of the same world instead of starting a second; one build serves every
        campaign that used that world. Poll the GET above."""
        return _guard(lambda: impl.run_campaign_scene(campaign_id, config_name, run_id))

    @app.post(Routes.campaign_screenshot("{campaign_id}"), tags=["results"])
    def campaign_screenshot(campaign_id: str, config_name: str = "", run_id: str = "0",
                            at: Optional[float] = None,
                            view: List[str] = Query(default=[]),
                            focus: List[str] = Query(default=[]),
                            camera: str = "", size: str = "960x720"):
        """Re-render one moment of a run from a viewpoint you choose, as a PNG.

        A POST because it *runs* the simulator, in the campaign's own pinned image — the same
        reason ``scene/run`` is one. Unlike that build it is synchronous and has no status
        sibling: a screenshot is keyed on a camera pose and a moment, so nothing is cacheable
        and there is nothing to poll. Seconds when the image is on the node, minutes when it
        has to be pulled first.

        ``view`` is repeated ``key=value`` (``?view=azimuth=90&view=distance=12``)."""
        from fastapi.responses import FileResponse  # pylint: disable=import-outside-toplevel

        from robovast.common.simulators import parse_view  # pylint: disable=import-outside-toplevel

        frame = _guard(lambda: impl.campaign_screenshot(
            campaign_id, config_name, run_id, at=at, view=parse_view(view),
            focus=list(focus), camera=camera or None, size=size))
        # The render is kept, so there is nothing to delete once it is sent. Where it is kept
        # travels as a header: the body is the PNG itself.
        return FileResponse(frame.path, media_type="image/png", headers={
            "Content-Location": Routes.campaign_screenshot_frame(campaign_id, frame.name)})

    @app.get(Routes.campaign_screenshot_frame("{campaign_id}", "{name}"), tags=["results"])
    def campaign_screenshot_frame(campaign_id: str, name: str):
        """A render ``POST .../screenshot`` kept, fetched again by the name it was kept under.

        Kept for a bounded time and count (``robovast.service.screenshot``); a 404 once it is
        gone. Its bytes never change under its name, so it is served as immutable."""
        from fastapi.responses import FileResponse  # pylint: disable=import-outside-toplevel
        return FileResponse(str(_guard(
            lambda: impl.resolve_campaign_screenshot(campaign_id, name))),
            media_type="image/png", headers={"Cache-Control": IMMUTABLE_CACHE_CONTROL})

    @app.get(Routes.campaign_scene_asset("{campaign_id}", "{path:path}"), tags=["results"])
    def campaign_scene_asset(campaign_id: str, path: str, request: Request):
        """Serve one file of a cached scene (``<key>/scene.glb``), compressed as the request accepts.

        Served like a panel bundle rather than from ``/results``: the scene is not in the campaign's
        results at all, it is in the service's shared cache. The cache writes a gzip sibling beside
        the scene when it builds it (:data:`robovast.service.scene_cache.PRECOMPRESSED`), served to a
        request that accepts it, so no response is compressed per request.

        Cached by the browser for good (:data:`IMMUTABLE_CACHE_CONTROL`), because ``<key>`` names what
        the entry was compiled from: :func:`scene_cache.cache_key` fingerprints the image digest, the
        world, its overrides and the bytes of every campaign file it reads, and an entry is written
        once under its key and never rewritten (``scene_cache.generate`` returns a complete entry
        untouched). Different geometry is a different key, so a different URL; a run switch between
        runs of one world then costs no request for its assets at all. ``/results`` files get no
        such header: their paths name a location, not the bytes in it."""
        return precompressed_response(
            _guard(lambda: impl.resolve_campaign_scene_asset(campaign_id, path)),
            request.headers.get("accept-encoding", ""),
            headers={"Cache-Control": IMMUTABLE_CACHE_CONTROL})

    @app.get(Routes.workspace_scene("{workspace_id}"), response_model=SceneStatus,
             tags=["authoring"])
    def workspace_scene_status(workspace_id: str, path: str = ""):
        """Is this project's world compiled, and if not what is happening about it.

        The config view's geometry. Pure, exactly like the campaign one — and behind the same
        cache, so a project and a campaign launched from it share an entry."""
        return _guard(lambda: impl.workspace_scene_status(workspace_id, path))

    @app.post(Routes.workspace_scene_run("{workspace_id}"), response_model=ActionResult,
              tags=["authoring"])
    def run_workspace_scene(workspace_id: str, path: str = ""):
        """Compile this project's world unless it is cached, and return at once."""
        return _guard(lambda: impl.run_workspace_scene(workspace_id, path))

    @app.get(Routes.workspace_scene_asset("{workspace_id}", "{path:path}"), tags=["authoring"])
    def workspace_scene_asset(workspace_id: str, path: str, request: Request):
        """One file of a cached scene, for the config view's loader, compressed as the campaign
        one is."""
        return precompressed_response(
            _guard(lambda: impl.resolve_workspace_scene_asset(workspace_id, path)),
            request.headers.get("accept-encoding", ""))

    @app.get(Routes.campaign_panel_asset("{campaign_id}", "{path:path}"), tags=["authoring"])
    def campaign_panel_asset(campaign_id: str, path: str):
        """Serve a user-authored ``custom`` panel's bundle, staged into the campaign's
        immutable ``_config/`` snapshot (Module Federation remoteEntry + chunks)."""
        from fastapi.responses import FileResponse  # pylint: disable=import-outside-toplevel
        return FileResponse(str(_guard(
            lambda: impl.resolve_campaign_panel_asset(campaign_id, path))))

    # -- workspaces ---------------------------------------------------------

    @app.post(Routes.WORKSPACES, response_model=WorkspaceInfo, tags=["workspaces"])
    def create_workspace(request: CreateWorkspaceRequest) -> WorkspaceInfo:
        return _guard(lambda: impl.create_workspace(request))

    @app.get(Routes.WORKSPACES, response_model=ListWorkspacesResponse, tags=["workspaces"])
    def list_workspaces() -> ListWorkspacesResponse:
        return _guard(impl.list_workspaces)

    @app.get(Routes.workspace("{workspace_id}"), response_model=WorkspaceInfo, tags=["workspaces"])
    def get_workspace(workspace_id: str) -> WorkspaceInfo:
        return _guard(lambda: impl.get_workspace(workspace_id))

    @app.delete(Routes.workspace("{workspace_id}"), response_model=ActionResult, tags=["workspaces"])
    def delete_workspace(workspace_id: str) -> ActionResult:
        return _guard(lambda: impl.delete_workspace(workspace_id))

    @app.get(Routes.workspace_archive("{workspace_id}"), tags=["workspaces"])
    def download_workspace_archive(workspace_id: str):
        """Stream the workspace's project files as a ``tar.gz``.

        Backs the config editor's download button and ``vast workspace download``, which
        is how a project leaves this service to be worked on somewhere else. One
        top-level directory holding the tree, so what lands extracts on its own and can
        be handed back to any service as a workspace archive.

        Not on the data routes: those serve the results volume, and a workspace is
        neither on it nor reachable from the cluster's data container.
        """
        from fastapi.responses import StreamingResponse  # pylint: disable=import-outside-toplevel

        # The id before the stream: a caller may name a workspace, and the name is the one
        # thing that must not reach a Content-Disposition -- what a browser saves is
        # whatever this says.
        info = _guard(lambda: impl.get_workspace(workspace_id))
        return StreamingResponse(
            _guard(lambda: impl.workspace_tar_stream(info.workspace_id)),
            media_type="application/gzip",
            headers={"Content-Disposition":
                     f'attachment; filename="{info.workspace_id}.tar.gz"'})

    @app.post(Routes.workspace_share("{workspace_id}"), response_model=ShareWorkspaceArchive,
              tags=["workspaces"])
    def export_workspace(workspace_id: str) -> ShareWorkspaceArchive:
        return _guard(lambda: impl.export_workspace(workspace_id))

    # -- validation / preview (config editor) -------------------------------

    @app.post(Routes.workspace_validate("{workspace_id}"), response_model=ValidationReport,
              tags=["workspaces"])
    def validate_project(
        workspace_id: str, path: str = Body("", embed=True),
        check_world: bool = Body(True, embed=True),
        check_scenario: bool = Body(True, embed=True),
    ) -> ValidationReport:
        return _guard(lambda: impl.validate_project(workspace_id, path, check_world,
                                                    check_scenario))

    @app.post(Routes.workspace_preview("{workspace_id}"), response_model=PreviewResponse,
              tags=["workspaces"])
    def preview_configurations(
        workspace_id: str, max_configs: int = Body(0, embed=True),
        path: str = Body("", embed=True), wait: bool = Body(True, embed=True),
    ) -> PreviewResponse:
        return _guard(lambda: impl.preview_configurations(workspace_id, max_configs, path, wait))

    @app.post(Routes.workspace_world("{workspace_id}"), response_model=WorldDescription,
              tags=["workspaces"])
    def describe_world(
        workspace_id: str, path: str = Body("", embed=True),
        targets: str = Body("", embed=True), entities: bool = Body(False, embed=True),
    ) -> WorldDescription:
        return _guard(lambda: impl.describe_world(workspace_id, path, targets, entities))

    # -- file side channel: grant + raw PUT ---------------------------------

    @app.post(Routes.UPLOADS, response_model=UploadGrant, tags=["uploads"])
    def create_upload(request: CreateUploadRequest) -> UploadGrant:
        """Grant a one-time PUT for a ``/sources`` address.

        Not under ``/workspaces/{id}/``: the request already names the workspace in its
        address, and a path segment that had to agree with it would be an argument the
        handler either ignores (it did) or has to re-check.
        """
        grant = _guard(lambda: impl.create_upload(request))
        grant.url = f"{Routes.upload(grant.token)}"
        return grant

    @app.put(Routes.UPLOAD, response_model=FileMeta, tags=["uploads"])
    async def put_upload(token: str, req: Request) -> FileMeta:
        """Redeem a one-time TTL token and store the raw body.

        This is the token-free path: the client streams bytes here directly
        (``curl -X PUT --data-binary @file``), so run files, notebooks and
        binaries never pass through an LLM's context.
        """
        import anyio  # pylint: disable=import-outside-toplevel
        body = await req.body()
        redeem = impl.redeem_upload
        # Write and hash on a worker thread: this route is async to read the body, and a
        # write on the event loop would stall every other request for as long as the disk
        # takes to answer.
        return await anyio.to_thread.run_sync(lambda: _guard(lambda: redeem(token, body)))

    # -- taking a campaign in: grant + streamed PUT, then one import op ------

    @app.post(Routes.CAMPAIGN_ARCHIVES, response_model=UploadGrant, tags=["results"])
    def create_archive_upload() -> UploadGrant:
        """Grant a one-time PUT for a campaign archive.

        Separate from ``POST /uploads`` because that one addresses ``/sources``: it needs
        workspaces configured, and an archive is not project input.
        """
        grant = _guard(impl.create_archive_upload)
        grant.url = f"{Routes.campaign_archive_upload(grant.token)}"
        return grant

    @app.put(Routes.CAMPAIGN_ARCHIVE_UPLOAD, response_model=StagedArchive, tags=["results"])
    async def put_campaign_archive(token: str, req: Request) -> StagedArchive:
        """Redeem a one-time token and stream a campaign archive to disk.

        **Streamed, not buffered** — unlike ``PUT /uploads/{token}``, whose payload is a
        ``.vast`` or a notebook. A campaign archive is routinely gigabytes, and reading one
        into memory to write it straight back out would put the service's own footprint at
        the mercy of what somebody uploads.

        Stores the bytes and stops there: ``POST /campaigns/import`` is the import, for this
        and every other caller, so the operation has a single implementation.
        """
        # Every file operation on a worker thread: a chunk written on the event loop holds
        # every other request for as long as the disk takes, and a filling disk takes long.
        import anyio  # pylint: disable=import-outside-toplevel
        staged = await anyio.to_thread.run_sync(
            lambda: _guard(lambda: impl.redeem_archive_upload(token)))
        size = 0
        try:
            async with await anyio.open_file(staged, "wb") as fh:
                async for chunk in req.stream():
                    await fh.write(chunk)
                    size += len(chunk)
        except OSError as e:
            await anyio.Path(staged).unlink(missing_ok=True)
            if is_storage_full(e):
                raise HTTPException(status_code=507, detail=STORAGE_FULL_DETAIL) from e
            # The reason without the path: where the service stages uploads is nothing the
            # caller can use.
            raise HTTPException(
                status_code=500,
                detail=f"could not store the archive: {e.strerror or type(e).__name__}") from e
        except Exception:
            # A dropped connection leaves a truncated tarball that would only fail at import.
            await anyio.Path(staged).unlink(missing_ok=True)
            raise
        return StagedArchive(path=str(staged), size=size)

    @app.get(Routes.SHARE_ARCHIVES, response_model=ShareListing, tags=["results"])
    def list_share_archives() -> ShareListing:
        """What the configured share holds, read with this service's own credentials.

        For the web UI, which can hold none of its own. ``configured=false`` when this
        service has no share -- a different answer from an empty one, and a client that
        conflated them would offer to import from nowhere.
        """
        return _guard(impl.list_share_archives)

    @app.post(Routes.CAMPAIGN_IMPORT, response_model=CampaignRef, tags=["results"])
    def import_campaign(request: ImportCampaignRequest) -> CampaignRef:
        """Take a campaign in -- from a staged upload, a host path, or the share.

        Registration is the point: listings and the web UI answer from ``campaign.db``, so an
        archive that is merely extracted lists blank. An older archive migrates on the way in
        -- the ``.vast`` ladder in memory, the store on open -- and a raw one is postprocessed
        after it lands, since it arrives without the tables anybody would query.

        Returns as soon as the import is under way, with the id of the campaign that is
        already listed at phase ``importing`` -- the same shape ``create`` and ``retrigger``
        answer with, because all three mean "a campaign now exists, go watch it". Per-stage
        verdicts are written to its ``_execution/import.json``, because "import failed"
        would hide which stage did and what recovers it.
        """
        return _guard(lambda: impl.import_campaign(request))

    # -- files: one address space -------------------------------------------
    #
    # ``/results/<campaign>/<path>`` and ``/sources/<workspace>/<path>``: the address a
    # caller passes to ``read_file`` is literally the URL that serves it (see
    # :mod:`robovast.client.file_address`). Content lives in its own namespaces rather
    # than under ``/campaigns/{id}/`` or ``/workspaces/{id}/`` because those are control
    # namespaces whose literal segments would shadow user-chosen file names.
    #
    # ``/results`` is read-only by *registration*: no PUT/POST/DELETE route exists under
    # it, so a write is a 405 from the router rather than a check each handler must
    # remember. The permission is the prefix, dispatched once.
    #
    # A trailing slash means "directory" — ``/results/<c>/nav/`` lists, ``/results/<c>/nav``
    # reads — and a listing suffixes its directory entries the same way, so the shape a
    # caller sees in a response is the shape it sends back. A bare owner
    # (``/results/<c>``) is registered separately and always lists: it can only be a
    # directory, and 404-ing the most obvious URL in the address space would be a poor
    # way to teach it.

    def _serve_address(address: str, as_: str, lines: int, offset: int,
                       recursive: bool, detail: bool, limit: int):
        if file_address.is_directory(address):
            if as_:
                raise HTTPException(
                    status_code=400,
                    detail=f"{address!r} is a directory; 'as' selects a "
                           "representation of a file")
            return _guard(lambda: impl.list_files(address, recursive, detail,
                                                  offset, limit))
        if as_ == "text":
            return _guard(lambda: impl.read_file(address, lines, offset))
        import mimetypes  # pylint: disable=import-outside-toplevel

        from fastapi.responses import FileResponse  # pylint: disable=import-outside-toplevel
        media_type = mimetypes.guess_type(address)[0] or "application/octet-stream"

        # Always a path, never a buffer. A campaign's rosbag runs to tens of megabytes and
        # beyond, and reading it whole per request costs that much service memory to hand
        # back bytes it never looks at. FileResponse also brings Range and conditional
        # requests, which is what lets a browser seek a .webm rather than download it
        # before playing.
        #
        # `impl.local_file` is asked for outright rather than probed with getattr: every
        # transport implements it (they all subclass ServiceBase), so a presence check
        # could only ever succeed, so a branch guarded on it -- buffering the bytes for "an
        # implementation with no path" -- is unreachable.
        return _guard(lambda: FileResponse(impl.local_file(address), media_type=media_type))

    @app.get(Routes.RESULTS + "/{campaign_id}/{path:path}", tags=["files"])
    def get_results_file(campaign_id: str, path: str,
                         as_: Literal["", "text"] = Query("", alias="as"), lines: int = 200,
                         offset: int = 0, recursive: bool = False,
                         detail: bool = False, limit: int = 100):
        """A campaign's outputs: one file's bytes, its text page, or a directory listing."""
        return _serve_address(file_address.format_address(
            file_address.RESULTS, campaign_id, path), as_, lines,
                              offset, recursive, detail, limit)

    @app.get(Routes.SOURCES + "/{workspace_id}/{path:path}", tags=["files"])
    def get_sources_file(workspace_id: str, path: str,
                         as_: Literal["", "text"] = Query("", alias="as"), lines: int = 200,
                         offset: int = 0, recursive: bool = False,
                         detail: bool = False, limit: int = 100):
        """A workspace's authored inputs — same representations as ``/results``."""
        return _serve_address(file_address.format_address(
            file_address.SOURCES, workspace_id, path), as_, lines,
                              offset, recursive, detail, limit)

    @app.get(Routes.RESULTS + "/{campaign_id}", tags=["files"])
    def list_results_root(campaign_id: str, recursive: bool = False,
                          detail: bool = False, offset: int = 0, limit: int = 100):
        """A campaign root, with or without the trailing slash — always a listing."""
        return _guard(lambda: impl.list_files(
            file_address.format_address(file_address.RESULTS, campaign_id),
            recursive, detail, offset, limit))

    @app.get(Routes.SOURCES + "/{workspace_id}", tags=["files"])
    def list_sources_root(workspace_id: str, recursive: bool = False,
                          detail: bool = False, offset: int = 0, limit: int = 100):
        """A workspace root, with or without the trailing slash — always a listing."""
        return _guard(lambda: impl.list_files(
            file_address.format_address(file_address.SOURCES, workspace_id),
            recursive, detail, offset, limit))

    @app.put(Routes.SOURCES + "/{workspace_id}/{path:path}", response_model=FileMeta,
             tags=["files"])
    def put_sources_file(workspace_id: str, path: str,
                         content: str = Body("", embed=True)) -> FileMeta:
        """Write a ``.vast``/``.osc`` file inline (other types → the upload grant)."""
        return _guard(lambda: impl.write_file(WriteFileRequest(
            address=file_address.format_address(file_address.SOURCES, workspace_id,
                                                path),
            content=content)))

    @app.post(Routes.SOURCES + "/{workspace_id}/{path:path}", response_model=FileMeta,
              tags=["files"])
    def edit_sources_file(workspace_id: str, path: str,
                          old_string: str = Body("", embed=True),
                          new_string: str = Body("", embed=True)) -> FileMeta:
        """Replace a unique substring — the token-cheap validate→fix loop."""
        return _guard(lambda: impl.edit_file(EditFileRequest(
            address=file_address.format_address(file_address.SOURCES, workspace_id,
                                                path),
            old_string=old_string, new_string=new_string)))

    @app.delete(Routes.SOURCES + "/{workspace_id}/{path:path}", response_model=ActionResult,
                tags=["files"])
    def delete_sources_file(workspace_id: str, path: str) -> ActionResult:
        """Delete a file in a workspace. There is no such route under ``/results``:
        result files are read-only by registration, so deleting one is a 405."""
        return _guard(lambda: impl.delete_file(
            file_address.format_address(file_address.SOURCES, workspace_id, path)))

    @app.post(Routes.CAMPAIGNS, response_model=CampaignRef, tags=["campaigns"])
    def create_campaign(request: CreateCampaignRequest,
                        http_request: Request) -> CampaignRef:
        # The name comes from the authenticated caller, never from the body: a client
        # could otherwise send one name in the header and another here, and the record
        # would answer a question nobody asked. Self-declared either way — that is what
        # a shared secret permits — but at least it is the same claim throughout.
        principal = getattr(http_request.state, "principal", None)
        request = request.model_copy(
            update={"created_by": (principal.display_name if principal else None) or ""})
        return _guard(lambda: impl.create_campaign(request))

    @app.get(Routes.CAMPAIGNS, response_model=ListCampaignsResponse, tags=["campaigns"])
    def list_campaigns(limit: int = 20, offset: int = 0,
                       sort: CampaignSortKey = "recent",
                       order: SortOrder = "desc") -> ListCampaignsResponse:
        """The campaign listing: live campaigns first, then ordered by ``sort``/``order``.

        ``sort`` is ``recent`` (when a campaign ended, or started while it is live) or
        ``size`` (its recorded results size); ``order`` is ``desc`` or ``asc``. Any other
        value is refused with 422.
        """
        from robovast.service.interface import \
            ListCampaignsRequest  # pylint: disable=import-outside-toplevel
        return _guard(
            lambda: impl.list_campaigns(ListCampaignsRequest(
                limit=limit, offset=offset, sort=sort, order=order)))

    @app.get(Routes.CAMPAIGNS_STREAM, tags=["campaigns"])
    async def stream_campaigns(request: Request, sort: CampaignSortKey = "recent",
                               order: SortOrder = "desc"):
        """Server-sent events: the campaign list, pushed on every change.

        Ordered as ``GET /campaigns`` is, by the same ``sort``/``order``.
        """
        return StreamingResponse(
            _sse_campaign_list(request, sort, order),
            media_type="text/event-stream", headers=_sse_headers)

    @app.get(Routes.campaign_status("{campaign_id}"), response_model=StatusResponse,
             tags=["campaigns"])
    def get_status(campaign_id: str) -> StatusResponse:
        # Attached here rather than derived by each caller, so `stall_report`'s gates are the
        # only ones: from `progress_since` and the deadline alone a caller has to reproduce
        # them, and any gate it omits becomes a stall the contract itself refuses to assert.
        return status_response(_guard(lambda: impl.get_status(campaign_id)))

    @app.get(Routes.campaign_search_history("{campaign_id}"), response_model=SearchHistory,
             tags=["campaigns"])
    def get_search_history(campaign_id: str) -> SearchHistory:
        return _guard(lambda: impl.get_search_history(campaign_id))

    @app.get(Routes.campaign_logs("{campaign_id}"), response_model=CampaignLogChunk,
             tags=["campaigns"])
    def get_campaign_logs(campaign_id: str, cursor: str = "", phase: str = "",
                          min_level: str = "", grep: str = "") -> CampaignLogChunk:
        """A campaign's infrastructure log rows after *cursor*, running or finished."""
        return _guard(lambda: impl.get_campaign_logs(
            campaign_id, cursor, phase=phase or None, min_level=min_level or None,
            grep=grep or None))

    @app.get(Routes.campaign_jobs("{campaign_id}"), response_model=ListJobsResponse,
             tags=["campaigns"])
    def list_jobs(campaign_id: str) -> ListJobsResponse:
        return _guard(lambda: impl.list_jobs(campaign_id))

    @app.get(Routes.job_log("{campaign_id}"), response_model=JobLogChunk, tags=["campaigns"])
    def get_job_log(campaign_id: str, job_name: str, cursor: str = "") -> JobLogChunk:
        """A job's log rows after *cursor*, running or finished. ``job_name`` is a listed
        job or a run's ``<config>/<run>``."""
        return _guard(lambda: impl.get_job_log(campaign_id, job_name, cursor))

    @app.get(Routes.campaign_logs_stream("{campaign_id}"), tags=["campaigns"])
    async def stream_campaign_logs(campaign_id: str, request: Request, cursor: str = "",
                                   phase: str = "", min_level: str = "", grep: str = ""):
        """Server-sent events: a campaign's infrastructure log rows as they are written
        (``Last-Event-ID`` resumes; the same filters as the pull). A finished campaign is
        served too; see ``_sse_rows_stream``."""
        return StreamingResponse(
            _sse_rows_stream(
                request,
                lambda cur: impl.get_campaign_logs(
                    campaign_id, cur, phase=phase or None, min_level=min_level or None,
                    grep=grep or None),
                lambda: impl.campaign_log_watch(campaign_id),
                request.headers.get("last-event-id") or cursor),
            media_type="text/event-stream", headers=_sse_headers)

    @app.get(Routes.job_state("{campaign_id}"), response_model=JobState, tags=["campaigns"])
    def get_job_state(campaign_id: str, job_name: str) -> JobState:
        return _guard(lambda: impl.get_job_state(campaign_id, job_name))

    @app.post(Routes.job_exec("{campaign_id}"), response_model=ExecResult, tags=["campaigns"])
    def exec_in_job(campaign_id: str, job_name: str, command: str,
                    container: str = "scenario", source: str = "api") -> ExecResult:
        return _guard(lambda: impl.exec_in_job(campaign_id, job_name, command, container, source))

    @app.get(Routes.job_log_stream("{campaign_id}"), tags=["campaigns"])
    async def stream_job_log(campaign_id: str, request: Request, job_name: str):
        """Server-sent events: one job's log rows as they are written (``Last-Event-ID``
        resumes). ``job_name`` as for ``get_job_log``. A finished job is served too; see
        ``_sse_rows_stream``."""
        return StreamingResponse(
            _sse_rows_stream(
                request,
                lambda cur: impl.get_job_log(campaign_id, job_name, cur),
                lambda: impl.job_log_watch(campaign_id, job_name),
                request.headers.get("last-event-id") or ""),
            media_type="text/event-stream", headers=_sse_headers)

    @app.get(Routes.job_tap("{campaign_id}"), tags=["campaigns"])
    async def tap_job(campaign_id: str, request: Request, job_name: str,
                      selection: str = "", max_seconds: int = TAP_MAX_S):
        """Server-sent events: a tap on a **running** job, relaying what its simulator
        publishes now for at most ``max_seconds`` (capped at the service's bound). ``line``
        events carry the lines, ``eof`` the exit code; ``selection`` is comma-separated and
        means topics in the ROS shape, empty for the topic list. Recorded as a probe of the
        run; see ``_sse_tap_stream``."""
        names = [name for name in selection.split(",") if name.strip()]
        return StreamingResponse(
            _sse_tap_stream(request, campaign_id, job_name, names, max_seconds),
            media_type="text/event-stream", headers=_sse_headers)

    @app.post(Routes.campaign_stop("{campaign_id}"), response_model=ActionResult, tags=["campaigns"])
    def stop(campaign_id: str) -> ActionResult:
        return _guard(lambda: impl.stop(campaign_id))

    @app.post(Routes.campaign_scheduling("{campaign_id}"), response_model=ActionResult,
              tags=["campaigns"],
              description="Set how the queue treats a campaign: its rank, whether it admits "
                          "new runs, or both. Ordering only — nothing already running stops.")
    def set_campaign_scheduling(campaign_id: str, priority: "int | None" = None,
                                paused: "bool | None" = None) -> ActionResult:
        return _guard(lambda: impl.set_campaign_scheduling(campaign_id, priority, paused))

    @app.post(Routes.job_stop("{campaign_id}"), response_model=ActionResult,
              tags=["campaigns"])
    def stop_job(campaign_id: str, job_name: str, reason: "str | None" = None,
                 source: str = "api") -> ActionResult:
        return _guard(lambda: impl.stop_job(campaign_id, job_name, reason, source))

    @app.post(Routes.campaign_retrigger_workspace("{campaign_id}"), response_model=WorkOrder,
              tags=["campaigns"],
              description="Materialise this campaign as a workspace with its config migrated as "
                          "far as it could be and a marker at every decision left. Nothing is "
                          "launched. For a config no migration step can carry forward.")
    def materialize_retrigger_workspace(
        campaign_id: str, workspace_name: str = Body("", embed=True)
    ) -> WorkOrder:
        return _guard(lambda: impl.materialize_retrigger_workspace(campaign_id, workspace_name))

    @app.get(Routes.campaign_retrigger_check("{campaign_id}"), response_model=RetriggerReport,
             tags=["campaigns"],
             description="Whether this campaign can be re-run, reported per axis (config "
                         "version, container protocol, images, plugins, asset providers). "
                         "Changes nothing and starts no container, so it is the cheap thing "
                         "to call before a retrigger.")
    def check_retrigger(campaign_id: str) -> RetriggerReport:
        return _guard(lambda: impl.check_retrigger(campaign_id))

    @app.post(Routes.campaign_retrigger("{campaign_id}"), response_model=CampaignRef,
              tags=["campaigns"],
              description="Launch a new campaign from an existing one's frozen config, "
                          "running exactly the image digests its launch record holds and "
                          "resolving none again. The source campaign is not modified. Refused "
                          "(400) when the pre-flight blocks on an axis, naming each one; force "
                          "launches anyway, except past a record lacking a digest for "
                          "something the campaign runs.")
    def retrigger_campaign(campaign_id: str,
                           force: bool = Body(False, embed=True)) -> CampaignRef:
        return _guard(lambda: impl.retrigger_campaign(campaign_id, force))

    @app.delete(Routes.campaign("{campaign_id}"), response_model=ActionResult, tags=["campaigns"])
    def delete_campaign(campaign_id: str) -> ActionResult:
        # Wholesale delete of one campaign's durable home. Refuses a running
        # campaign (409 via _guard's RuntimeError mapping); idempotent otherwise.
        return _guard(lambda: impl.delete_campaign(campaign_id))

    @app.post(Routes.CAMPAIGNS_DELETE, response_model=DeleteCampaignsResponse,
              tags=["campaigns"],
              description="Delete several campaigns, each as the single delete would. Not "
                          "all-or-nothing: a running campaign or an id that is not a "
                          "campaign id is that id's outcome, not a refusal of the call, so "
                          "the answer is 200 with one result per id -- read each one.")
    def delete_campaigns(request: DeleteCampaignsRequest) -> DeleteCampaignsResponse:
        return _guard(lambda: impl.delete_campaigns(request))

    # -- image builds -------------------------------------------------------

    @app.post(Routes.IMAGE_BUILDS, response_model=ImageBuildRef, tags=["image-builds"])
    def build_image(request: BuildImageRequest) -> ImageBuildRef:
        return _guard(lambda: impl.build_image(request))

    @app.get(Routes.image_build_status("{build_id}"), response_model=ImageBuildStatus,
             tags=["image-builds"])
    def get_image_build_status(build_id: str) -> ImageBuildStatus:
        return _guard(lambda: impl.get_image_build_status(build_id))

    @app.get(Routes.image_build_log("{build_id}"), response_model=LogChunk, tags=["image-builds"])
    def get_image_build_log(build_id: str, offset: int = 0) -> LogChunk:
        return _guard(lambda: impl.get_image_build_log(build_id, offset))

    # -- container exec (diagnostic; produces no campaign) ------------------

    @app.post(Routes.EXEC, response_model=ExecResult, tags=["exec"])
    def exec_in_container(request: ExecRequest) -> ExecResult:
        return _guard(lambda: impl.exec_in_container(request))

    @app.delete(Routes.EXEC, response_model=ExecStopResult, tags=["exec"],
                description="Stop the container held for the one source a query parameter "
                            "names (workspace_id, campaign_id or image_family); other "
                            "sources' containers are left alone.")
    def stop_exec_container(workspace_id: str = "", campaign_id: str = "",
                            image_family: str = "") -> ExecStopResult:
        return _guard(lambda: impl.stop_exec_container(
            workspace_id=workspace_id, campaign_id=campaign_id, image_family=image_family))

    @app.post(Routes.EXEC_RESOLVE_IMAGE, response_model=ImageResolution, tags=["exec"])
    def resolve_image(request: ExecRequest) -> ImageResolution:
        return _guard(lambda: impl.resolve_image(request))

    # -- the data plane, in this process --
    #
    # The tar routes (the campaign download, a pod's inputs and outputs, the staged
    # trees) are the data app's (:mod:`robovast.service.data_app`), mounted here so a
    # single-process ``vast serve`` answers them on its one port. The cluster Deployment
    # serves the same router from its own container behind a front, at the same paths.
    from robovast.service.data_app import data_router  # pylint: disable=import-outside-toplevel
    app.include_router(data_router(impl))

    @app.get(Routes.campaign_postprocessing("{campaign_id}"), tags=["results"])
    def get_postprocessing(campaign_id: str):
        return _guard(lambda: impl.get_postprocessing(campaign_id))

    @app.post(Routes.campaign_postprocessing("{campaign_id}"), tags=["results"])
    def update_postprocessing(campaign_id: str, request: UpdatePostprocessingRequest):
        return _guard(lambda: impl.update_postprocessing(request))

    @app.get(Routes.campaign_postprocessing_source("{campaign_id}"),
             response_model=PostprocessingSource, tags=["results"])
    def get_postprocessing_source(campaign_id: str) -> PostprocessingSource:
        return _guard(lambda: impl.get_postprocessing_source(campaign_id))

    @app.post(Routes.campaign_postprocessing_source("{campaign_id}"),
              response_model=PostprocessingSource, tags=["results"])
    def update_postprocessing_source(
        campaign_id: str, request: UpdatePostprocessingSourceRequest
    ) -> PostprocessingSource:
        return _guard(lambda: impl.update_postprocessing_source(request))

    @app.post(Routes.campaign_postprocessing_run("{campaign_id}"), response_model=ActionResult,
              tags=["results"])
    def run_postprocessing(campaign_id: str, request: RunPostprocessingRequest) -> ActionResult:
        return _guard(lambda: impl.run_postprocessing(request))

    @app.post(Routes.campaign_tables_build("{campaign_id}"), response_model=ActionResult,
              tags=["results"])
    def build_campaign_tables(campaign_id: str,
                              request: BuildCampaignTablesRequest) -> ActionResult:
        """Build a finished campaign's tables now; never needed, since each is built on use."""
        return _guard(lambda: impl.build_campaign_tables(request))

    @app.delete(Routes.campaign_tables("{campaign_id}"), response_model=CampaignTablesCleared,
                tags=["results"])
    def clear_campaign_tables(campaign_id: str) -> CampaignTablesCleared:
        """Remove one campaign's built tables to free storage; each is built again on use."""
        return _guard(lambda: impl.clear_campaign_tables(campaign_id))

    @app.post(Routes.campaign_exports("{campaign_id}"), response_model=ExportRef,
              tags=["results"])
    def create_export(campaign_id: str, request: ExportRequest) -> ExportRef:
        """Start an export of the campaign: its tables as files, its records, its bags."""
        return _guard(lambda: impl.create_export(campaign_id, request))

    @app.get(Routes.campaign_export("{campaign_id}", "{export_id}"), response_model=ExportStatus,
             tags=["results"])
    def get_export_status(campaign_id: str, export_id: str) -> ExportStatus:
        """Where an export has got to; its file is on the data plane once it is done."""
        return _guard(lambda: impl.get_export_status(campaign_id, export_id))

    @app.post(Routes.campaign_share_run("{campaign_id}"), response_model=ActionResult, tags=["results"])
    def run_share(campaign_id: str, request: RunShareRequest) -> ActionResult:
        return _guard(lambda: impl.run_share(request))

    # -- results data query (eval viewer) -----------------------------------

    @app.get(Routes.campaign_describe("{campaign_id}"), response_model=DataDescribe, tags=["results"])
    def describe_campaign_data(campaign_id: str) -> DataDescribe:
        return _guard(lambda: impl.describe_campaign_data(campaign_id))

    @app.post(Routes.campaign_query("{campaign_id}"), response_model=DataQueryResult, tags=["results"])
    def query_campaign_data_sql(
        campaign_id: str, sql: str = Body(..., embed=True),
        max_rows: int = Body(500, embed=True),
        max_bytes: int | None = Body(None, embed=True),
        campaigns: list[str] | None = Body(None, embed=True),
    ) -> DataQueryResult:
        """Run a read-only ``SELECT``, scoped to ``campaign_id``.

        ``max_bytes`` raises the reply's size ceiling for a client that renders the rows
        rather than reading them; omitted, it stays at the context-sized default, so an
        agent cannot spend its window on one ``SELECT *`` by forgetting a parameter.

        ``campaigns`` widens the scope to the ids it names -- the A/B comparison, the
        whole search arm. It is a parameter rather than the default because a query that
        spans campaigns by *omission* returns rows of the right shape from the wrong
        experiment, and nothing about the reply says so.
        """
        return _guard(lambda: impl.query_campaign_data_sql(
            campaign_id, sql, max_rows, max_bytes, campaigns))

    @app.get(Routes.campaign_query_csv("{campaign_id}"), tags=["results"])
    def query_campaign_data_csv(campaign_id: str, sql: str):
        """Stream the same read-only ``SELECT`` as CSV, with no row cap.

        The JSON query clamps at 5000 rows and says ``truncated``; this is where the rest
        of the result lives. Streamed, so a result larger than memory is fine at both
        ends, and an MCP tool can hand over this URL instead of spending context on rows.
        """
        from fastapi.responses import StreamingResponse  # pylint: disable=import-outside-toplevel
        # Called inside _guard so a rejected (non-read) query is a 400 with the same
        # message the JSON path gives, rather than a 500 mid-stream.
        rows = _guard(lambda: impl.stream_campaign_query_csv(campaign_id, sql))
        return StreamingResponse(
            rows, media_type="text/csv",
            headers={"Content-Disposition":
                     f'attachment; filename="{campaign_id}-query.csv"'})

    @app.post(Routes.campaign_query_arrow("{campaign_id}"), tags=["results"])
    def query_campaign_data_arrow(campaign_id: str, body: ArrowQueryRequest):
        """Stream the same read-only ``SELECT`` as an Arrow IPC stream: typed, no row cap.

        The CSV twin spells every value as text and a list column as ``[...]``; this keeps
        the types, which is what ``robovast-data`` reads a service's tables through. The
        request's ``tables`` are the caller's own relations -- each an Arrow IPC stream in
        base64 -- registered under their names for this query alone, so a DataFrame a
        notebook made joins the campaign's tables on the service.
        """
        import base64  # pylint: disable=import-outside-toplevel

        import pyarrow as pa  # pylint: disable=import-outside-toplevel
        from fastapi.responses import StreamingResponse  # pylint: disable=import-outside-toplevel
        try:
            tables = {name: pa.ipc.open_stream(base64.b64decode(data)).read_all()
                      for name, data in (body.tables or {}).items()}
        except (ValueError, pa.ArrowInvalid) as exc:
            raise HTTPException(status_code=400,
                                detail=f"tables: not an Arrow IPC stream: {exc}") from exc
        batches = _guard(lambda: impl.stream_campaign_query_arrow(campaign_id, body.sql, tables))
        return StreamingResponse(batches, media_type="application/vnd.apache.arrow.stream")

    @app.get(Routes.campaign_plots("{campaign_id}"), response_model=CampaignPlotsResponse,
             tags=["results"])
    def list_campaign_plots(campaign_id: str) -> CampaignPlotsResponse:
        return _guard(lambda: impl.list_campaign_plots(campaign_id))

    @app.get(Routes.campaign_contribution("{campaign_id}"), response_model=ServedContribution,
             tags=["results"])
    def get_config_contribution(campaign_id: str, config_name: str) -> ServedContribution:
        return _guard(lambda: impl.get_config_contribution(campaign_id, config_name))

    @app.get(Routes.campaign_track_deviation("{campaign_id}"), response_model=TrackDeviation,
             tags=["results"])
    def get_track_deviation(campaign_id: str, config_name: str, run_id: int,
                            source: str = "poses", frame: str = "base_link",
                            marker_label: Optional[str] = None) -> TrackDeviation:
        return _guard(lambda: impl.get_track_deviation(
            campaign_id, config_name, run_id, source=source, frame=frame,
            marker_label=marker_label))

    @app.get(Routes.campaign_panels("{campaign_id}"), response_model=CampaignPanelsResponse,
             tags=["results"])
    def list_campaign_panels(campaign_id: str) -> CampaignPanelsResponse:
        return _guard(lambda: impl.list_campaign_panels(campaign_id))

    @app.get(Routes.campaign_panels_source("{campaign_id}"), response_model=PanelsSource,
             tags=["results"])
    def get_panels_source(campaign_id: str) -> PanelsSource:
        return _guard(lambda: impl.get_panels_source(campaign_id))

    @app.post(Routes.campaign_panels_source("{campaign_id}"), response_model=PanelsSource,
              tags=["results"])
    def update_panels_source(
        campaign_id: str, request: UpdatePanelsSourceRequest
    ) -> PanelsSource:
        return _guard(lambda: impl.update_panels_source(request))

    @app.get(Routes.campaign_visualizations("{campaign_id}"),
             response_model=CampaignVisualizationsResponse, tags=["results"])
    def list_campaign_visualizations(campaign_id: str) -> CampaignVisualizationsResponse:
        return _guard(lambda: impl.list_campaign_visualizations(campaign_id))

    # Sync ``def`` so Starlette runs the (blocking, multi-second) notebook execution in
    # the threadpool, off the event loop. Returns the executed notebook's HTML verbatim
    # for the Explorer's iframe; a cache hit (see notebook_render) makes repeats instant.
    @app.get(Routes.campaign_notebook("{campaign_id}"), tags=["results"])
    def render_campaign_notebook(
        campaign_id: str, workload: str, level: str,
        config_name: str = "", run_id: int | None = None, theme: str = "light",
        batch: int | None = None,
    ):
        from fastapi.responses import HTMLResponse  # pylint: disable=import-outside-toplevel
        try:
            from nbclient.exceptions import \
                CellExecutionError  # pylint: disable=import-outside-toplevel

            from robovast.results_processing.notebook_render import \
                message_page_html  # pylint: disable=import-outside-toplevel
        except ImportError as exc:
            # The notebook toolchain is an optional extra (`robovast[notebooks]`), so a
            # service installed without it serves everything else and only this endpoint
            # is unavailable. Say which piece is missing and what installs it: the raw
            # ModuleNotFoundError reached the browser as a 500 with no detail the
            # Explorer could show, and named nothing to do about it.
            raise HTTPException(
                status_code=503,
                detail=(f"This service cannot render notebooks: {exc}. Install the "
                        "notebook toolchain with: pip install 'robovast[notebooks]'")
            ) from exc

        def _render():
            try:
                return impl.render_campaign_notebook(
                    campaign_id, workload, level, config_name, run_id, theme, batch)
            except CellExecutionError as e:
                # A notebook can `raise SystemExit("...")` to bail cleanly when there's nothing
                # to show (e.g. no rosbag data for this node). Render that as a neutral empty-state
                # page in the iframe rather than a red execution error.
                if getattr(e, "ename", None) == "SystemExit":
                    return message_page_html(e.evalue or "Nothing to display.", theme)
                # A real cell failure: surface the concise "<Error>: <message>" as a 422 so the
                # Explorer shows a readable error instead of a raw 500 ASGI traceback.
                detail = f"{e.ename}: {e.evalue}" if getattr(e, "ename", None) else str(e)
                raise HTTPException(status_code=422,
                                    detail=f"Notebook execution failed — {detail}") from e

        html = _guard(_render)
        return HTMLResponse(content=html)

    # -- package-provided run-data endpoints --------------------------------
    # Installed ``robovast.service_endpoints`` plugins each get a route
    # ``GET /campaigns/{id}/<name>?config_name&run_id&…`` → JSON, dispatched to the plugin
    # handler with a RunDataContext. Registered after the core routes and before the SPA
    # catch-all mount. Cluster-transparent: dispatch resolves the campaign dir via
    # ``impl.campaign_dir``, which is the campaign itself.
    from robovast.service.endpoint_plugin import (  # pylint: disable=import-outside-toplevel
        RunDataContext, core_campaign_segments, load_service_endpoints)

    def _make_endpoint_route(endpoint):
        def route(campaign_id: str, request: Request):
            ctx = RunDataContext(
                campaign_id=campaign_id,
                params=dict(request.query_params),
                data_dir=str(impl.campaign_dir(campaign_id)))
            return _guard(lambda: endpoint.handle(ctx))
        return route

    for _name, _endpoint in load_service_endpoints(core_campaign_segments(app.routes)).items():
        # ``_name`` may contain '/' (namespacing, e.g. "nav/costmap") → a nested path.
        app.add_api_route(
            f"/campaigns/{{campaign_id}}/{_name}",
            _make_endpoint_route(_endpoint), methods=["GET"],
            # Tagged like every other route so the generated route table (and the
            # OpenAPI page) group them; which of these exist depends on what is
            # installed, so the tag says so rather than implying a fixed set.
            tags=["plugin-endpoints"],
            summary=f"Run data from the {_name!r} endpoint plugin.")

    _mount_ui(app)
    return app


def _resolve_plugin_asset(group: str, name: str, rel_path: str, asset_attr: str):
    """Resolve a plugin's web asset file (Module Federation bundle), confined to the
    asset dir the plugin class declares via *asset_attr* (relative to the class's module).

    Shared by variation-type web previews (``WEB_PREVIEW``) and package-provided run-view
    panels (``WEB_PANEL``). Raises ``KeyError`` (→ 404) for an unknown *name* / no asset
    attr / missing file, ``ValueError`` (→ 400) if *rel_path* escapes the asset directory.
    """
    import inspect  # pylint: disable=import-outside-toplevel
    import os  # pylint: disable=import-outside-toplevel
    from importlib.metadata import entry_points  # pylint: disable=import-outside-toplevel

    cls = next((ep.load() for ep in entry_points(group=group)
                if ep.name == name), None)
    if cls is None:
        raise KeyError(f"unknown {group} entry {name!r}")
    asset_rel = getattr(cls, asset_attr, None)
    if not asset_rel:
        raise KeyError(f"{group} entry {name!r} has no {asset_attr}")
    asset_root = (Path(inspect.getfile(cls)).resolve().parent / asset_rel).resolve()
    target = (asset_root / rel_path).resolve()
    if target != asset_root and not str(target).startswith(str(asset_root) + os.sep):
        raise ValueError("path escapes the asset directory")
    if not target.is_file():
        raise KeyError(f"asset not found: {rel_path}")
    return target


def _resolve_variation_asset(name: str, rel_path: str):
    """A variation type's web-preview asset (see :func:`_resolve_plugin_asset`)."""
    return _resolve_plugin_asset("robovast.variation_types", name, rel_path, "WEB_PREVIEW")


def _build_mcp_app(impl: RobovastInterface):
    """The MCP server's ASGI app, already anchored at :data:`MCP_PATH` by FastMCP's own
    default (``fastmcp.settings.streamable_http_path == "/mcp"``) — matching where
    :func:`build_app` wires it in.

    *impl* is handed to the tool layer so a mounted MCP calls the implementation
    **directly** instead of going out over loopback HTTP and back into this same
    process, which would cost a round trip per tool call and a process authenticating
    to itself.
    """
    from robovast.mcp_server.server import create_server  # pylint: disable=import-outside-toplevel
    from robovast.mcp_server.service_access import \
        use_in_process_service  # pylint: disable=import-outside-toplevel
    use_in_process_service(impl)
    return create_server().http_app()


def _ui_dist() -> Optional[Path]:
    """Locate the built web UI, or ``None`` if there is none to serve.

    Three places, in the order that makes each caller see the freshest one it has:

    1. ``ROBOVAST_UI_DIST`` — an explicit override, and how a container image points at
       assets baked in at a path unrelated to the source tree.
    2. ``frontend/ui/dist`` relative to this file — a source checkout, where the live
       ``npm run build`` output is what a developer means, even if a wheel-shaped copy
       also happens to be lying around.
    3. ``robovast/_ui`` inside the installed package — the wheel. Resolving *up* from
       ``__file__`` cannot find it: installed, this module is
       ``site-packages/robovast/service/app.py``, and ``parents[3]`` is above
       site-packages -- which is how a plain ``pip install`` comes to ship no UI at all
       and say nothing about it.
    """
    import os  # pylint: disable=import-outside-toplevel

    candidates = []
    env = os.environ.get("ROBOVAST_UI_DIST")
    if env:
        candidates.append(Path(env))
    candidates.append(Path(__file__).resolve().parents[3] / "frontend" / "ui" / "dist")
    candidates.append(Path(__file__).resolve().parent.parent / "_ui")
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


#: The content codings ``npm run build`` writes beside each compressible file of the web UI
#: (``frontend/ui/precompress.ts``), and the scene cache beside a scene
#: (:data:`robovast.service.scene_cache.PRECOMPRESSED`), by suffix, in the order a response
#: prefers them.
PRECOMPRESSED = (("br", ".br"), ("gzip", ".gz"))


def accepts_encoding(header: str, coding: str) -> bool:
    """Whether an ``Accept-Encoding`` value admits *coding* (RFC 9110, 12.5.3).

    A coding named with ``q=0`` is refused, and ``*`` stands for every coding the value
    does not name.
    """
    weights = {}
    for item in header.split(","):
        name, _, params = item.partition(";")
        weight = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0.0
        if name.strip():
            weights[name.strip().lower()] = weight
    if coding in weights:
        return weights[coding] > 0
    return weights.get("*", 0.0) > 0


#: Media types the platform's ``mimetypes`` table may lack, for files the service serves.
_MEDIA_TYPES = {".glb": "model/gltf-binary", ".gltf": "model/gltf+json"}


def media_type_of(path) -> str:
    """The media type a served file is sent as; ``application/octet-stream`` when unknown.

    One answer for a file and for its precompressed sibling, which is the same representation
    under a ``Content-Encoding``.
    """
    import mimetypes  # pylint: disable=import-outside-toplevel
    import os  # pylint: disable=import-outside-toplevel
    suffix = os.path.splitext(str(path))[1].lower()
    return (_MEDIA_TYPES.get(suffix) or mimetypes.guess_type(str(path))[0]
            or "application/octet-stream")


def precompressed_response(full_path, accept_encoding: str, *, status_code: int = 200,
                           stat_result=None, headers=None):
    """The file, or the precompressed sibling of it (:data:`PRECOMPRESSED`) the request accepts.

    The sibling is its own representation: its own ``ETag`` and length, the original's media
    type, ``Content-Encoding`` naming the coding. ``Vary`` goes on every response for a file that
    has siblings, so a shared cache keeps the representations apart. Nothing is compressed per
    request.
    """
    # pylint: disable=import-outside-toplevel
    import os

    from starlette.responses import FileResponse
    # pylint: enable=import-outside-toplevel
    full_path = str(full_path)
    siblings = [(coding, f"{full_path}{suffix}") for coding, suffix in PRECOMPRESSED
                if os.path.isfile(f"{full_path}{suffix}")]
    chosen = next(((coding, sibling) for coding, sibling in siblings
                   if accepts_encoding(accept_encoding, coding)), None)
    if chosen is None:
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result,
                                media_type=media_type_of(full_path), headers=headers)
    else:
        coding, sibling = chosen
        response = FileResponse(
            sibling, status_code=status_code, stat_result=os.stat(sibling),
            media_type=media_type_of(full_path),
            headers={**(headers or {}), "Content-Encoding": coding})
    if siblings:
        response.headers["Vary"] = "Accept-Encoding"
    return response


def _mount_ui(app) -> None:
    """Serve the built SPA (``frontend/ui/dist``) from the service so the UI starts with it.

    The RobovastInterface routes are registered first and win; this mounts the SPA at
    ``/`` for everything else (``html=True`` serves ``index.html`` at the root). Served
    same-origin with the API, so no CORS.

    A missing build degrades to API-only rather than refusing to start — a service with no
    UI is still a working service. But it **warns**, because the failure is otherwise
    invisible: the UI is the half of the product most people meet first, and "I opened the
    URL and got JSON" is a confusing way to discover it was never built.
    """
    dist = _ui_dist()
    if dist is None:
        logger.warning(
            "web UI build not found — serving API only. Build it with "
            "`cd frontend/ui && npm run build`, or point ROBOVAST_UI_DIST at a built "
            "copy (an image bakes it in and sets that variable).")
        return
    # pylint: disable=import-outside-toplevel
    from fastapi.staticfiles import StaticFiles
    from starlette.datastructures import Headers
    from starlette.staticfiles import NotModifiedResponse
    # pylint: enable=import-outside-toplevel

    class _CachedUi(StaticFiles):
        """``StaticFiles`` that says how long each response may be reused.

        Plain ``StaticFiles`` sends ``ETag`` and ``Last-Modified`` but no
        ``Cache-Control``, which leaves ``index.html`` *heuristically* cacheable: a browser
        may reuse it for a while without asking. That is the one file where reuse is wrong.
        Restarting onto a new build rehashes everything under ``assets/``, so a tab holding
        the previous ``index.html`` asks for chunk names that are gone — and the reload that
        would fix it can be served the same stale document, which makes the UI's Reload
        button a lie.

        The rule is structural rather than a list of filenames, so a new unhashed file added
        to the build is safe by default: Vite content-hashes everything it emits into
        ``assets/``, and only those may be kept.
        """

        IMMUTABLE = "public, max-age=31536000, immutable"

        async def get_response(self, path: str, scope):
            response = await super().get_response(path, scope)
            # "no-cache" is not "do not store": it means revalidate first, and the ETag
            # above turns that into a 304 with no body.
            response.headers["Cache-Control"] = (
                self.IMMUTABLE if path.startswith("assets/") else "no-cache")
            return response

        def file_response(self, full_path, stat_result, scope, status_code=200):
            """The file, or the precompressed sibling of it the request accepts
            (:func:`precompressed_response`), answered with a 304 when it is unchanged."""
            request_headers = Headers(scope=scope)
            response = precompressed_response(
                full_path, request_headers.get("accept-encoding", ""), status_code=status_code,
                stat_result=stat_result)
            if self.is_not_modified(response.headers, request_headers):
                return NotModifiedResponse(response.headers)
            return response

    app.mount("/", _CachedUi(directory=str(dist), html=True), name="ui")
    logger.info("serving web UI from %s", dist)


#: Where the origin comes from, for a service that was deployed rather than started by
#: hand: ``vast cluster setup`` bakes it from the Ingress, because an in-pod service is
#: given no RBAC to read its own. Named here as well as in the cluster service that writes
#: it, since this is the side that reads it and the core must not import the cluster service.
PUBLIC_URL_ENV = "ROBOVAST_PUBLIC_URL"


def bound_origin(host: str, port: int) -> str:
    """The origin this bind can be declared as, or ``""`` for a wildcard.

    A wildcard bind has no single origin: the service is reachable on every address the
    host has, and which one a caller used is not knowable from here. In the deployment
    where that is normal -- a pod, bound ``0.0.0.0`` and reached through an Ingress -- the
    environment carries the answer instead, so declaring nothing here is what lets that
    one through.

    Deliberately stricter than the startup banner's ``display_host``, which guesses
    loopback for a wildcard. That guess is right for the human reading it on this machine
    and wrong for a caller elsewhere, and only one of the two travels.
    """
    if host in ("0.0.0.0", "::"):  # noqa: S104
        return ""
    return f"http://{host}:{port}"


def startup_banner(base_url: str, token: str, *, ephemeral: bool,
                   mount_mcp: bool) -> str:
    """What ``vast serve`` prints for the two clients a person is about to point here.

    Printed rather than logged: these are the lines the person starting the service has
    to act on, and a log level could hide them.

    A **browser** gets a link with the token in it, so "no token was configured" is
    answered by something to click rather than a secret to hunt for -- the shape Jupyter
    has used for years. An **agent** cannot click, so it gets the registration command
    instead, rendered by the same helper ``vast login`` and ``vast service token``
    use: three places hand out access to this service and the header set must not drift
    between them.

    The ephemeral note comes last because it qualifies both, and because it is the whole
    difference between a registration that survives a restart and one that silently stops
    authenticating the next time the service comes up. A configured token needs no note:
    whoever set it can reuse it.
    """
    lines = []
    if ephemeral:
        lines.append(f"  RoboVAST: {base_url}{Routes.LOGIN}?token={token}")
    if mount_mcp:
        from robovast.client.login import mcp_add_command  # pylint: disable=import-outside-toplevel
        lines.append("  For an agent:\n    "
                     + " \\\n      ".join(mcp_add_command(base_url, token)))
    if not lines:
        return ""
    if ephemeral:
        lines.append(
            f"  (no {auth.TOKEN_ENV_VAR} configured, so this token is temporary and "
            f"changes on restart;\n   set it in .env to keep a browser login and an "
            f"agent registration working across restarts)")
    return "\n" + "\n\n".join(lines) + "\n"


def _from_loopback(request) -> bool:
    """Did this request come from the same machine?

    Conservative on purpose: anything unparseable, absent (a Unix socket has no peer
    address) or forwarded counts as *not* loopback, because what this gates -- the
    ``host_path`` settings -- is only useful to a caller that can open the service host's
    filesystem, and being wrong in that direction merely withholds paths it could not have
    used.
    """
    import ipaddress  # pylint: disable=import-outside-toplevel
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    if not host:
        return False
    # Behind a proxy the peer is the proxy, so a forwarded request is never same-host.
    if request.headers.get("x-forwarded-for"):
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _proxy_trust(env) -> tuple:
    """Whether to believe ``X-Forwarded-*``, as ``(proxy_headers, allow_ips)``.

    Behind an Ingress, TLS ends at the controller and the pod is spoken to over plain
    HTTP. uvicorn trusts ``X-Forwarded-Proto`` only from 127.0.0.1 by default and the
    controller reaches us from a cluster IP, so ``request.url.scheme`` was ``"http"``
    and the session cookie silently lost its ``Secure`` flag on every published
    deployment. That cookie *is* the shared token, so a single request to the http://
    port would have sent it in clear text -- and the Ingress' 308 to https does not
    prevent it, because the browser attaches the cookie before it sees the redirect.

    Trusted **only in-pod**, where the port is reachable through the Service alone:
    forging the header there needs cluster access, which already grants far more than a
    scheme does. Off cluster, ``vast serve`` keeps uvicorn's default, stays plain http
    for the developer, and the flag is then correctly absent rather than merely missing.

    Deliberately derived rather than configured: an operator who has to remember a flag
    to keep a cookie ``Secure`` will one day not remember it, and nothing would say so.
    """
    behind_ingress = bool(env.get("KUBERNETES_SERVICE_HOST"))
    return behind_ingress, "*" if behind_ingress else "127.0.0.1"


def serve(impl: RobovastInterface, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
          log_level: str = "info", mount_mcp: bool = True, uds: "str | None" = None) -> None:
    """Run the service in the foreground (blocking) via uvicorn.

    Every request needs the shared token; when none is configured one is minted and
    printed as a clickable login URL, so there is no unauthenticated mode to start by
    accident. Binds ``127.0.0.1`` by default all the same — publishing the service is a
    deliberate act (``vast cluster setup --ingress-host``, which needs TLS unless given
    ``--insecure-http``).

    ``mount_mcp`` (default on) puts the MCP server on this same port, so one URL reaches
    the web UI, the REST API and the tools together.

    ``uds`` listens on a Unix socket instead of *host*:*port*: the cluster Deployment's
    layout, where a front owns the one port and hands the data routes to their own
    process. The mounted data routes are still served -- a front that routes ``/data``
    elsewhere never sends them here, and one that does not gets them from here.
    """
    import uvicorn  # pylint: disable=import-outside-toplevel

    token, ephemeral = auth.resolve_token(None)
    app = build_app(impl, mount_mcp=mount_mcp, auth_token=token)
    _enable_thread_dump_signal()
    mcp_note = ", MCP at /mcp" if mount_mcp else ""
    logger.info("robovast-service listening on %s (OpenAPI at /docs%s)",
                uds or f"{host}:{port}", mcp_note)

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host  # noqa: S104
    # The origin this service will report to clients, published the same way a deployed one
    # receives it -- `setdefault`, so a value baked in at setup always wins and this only
    # answers for a service nobody told. Deliberately not written onto *impl*: `serve` takes
    # a `RobovastInterface`, and the origin is not part of that contract. Behind a front on
    # a socket there is no origin of its own to bound: the front's is what a client reaches.
    import os  # pylint: disable=import-outside-toplevel
    if not uds:
        os.environ.setdefault(PUBLIC_URL_ENV, bound_origin(host, port))
        banner = startup_banner(f"http://{display_host}:{port}", token,
                                ephemeral=ephemeral, mount_mcp=mount_mcp)
        if banner:
            print(banner, flush=True)
    if not ephemeral:
        logger.info("authenticating with the configured %s", auth.TOKEN_ENV_VAR)

    # Where this service's images come from. A persistent service pulling from a dev
    # project for months is easy to forget, so state it once at startup rather than only
    # on demand -- and state it whether or not it was overridden, because "which images
    # is it running?" is the first question when a campaign behaves unexpectedly, and an
    # answer that appears only when someone configured something cannot be relied on.
    #
    # This is the *service default*. A campaign may carry its own project on the request
    # (CreateCampaignRequest.image_project), which is why the line says "default".
    from robovast.common.execution import (  # pylint: disable=import-outside-toplevel
        DEFAULT_IMAGE_PROJECT, default_image_project, default_image_tag)
    project = default_image_project()
    logger.info("RoboVAST image default: %s/*:%s%s", project, default_image_tag(),
                "" if project == DEFAULT_IMAGE_PROJECT else " (ROBOVAST_PROJECT)")

    # Drive uvicorn via an explicit Server so the SSE generators can probe
    # ``should_exit`` (set when a Ctrl+C begins shutdown, before the connection
    # wait) and close their streams instead of hanging it. ``timeout_graceful_
    # shutdown`` is a backstop for any other lingering connection.
    proxy_headers, forwarded_allow_ips = _proxy_trust(os.environ)
    listen = {"uds": uds} if uds else {"host": host, "port": port}
    config = uvicorn.Config(app, log_level=log_level,
                            log_config=_quiet_access_log_config(),
                            proxy_headers=proxy_headers,
                            forwarded_allow_ips=forwarded_allow_ips,
                            timeout_graceful_shutdown=5, **listen)
    server = uvicorn.Server(config)
    app.state.should_exit = lambda: server.should_exit
    server.run()


def _enable_thread_dump_signal() -> None:
    """Make ``kill -USR1 <pid>`` dump every thread's stack to stderr.

    A service that stops answering is diagnosed from *where its threads are parked*, and
    that evidence only exists while it is still hung — by the time anyone restarts it, it
    is gone. Most of this API is sync ``def`` handlers running in anyio's worker
    threadpool, so a hang shows up as N threads inside one blocking call (an S3 read over
    a stalled ``kubectl port-forward``, say) and the dump names it outright. Without this
    the same investigation has to be re-derived from the code every time.

    ``faulthandler.enable()`` also gives a native traceback on a hard crash (segfault in
    a C extension), which the Python-level handler cannot report.
    """
    import faulthandler  # pylint: disable=import-outside-toplevel
    import os  # pylint: disable=import-outside-toplevel
    import signal  # pylint: disable=import-outside-toplevel

    faulthandler.enable()
    # Not on Windows, and not if something else already claimed SIGUSR1: a diagnostic
    # must never be the reason the service fails to start.
    if not hasattr(signal, "SIGUSR1"):
        return
    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=True)
    except (AttributeError, OSError, RuntimeError, ValueError) as e:
        logger.debug("could not register the SIGUSR1 thread dump: %s", e)
        return
    logger.debug("thread dump: kill -USR1 %d", os.getpid())


def _quiet_access_log_config() -> dict:
    """uvicorn logging config that demotes per-request access logs to DEBUG.

    The default access logger emits every ``"GET /... 200 OK"`` line at INFO,
    which drowns out the interesting startup/error output. We reclassify those
    records to DEBUG and raise the access handler to INFO, so they stay hidden
    at the default level but reappear when serving at ``--log-level debug``.
    """
    import copy  # pylint: disable=import-outside-toplevel

    from uvicorn.config import LOGGING_CONFIG  # pylint: disable=import-outside-toplevel

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["demote_access"] = {
        "()": f"{__name__}._DemoteToDebugFilter",
    }
    config["handlers"]["access"]["level"] = "INFO"
    config["loggers"]["uvicorn.access"].setdefault("filters", []).append("demote_access")
    return config


class _DemoteToDebugFilter(logging.Filter):
    """Rewrite a log record's level to DEBUG (attached to the access logger).

    Applied on the *logger* (not the handler) so the demoted level is in place
    before the handler's own INFO threshold is checked, causing the record to
    be dropped at the default level.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
        return True
