"""FastAPI application factory."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .config import get_settings
from .database import engine
from .logging_setup import setup_logging
import logging
from .middleware.logging import StructuredLoggingMiddleware

settings = get_settings()
setup_logging()


async def _sync_agents(agents_dir: str) -> None:
    """Upsert global agent definitions from *.agent.md files at startup."""
    import logging
    from .database import AsyncSessionLocal
    from .services.agent_sync import sync_agents_dir

    log = logging.getLogger("agents_universe.startup")
    async with AsyncSessionLocal() as session:
        try:
            synced, removed = await sync_agents_dir(
                session, agents_dir, project_id=None, is_system=True
            )
            if synced or removed:
                log.info("Agent sync: registered/updated %d, removed %d", len(synced), len(removed))
        except Exception:
            log.exception("Agent sync failed at startup")


_LLM_NO_PROXY_HOSTS = "api.openai.com,api.anthropic.com,generativelanguage.googleapis.com"


def _apply_proxy_settings() -> None:
    import os
    if settings.https_proxy:
        os.environ.setdefault("HTTPS_PROXY", settings.https_proxy)
        os.environ.setdefault("HTTP_PROXY", settings.https_proxy)
    no_proxy_parts = [
        settings.no_proxy or "",
        settings.app_no_proxy or "",
        _LLM_NO_PROXY_HOSTS,
    ]
    no_proxy = ",".join(filter(None, no_proxy_parts))
    os.environ["NO_PROXY"] = no_proxy


async def _run_migrations() -> None:
    """Run Alembic migrations to head on startup.

    command.upgrade runs synchronously (pyodbc), so it executes in a worker
    thread to avoid stalling the event loop on slow DDL. Failures never block
    startup — they only warn — and a short retry covers the common case of the
    DB container still starting when the API comes up. This runs per process
    with no cross-replica lock: several API replicas starting at once may run
    the same migration concurrently and one of them may fail; that failure is
    harmless (alembic is transactional per migration), only warns, and the
    next restart retries it, so the cluster self-heals.
    """
    import asyncio
    import logging
    from pathlib import Path

    log = logging.getLogger("agents_universe.startup")
    alembic_ini = Path(__file__).parent.parent.parent / "alembic.ini"
    if not alembic_ini.exists():
        log.debug("alembic.ini not found at %s, skipping auto-migrate", alembic_ini)
        return
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(alembic_ini))
    cfg.set_main_option("script_location", str(alembic_ini.parent / "alembic"))
    # env.py's fileConfig (alembic.ini logging) would replace the app's root
    # logger with WARN/stderr, swallowing every INFO log for the process
    # lifetime — see alembic/env.py.
    cfg.attributes["configure_logger"] = False
    for attempt in range(3):
        try:
            await asyncio.to_thread(command.upgrade, cfg, "head")
            log.info("Database migrations applied successfully")
            return
        except Exception:
            log.warning(
                "Auto-migration attempt %d/3 failed",
                attempt + 1,
                exc_info=True,
            )
            # Sleep only between attempts — after the last failure a delay
            # would just stall startup before the final warning.
            if attempt < 2:
                await asyncio.sleep(2 * (attempt + 1))
    log.warning("Auto-migration failed after retries; database may need manual upgrade")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log = logging.getLogger("agents_universe.startup")
    from .services.redis_client import init_redis, close_redis
    from agent_core.knowledge.cache import KnowledgeCache
    from agent_core.skills.registry import SkillRegistry
    from agent_core.workflows import WorkflowRegistry

    from .paths import AGENTS_DIR, WORKFLOWS_DIR

    _apply_proxy_settings()

    # _run_migrations was dead code — defined with a complete
    # implementation and docstring but never called from lifespan, so a fresh
    # deployment that skipped `alembic upgrade head` drifted silently (missing
    # columns/indexes surfaced as 500s at runtime). Alembic runs migrations
    # idempotently; failures only warn so a broken DB doesn't block startup.
    await _run_migrations()

    # Fail closed on placeholder SECRET_KEYs: any publicly known value (the
    # config default and the .env.example sample both start with "change-me")
    # would ship forgeable sessions (JWT + OAuth) and a decryptable token
    # vault. Prefix matching catches the current placeholders and any future
    # sample value that follows the same convention.
    if settings.secret_key.startswith("change-me"):
        raise RuntimeError(
            "SECRET_KEY is still a placeholder value. Generate a strong secret "
            "and set it in .env before starting the API — a public placeholder "
            "lets anyone forge sessions and decrypt the token vault.\n"
            "  Generate one with either:\n"
            "    openssl rand -hex 32\n"
            '    python -c "import secrets; print(secrets.token_hex(32))"'
        )

    await init_redis()
    await _sync_agents(str(AGENTS_DIR))

    from .database import AsyncSessionLocal
    from .services.project_deletion import startup_sweep
    async with AsyncSessionLocal() as sweep_db:
        try:
            await startup_sweep(sweep_db)
        except Exception:
            # Cleanup is recoverable; it must never prevent the API from starting.
            log.exception("Project deletion sweep failed")
        # In-flight turns from a previous process are dead (all run state is
        # in-memory): flip their rows so a reopened conversation shows an
        # interrupted notice instead of a silently vanished turn. The partial
        # output of those turns is then materialized into the message history
        # so the next turn's agent context includes it (the user continues by
        # typing, not re-running), and mid-flight task rows settle to failed.
        # Single replica — see interrupt_stale_runs docstring.
        from .services.conversation_runs import (
            interrupt_stale_runs,
            interrupt_stale_tasks,
            materialize_interrupted_snapshots,
        )
        try:
            _stale = await interrupt_stale_runs(sweep_db)
            if _stale:
                log.info(
                    "Marked %d stale conversation runs interrupted", _stale
                )
        except Exception:
            # Recoverable; must never prevent the API from starting.
            log.exception("Conversation run sweep failed")
        try:
            _recovered = await materialize_interrupted_snapshots(sweep_db)
            if _recovered:
                log.info(
                    "Materialized %d interrupted-run snapshots into history", _recovered
                )
        except Exception:
            log.exception("Snapshot materialization sweep failed")
        try:
            _stale_tasks = await interrupt_stale_tasks(sweep_db)
            if _stale_tasks:
                log.info(
                    "Settled %d stale agent tasks to failed", _stale_tasks
                )
        except Exception:
            log.exception("Agent task sweep failed")
        # Scheduled runs left pending/running by the dead process are settled
        # and every stale fire time is re-anchored to the next future
        # occurrence — downtime is skipped, never caught up.
        from .services.scheduler import startup_sweep as _schedule_sweep
        try:
            _settled, _advanced = await _schedule_sweep(sweep_db)
            if _settled or _advanced:
                log.info(
                    "Scheduler sweep: settled %d runs, re-anchored %d tasks",
                    _settled, _advanced,
                )
        except Exception:
            log.exception("Scheduled task sweep failed")
        # Script/Playwright runs stranded by a hard kill stay pending/running
        # forever (the executor's cancel handler never ran) and block project
        # deletion — settle them like every other in-flight row above.
        from .routers.scripts import startup_sweep as _script_sweep
        try:
            _stranded_runs = await _script_sweep(sweep_db)
            if _stranded_runs:
                log.info(
                    "Settled %d stranded script runs to failed", _stranded_runs
                )
        except Exception:
            log.exception("Script run sweep failed")

    app.state.knowledge_cache = KnowledgeCache()

    skill_registry = SkillRegistry()
    skill_registry.load_dir(
        str(AGENTS_DIR / "skills"),
        mixin_dir=str(AGENTS_DIR / "skills" / "_mixins"),
    )
    app.state.skill_registry = skill_registry

    workflow_registry = WorkflowRegistry()
    workflow_registry.load_dir(str(WORKFLOWS_DIR))
    app.state.workflow_registry = workflow_registry

    # Started last: the scheduler hands the app object to headless agent turns,
    # which read the three registries above off ws.app.state.
    from .services.scheduler import start_scheduler, stop_scheduler
    scheduler_task = start_scheduler(app)

    # /loop and /goal continuations: the engine reads the same registries off
    # ws.app.state, and rows left 'active' by a restart re-spawn here.
    from .services.continuation import configure as _continuation_configure
    from .services.continuation import resume_active as _continuation_resume
    _continuation_configure(app)
    try:
        await _continuation_resume()
    except Exception:
        log.exception("Conversation continuation resume failed")

    yield
    await stop_scheduler(scheduler_task)
    await close_redis()
    await engine.dispose()


def create_app() -> FastAPI:
    import logging as _logging
    from fastapi import Request
    from fastapi.responses import JSONResponse

    app = FastAPI(
        title="Agents Universe API",
        version="0.1.0",
        root_path=settings.app_root_path,
        lifespan=lifespan,
    )

    _app_log = _logging.getLogger("agents_universe.http")

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        _app_log.error(
            "Unhandled exception on %s %s", request.method, request.url.path, exc_info=exc
        )
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    app.add_middleware(StructuredLoggingMiddleware)

    # Reject oversized uploads at the ASGI edge: FastAPI parses the multipart
    # form (spooling parts >1MB to temp disk) BEFORE the route's own
    # Content-Length/read caps run, so unauthenticated oversized bodies would
    # fill the temp volume first and 401/413 later. Header-only check, no
    # body consumed; chunked uploads without Content-Length still fall
    # through to the endpoint's read cap. Registered BEFORE CORS so the CORS
    # middleware (added next, wrapping this one) still headers the 413.
    _max_upload_bytes = settings.max_upload_size_mb * 1024 * 1024

    @app.middleware("http")
    async def _upload_size_guard(request: Request, call_next):
        path = request.url.path
        is_upload = path.startswith("/api/media/") or (
            path.startswith("/api/p/") and path.endswith("/upload")
        )
        if request.method == "POST" and is_upload:
            cl = request.headers.get("content-length", "")
            if cl.isdigit() and int(cl) > _max_upload_bytes + 64 * 1024:
                return JSONResponse(
                    status_code=413,
                    content={
                        "detail": {
                            "code": "FILE_TOO_LARGE",
                            "message": (
                                f"File exceeds the {settings.max_upload_size_mb}MB limit"
                            ),
                        }
                    },
                )
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Auth (public — login/callback/logout don't require a session)
    from .routers.auth import router as auth_router
    app.include_router(auth_router)

    # API routers
    from .routers import a2a, agents, api_keys, channel_apps, channel_bindings, channel_webhooks, conversations, email_servers, integrations, knowledge, mcp_servers, media, memories, model_configs, preferences, project_graph, project_members, project_secrets, projects, publish, schedules, script_runs, scripts, tier_models, tokens, usage, workspace_files

    app.include_router(agents.router, tags=["agents"])
    app.include_router(projects.router, tags=["projects"])
    app.include_router(conversations.router, tags=["conversations"])
    app.include_router(knowledge.router, tags=["knowledge"])
    app.include_router(project_graph.router, tags=["project-graph"])
    app.include_router(tokens.router, prefix="/api/tokens", tags=["tokens"])
    app.include_router(api_keys.router, prefix="/api/api-keys", tags=["api-keys"])
    app.include_router(tier_models.router, prefix="/api/tier-models", tags=["tier-models"])
    app.include_router(model_configs.router, prefix="/api/model-configs", tags=["model-configs"])
    app.include_router(preferences.router, prefix="/api/preferences", tags=["preferences"])
    app.include_router(media.router, tags=["media"])
    app.include_router(scripts.router, tags=["scripts"])
    # Registered after scripts.router; the two share the /api/scripts prefix
    # but no path pattern (/api/scripts/{script_id}/runs vs
    # /api/scripts/runs/{run_id} differ in every segment that is a literal).
    app.include_router(script_runs.router, tags=["script-runs"])
    app.include_router(schedules.router, tags=["schedules"])
    app.include_router(usage.router, tags=["usage"])
    app.include_router(workspace_files.router, tags=["workspace-files"])
    app.include_router(memories.router, tags=["memories"])
    app.include_router(integrations.router, tags=["integrations"])
    app.include_router(email_servers.router, tags=["email-servers"])
    app.include_router(mcp_servers.router, tags=["mcp-servers"])
    app.include_router(channel_apps.router, tags=["channel-apps"])
    app.include_router(channel_bindings.router, tags=["channel-bindings"])
    # Public platform callbacks — no session auth; gated by CHANNELS_ENABLED
    # + path_secret + platform signature inside the router.
    app.include_router(channel_webhooks.router, tags=["channel-webhooks"])
    app.include_router(project_secrets.router, prefix="/api/projects/{project_id}/secrets", tags=["project-secrets"])
    app.include_router(project_members.router, tags=["project-members"])
    app.include_router(publish.router, tags=["publish"])
    # A2A protocol surface for published agents (Agent Card + JSON-RPC).
    app.include_router(a2a.router, tags=["a2a"])

    # WebSocket
    from .websocket import handlers
    app.include_router(handlers.router, tags=["websocket"])

    # The script-run log socket must stay outside scripts.router's /api prefix:
    # only /ws/* is upgraded by the vite dev proxy and the combined-image
    # nginx, so /api/ws/... would never handshake.
    app.include_router(scripts.ws_router, tags=["websocket"])

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        return {"status": "ready"}

    # Serve frontend static files if built
    static_dir = Path(__file__).parent.parent.parent / "static"
    if static_dir.exists():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="frontend")

    return app


app = create_app()
