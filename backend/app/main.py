# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
from contextlib import suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.services.lab_paths import iter_lab_json_files
from app.services.cluster.protocol import RELEASE_VERSION, ClusterError
from app.routers import (
    api_tokens,
    auth,
    capture,
    cluster,
    docker_images,
    dynamips,
    folder_approvals,
    folders,
    lab_assistant,
    lab_build,
    lab_console_automation,
    lab_console_commands,
    lab_edits,
    lab_link_runtime,
    lab_nvram_recovery,
    lab_operations,
    lab_startup_config,
    lab_faults,
    lab_tasks,
    labs,
    library,
    links,
    listing,
    manage,
    mcp_endpoint,
    networks,
    node_disks,
    recordings,
    snippet_library,
    snippets,
    system,
    users,
    ws,
)
from app.database import engine
from app.config import get_settings
from app.openapi import (
    CONTACT,
    DESCRIPTION,
    LICENSE_INFO,
    OPENAPI_TAGS,
)
from app.request_context import RequestContextMiddleware
from app.services.lab_lock import LabLockTimeout
from app.services.host_net import HostNetInstanceIdMissing, get_instance_id


VERSION = RELEASE_VERSION


def lab_lock_timeout_handler(request: Request, exc: LabLockTimeout) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "2"},
        content={
            "code": 503,
            "status": "fail",
            "message": str(exc) or "Lab is busy; retry in 2s",
        },
    )

settings = get_settings()
app = FastAPI(
    title="nova-ve API",
    version=VERSION,
    description=DESCRIPTION,
    contact=CONTACT,
    license_info=LICENSE_INFO,
    openapi_tags=OPENAPI_TAGS,
    # Doc URLs live under /api/* so the existing Caddy reverse_proxy rule
    # for /api/* exposes them through the public host without needing an
    # extra route.  See deploy/templates/Caddyfile.tpl.
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    swagger_ui_parameters={
        # Persist auth cookies across page reloads and surface request
        # duration in the Try-It-Out panel.
        "persistAuthorization": True,
        "displayRequestDuration": True,
        "docExpansion": "none",
        "filter": True,
    },
)

class McpCorsMiddleware:
    """Allow configured browser clients only on the token-only MCP endpoint."""

    def __init__(self, app, *, origins):
        self.app = app
        self.mcp = CORSMiddleware(
            app, allow_origins=[origin for origin in origins if origin not in {"*", "null"}],
            allow_methods=["POST"], allow_headers=["*"], allow_credentials=False,
        )

    async def __call__(self, scope, receive, send):
        handler = self.mcp if scope.get("type") == "http" and scope.get("path") == "/mcp" else self.app
        await handler(scope, receive, send)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:4173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(McpCorsMiddleware, origins=settings.MCP_ALLOWED_ORIGINS)
# #297: expose the request scope (client address) to the audit writer.
app.add_middleware(RequestContextMiddleware)

app.include_router(auth.router)
app.include_router(api_tokens.router)
app.include_router(mcp_endpoint.router)
app.include_router(cluster.router)
# #436: the capture suffix route must precede the labs catch-all.
app.include_router(capture.router)
app.include_router(docker_images.router)
app.include_router(dynamips.router)
# Ahead of the folder routes, whose ``/{folder_path:path}`` would take these.
app.include_router(folder_approvals.router)
app.include_router(folders.router)
# v2 per-resource routers must be included BEFORE labs.router so they take
# precedence on shared verbs (POST /networks, GET /networks, DELETE /networks).
# The shadowed labs.py handlers set include_in_schema=False, so the generated
# spec documents the handlers that actually run.
app.include_router(links.router)
app.include_router(lab_link_runtime.router)
app.include_router(lab_link_runtime.paired_router)
app.include_router(networks.router)
# #291: /recordings suffix routes must precede the labs catch-all.
app.include_router(recordings.router)
# #429: same for /snippets (eligible, preview, runs) before the labs catch-all.
app.include_router(snippets.router)
app.include_router(lab_assistant.router)
app.include_router(lab_build.router)
app.include_router(lab_console_automation.router)
app.include_router(lab_console_commands.router)
app.include_router(lab_edits.router)
app.include_router(lab_operations.history_router)
app.include_router(lab_startup_config.router)
# #564: /tasks suffix routes must precede the labs catch-all.
app.include_router(lab_tasks.router)
app.include_router(lab_faults.router)
# #796: the /nodes/{node_id}/nvram-recovery-points suffix routes must precede
# the labs catch-all.
app.include_router(lab_nvram_recovery.router)
# #701: the /nodes/{node_id}/disks suffix route must precede the labs catch-all.
app.include_router(node_disks.router)
app.include_router(labs.router)
app.include_router(listing.router)
# #429: the snippet definition library (/api/library/snippets) precedes the
# rest of /api/library so its /snippets prefix is never shadowed.
app.include_router(snippet_library.router)
app.include_router(library.router)
app.include_router(manage.router)
app.include_router(manage.nodes_router)
app.include_router(system.router)
app.include_router(system.public_router)
app.include_router(users.router)
app.include_router(ws.router)

app.add_exception_handler(LabLockTimeout, lab_lock_timeout_handler)
app.add_exception_handler(ClusterError, cluster.cluster_error_handler)
app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
app.add_exception_handler(labs.LabMembershipPathError, labs.lab_access_denied_handler)


@app.on_event("startup")
async def startup():
    labs.node_catalog_service.start()
    # Refuse to serve while a privileged server still reads a service-owned config.
    from app.services.dnsmasq_layout import require_secure_dnsmasq_layout

    await asyncio.to_thread(require_secure_dnsmasq_layout)
    import logging
    _logger = logging.getLogger("nova-ve")
    try:
        instance_id = get_instance_id()
        _logger.info("nova-ve instance ID: %s", instance_id)
    except HostNetInstanceIdMissing as exc:
        _logger.critical(
            "FATAL: instance ID not provisioned — deploy/scripts/provision-ubuntu-2604.sh did not run. "
            "Cannot derive collision-resistant bridge names. %s",
            exc,
        )
        raise SystemExit(1) from exc

    from sqlalchemy import text
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT EXISTS (SELECT FROM information_schema.tables WHERE table_schema='public' AND table_name='users')")
        )
        has_users = result.scalar()
        if not has_users:
            import logging
            logger = logging.getLogger("nova-ve")
            logger.warning(
                "Database tables not found. Run: cd backend && alembic upgrade head && python -m scripts.seed"
            )

    from app.services.node_runtime_service import NodeRuntimeService
    # Issue #225: adopt orphan QEMU processes that survived a backend
    # restart (e.g. systemd KillMode=process or graceful reparent to PID 1)
    # back into the runtime registry before the heartbeat starts marking
    # them stopped. Best-effort — never blocks startup, never raises.
    try:
        _stats = NodeRuntimeService.reconcile_orphan_qemu()
        if _stats.get("adopted"):
            _logger.info(
                "startup reconcile: adopted %d orphan QEMU process(es) (scanned %d)",
                _stats["adopted"], _stats["scanned"],
            )
    except Exception:
        _logger.exception("startup reconcile: orphan-QEMU sweep failed (non-fatal)")

    # #284: converge the labs table with LABS_DIR — drop DB rows whose
    # backing lab JSON was removed out-of-band, so the labs index stops
    # listing ghosts. Best-effort — never blocks startup, never raises.
    try:
        from app.database import async_session_maker
        from app.services.lab_service import LabService
        from app.services.lab_build_store import recover_pending_builds

        async with async_session_maker() as session:
            await recover_pending_builds(session)
            removed = await LabService(session).reconcile_missing_lab_files()
        if removed:
            _logger.info(
                "startup reconcile: removed %d ghost lab row(s): %s",
                len(removed), ", ".join(removed),
            )
    except Exception:
        _logger.exception("startup reconcile: ghost-lab sweep failed (non-fatal)")

    NodeRuntimeService.start_heartbeat()
    # US-402: periodic kernel-side bridge discovery.  Reads cadence from
    # settings on every iteration so live ``NOVA_VE_DISCOVERY_CADENCE_SECONDS``
    # changes land within one cycle once ``get_settings`` cache is cleared.
    NodeRuntimeService.start_discovery()

    # #282: keep recently-used Guacamole auth tokens warm so the first
    # console open after an idle period doesn't pay the cold token path.
    from app.services.guacamole_db_service import start_token_keepalive

    start_token_keepalive()

    # US-206: backend-startup orphan sweep.  Scan the host for nove*/nve* kernel
    # objects that belong to labs no longer on disk (or that survived a crash).
    # Best-effort — never blocks startup, never raises.
    # Sandbox mode (#253): skipped — the sandbox container has no nova-ve
    # kernel objects and the sweeps would only log noise.
    from app.services import host_net as _host_net

    if not _host_net.sandbox_mode():
        try:
            from app.services.lab_service import LabService as _LabService

            _known_lab_ids: set[str] = set()
            _labs_dir = settings.LABS_DIR
            if _labs_dir.exists():
                for _lab_file in iter_lab_json_files(_labs_dir):
                    try:
                        import json as _json
                        _raw = _json.loads(_lab_file.read_text())
                        _lid = str(_raw.get("id", "")).strip()
                        if _lid:
                            _known_lab_ids.add(_lid)
                    except Exception:
                        pass

            _removed_bridges = _host_net.sweep_orphan_bridges(_known_lab_ids)
            _removed_ifaces = _host_net.sweep_orphan_ifaces(_known_lab_ids)
            _removed_netns = _host_net.sweep_orphan_oob_netns(_known_lab_ids)
            if _removed_bridges or _removed_ifaces or _removed_netns:
                _logger.warning(
                    "startup orphan-sweep: removed %d bridges %s, %d ifaces %s and %d netns %s",
                    len(_removed_bridges), _removed_bridges,
                    len(_removed_ifaces), _removed_ifaces,
                    len(_removed_netns), _removed_netns,
                )
            else:
                _logger.info("startup orphan-sweep: no orphans found")
        except Exception:
            _logger.exception("startup orphan-sweep failed (non-fatal)")

    # #429: a backend restart ends every console snippet that was running.
    # Their records still say "running"; mark them interrupted so history
    # never shows a run nobody is driving. Best-effort, never blocks startup.
    try:
        from app.services.console_snippets import get_snippet_runner

        if settings.LABS_DIR.exists():
            interrupted = await asyncio.to_thread(get_snippet_runner().reconcile_interrupted, settings.LABS_DIR)
            if interrupted:
                _logger.info("startup reconcile: %d snippet run(s) marked interrupted", interrupted)
    except Exception:
        _logger.exception("startup reconcile: snippet run sweep failed (non-fatal)")


@app.on_event("startup")
async def start_recording_retention():
    if settings.RECORDINGS_RETENTION_DAYS > 0:
        from app.services.console_recording import get_console_recorder
        from app.services.console_snippets import get_snippet_runner
        from app.services.recording_retention import run_recording_retention

        app.state.recording_retention_task = asyncio.create_task(
            run_recording_retention(settings, get_console_recorder(), get_snippet_runner())
        )


@app.on_event("startup")
async def start_node_metrics_polling():
    """#468: sample per-node cpu/ram/disk on a fixed cadence.

    Sampling runs in a worker thread so the event loop never blocks on
    psutil; the manage/nodes inventory serves the last-polled values.
    """
    from app.services.node_metrics_poller import run_node_metrics_polling

    app.state.node_metrics_task = asyncio.create_task(run_node_metrics_polling(settings))


@app.on_event("startup")
async def start_session_online_reconcile():
    """#475: keep the Users online badge honest on a fixed cadence.

    The badge used to latch at login and only clear on an explicit logout,
    so every session that ended by timeout stayed "online" forever — even
    across restarts, since the flag lives in Postgres. The loop sweeps
    first, so this startup hook reconciles stale flags immediately.
    """
    from app.services.session_online_poller import run_session_online_reconcile

    app.state.session_online_task = asyncio.create_task(run_session_online_reconcile(settings))


@app.on_event("startup")
async def start_cluster():
    """#436: load cluster state and reconcile hosts in the background.

    A standalone installation has no cluster rows, so the cycle does nothing.
    Database or migration problems are logged and retried, never fatal.
    """
    from app.database import async_session_maker
    from app.services.cluster.service import cluster_service

    try:
        async with async_session_maker() as session:
            await asyncio.wait_for(cluster_service.load(session), timeout=10)
    except Exception:
        import logging

        logging.getLogger("nova-ve").warning("cluster state could not be loaded", exc_info=True)
    cluster_service.start_background()


@app.on_event("startup")
async def recover_lifecycle_operations():
    from app.services.lifecycle_operations import service

    await service.recover()


@app.on_event("shutdown")
async def shutdown():
    from app.services.console_recording import get_console_recorder
    from app.services.console_snippets import get_snippet_runner

    from app.services.cluster.service import cluster_service
    from app.services.lifecycle_operations import service as lifecycle_operations
    from app.services.lab_startup_config import get_startup_config

    await lifecycle_operations.shutdown()
    await get_startup_config().wait_for_saves(timeout=15)
    await cluster_service.stop_background()
    await labs.node_catalog_service.close()
    retention_task = getattr(app.state, "recording_retention_task", None)
    if retention_task is not None:
        retention_task.cancel()
        with suppress(asyncio.CancelledError):
            await retention_task
        del app.state.recording_retention_task
    metrics_task = getattr(app.state, "node_metrics_task", None)
    if metrics_task is not None:
        metrics_task.cancel()
        with suppress(asyncio.CancelledError):
            await metrics_task
        del app.state.node_metrics_task
    # #429: end running snippets before their consoles go away.
    get_snippet_runner().cancel_all()
    await get_console_recorder().close_all()
    await engine.dispose()


@app.get(
    "/VERSION",
    tags=["system"],
    summary="Backend version string",
    response_model=str,
)
async def version() -> str:
    """JSON string literal with the running backend's version.

    Root-level and legacy. The reverse proxy forwards this path, like
    ``/local_version`` and ``/online_version``, beside ``/api/*``, ``/ws/*``
    and ``/html5*``. The proxy matches paths case-insensitively; every other
    root path is the single-page app.
    """
    return VERSION


@app.get(
    "/local_version",
    tags=["system"],
    summary="Backend local version string",
    response_model=str,
)
async def local_version() -> str:
    """Alias of `/VERSION` — kept for compatibility with the upgrade flow."""
    return VERSION


@app.get(
    "/online_version",
    tags=["system"],
    summary="Latest published version (currently the local version)",
    response_model=str,
)
async def online_version() -> str:
    """Latest published backend version. Currently returns the local version."""
    return VERSION
