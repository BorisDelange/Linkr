import asyncio
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.v1.routes.apps import router as apps_router
from app.api.v1.routes.attachments import readme_router
from app.api.v1.routes.attachments import wiki_router as wiki_attachments_router
from app.api.v1.routes.audit_log import router as audit_log_router
from app.api.v1.routes.auth import router as auth_router
from app.api.v1.routes.client_lib import router as client_lib_router
from app.api.v1.routes.code_acceptances import router as code_acceptances_router
from app.api.v1.routes.cohorts import router as cohorts_router
from app.api.v1.routes.concept_lists import router as concept_lists_router
from app.api.v1.routes.concept_sets import router as concept_sets_router
from app.api.v1.routes.dashboards import router as dashboards_router
from app.api.v1.routes.data_catalogs import router as data_catalogs_router
from app.api.v1.routes.data_dictionaries import router as data_dictionaries_router
from app.api.v1.routes.data_sources import router as data_sources_router
from app.api.v1.routes.database import router as database_router
from app.api.v1.routes.dataset_files import router as dataset_files_router
from app.api.v1.routes.deferred import router as deferred_router
from app.api.v1.routes.dq_profiles import router as dq_profiles_router
from app.api.v1.routes.dq_rule_sets import router as dq_rule_sets_router
from app.api.v1.routes.entity_visits import router as entity_visits_router
from app.api.v1.routes.environments import router as environments_router
from app.api.v1.routes.etl_pipelines import router as etl_pipelines_router
from app.api.v1.routes.execution import router as execution_router
from app.api.v1.routes.fs_browser import router as fs_browser_router
from app.api.v1.routes.fs_browser import ws_router as fs_browser_ws_router
from app.api.v1.routes.git import router as git_router
from app.api.v1.routes.health import router as health_router
from app.api.v1.routes.ide_connections import router as ide_connections_router
from app.api.v1.routes.ide_files import router as ide_files_router
from app.api.v1.routes.mapping_projects import router as mapping_projects_router
from app.api.v1.routes.members import router as members_router
from app.api.v1.routes.notifications import router as notifications_router
from app.api.v1.routes.organizations import router as organizations_router
from app.api.v1.routes.patient_dashboards import router as patient_dashboards_router
from app.api.v1.routes.pipelines import router as pipelines_router
from app.api.v1.routes.projects import router as projects_router
from app.api.v1.routes.roles import router as roles_router
from app.api.v1.routes.schema_presets import router as schema_presets_router
from app.api.v1.routes.server_runs import router as server_runs_router
from app.api.v1.routes.setup import router as setup_router
from app.api.v1.routes.source_concept_ids import router as source_concept_ids_router
from app.api.v1.routes.sql_scripts import router as sql_scripts_router
from app.api.v1.routes.storage import router as storage_router
from app.api.v1.routes.suggestion_engines import router as suggestion_engines_router
from app.api.v1.routes.uploads import limits_off as uploads_limits_off
from app.api.v1.routes.uploads import router as uploads_router
from app.api.v1.routes.user_plugins import router as user_plugins_router
from app.api.v1.routes.users import router as users_router
from app.api.v1.routes.vocabulary_library import router as vocabulary_library_router
from app.api.v1.routes.wiki_pages import router as wiki_pages_router
from app.api.v1.routes.workspaces import PROJECTS_LEFT_OUT_HEADER
from app.api.v1.routes.workspaces import router as workspaces_router
from app.config import settings
from app.core import audit, example_secret, hardening, setup_token, trusted_header
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.database import async_session
from app.core.logging import setup_logging
from app.core.migrations import run_migrations
from app.core.permissions import seed_default_roles
from app.core.security_headers import SecurityHeadersMiddleware
from app.models.user import User
from app.services.execution import toolchain

logger = structlog.get_logger()


_MIN_SECRET_LENGTH = 32


def weak_secret_key(key: str) -> bool:
    """Whether `key` is one a shipped example names, or short enough to guess."""
    return example_secret.is_example(key) or len(key) < _MIN_SECRET_LENGTH


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging(debug=settings.debug)
    hardening.forbid_same_user_inspection()
    # On a key from an example nothing else starts (migrations, jobs, sweeps): the
    # instance only answers why it refuses (core/example_secret.py). A short key only
    # warns: refusing it would stop instances already running, on an upgrade.
    if example_secret.refusing():
        logger.error("insecure_secret_key", advice=example_secret.MESSAGE)
        yield
        return
    if weak_secret_key(settings.secret_key) and not settings.debug:
        logger.warning(
            "weak_secret_key",
            advice=f"LINKR_SECRET_KEY is shorter than {_MIN_SECRET_LENGTH} characters: "
            "anyone who guesses it can sign in as anyone. Replacing it signs everyone out.",
        )
    for program, advice in toolchain.missing().items():
        logger.warning("environment_tool_missing", program=program, advice=advice)
    # A wildcard CORS origin combined with allow_credentials=True (below) would let
    # any site make credentialed requests to the API. Refuse it in production; a
    # dev run (debug) may still use it for convenience with a warning.
    if "*" in settings.cors_origin_list:
        if not settings.debug:
            raise RuntimeError(
                "LINKR_CORS_ORIGINS contains '*' while credentials are allowed. "
                "List explicit origins (e.g. https://linkr.example.org) in production, "
                "or run with LINKR_DEBUG=true for local development."
            )
        logger.warning("cors_wildcard_with_credentials", origins=settings.cors_origin_list)
    if uploads_limits_off():
        logger.warning(
            "upload_limits_off",
            advice="Neither LINKR_UPLOAD_FREE_SPACE_RESERVE_MB nor LINKR_UPLOAD_QUOTA_MB is set: any account "
            "can fill the data volume with uploads, and a full volume stops every write to the app database.",
        )
    trusted_header_error = trusted_header.configuration_error()
    if trusted_header_error:
        raise RuntimeError(trusted_header_error)
    logger.info("starting_linkr", version=settings.app_version, mode=settings.app_mode)
    # Run in a worker thread: Alembic's async env.py calls asyncio.run(), which
    # cannot run inside the already-running lifespan event loop.
    await asyncio.to_thread(run_migrations)
    async with async_session() as db:
        if not setup_token.required() and not await db.scalar(select(func.count(User.id))):
            logger.warning(
                "no_administrator_yet",
                advice="Whoever opens the setup page first creates the administrator: do it now, "
                "or set LINKR_SETUP_TOKEN for that page to ask for it.",
            )
        await seed_default_roles(db)
        # The schema-preset key moved from preset_id to id (revision
        # e6f7a8b9c0d1). The repo path embeds that key, so any tree still under
        # the old name is renamed here — the one part of the move that cannot
        # happen inside a SQL migration. Idempotent, and a no-op on a database
        # whose ids equal their preset_ids (which the backfill guarantees for
        # every row that predates the split).
        from app.services.schema_preset_service import reconcile_repo_dirs

        await reconcile_repo_dirs(db)
    # `kill -USR1 <pid>`: every thread's stack, into data_dir/diagnostics.
    from app.core import diagnostics

    diagnostics.install()

    # A job left running when the process last died has no live task anymore →
    # reconcile it to error so the panel doesn't show a phantom 'running'.
    from app.services.execution.jobs import reconcile_on_startup

    await reconcile_on_startup()
    # Concept runs pick up at their last checkpoint, as a new job each.
    from app.services.server_runs.runs import recover_on_startup

    await recover_on_startup()
    from app.services.cohort_derive_service import reconcile_interrupted_builds

    async with async_session() as db:
        await reconcile_interrupted_builds(db)
    from app.services.data import query_jobs

    query_jobs.sweep_results()
    # Reclaim abandoned upload sessions and other unreferenced disk, then keep
    # sweeping on a timer. Held in a local so the reference isn't dropped (a bare
    # create_task can be garbage-collected mid-flight).
    from app.services import storage_gc

    gc_task = asyncio.create_task(storage_gc.run_periodic())
    from app.services.execution import web_apps

    web_apps.reap_orphans()
    app_sweep_task = asyncio.create_task(web_apps.run_idle_sweeper())
    audit_task = asyncio.create_task(audit.run_periodic())
    yield
    # First: the server runs cut from here on stay going on, for the next process.
    from app.services.server_runs import executor as server_run_executor

    server_run_executor.begin_shutdown()
    from app.api.v1.routes.apps import close_client as close_app_proxy
    from app.services.execution.kernel import manager as kernel_manager
    from app.services.execution.kernel import warm_pool
    from app.services.execution.pty_kernel import manager as pty_manager
    from app.services.execution.web_apps import manager as web_app_manager

    gc_task.cancel()
    app_sweep_task.cancel()
    audit_task.cancel()
    await kernel_manager.shutdown_all()
    await warm_pool.shutdown_all()
    pty_manager.shutdown_all()
    await web_app_manager.shutdown_all()
    await close_app_proxy()
    logger.info("shutting_down_linkr")


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)

class _ErrorLoggingMiddleware(BaseHTTPMiddleware):
    """Turn unhandled exceptions into a real 500 JSON response.

    Without this, an unhandled error propagates past the CORS middleware, so the
    browser reports a misleading "CORS header missing" instead of the actual
    error. Catching here means the response still flows back through CORS and the
    client sees the real message. The traceback is logged server-side.
    """

    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except IntegrityError:
            # A unique/FK violation is a client-side conflict (e.g. importing an
            # entity whose id already exists), not a server fault — surface it as a
            # clean 409 so the client can report it instead of a misleading 500.
            logger.warning("integrity_conflict", path=request.url.path)
            return JSONResponse(
                status_code=409,
                content={"detail": "Resource already exists or violates a constraint"},
            )
        except Exception:
            logger.exception("unhandled_error", path=request.url.path)
            return JSONResponse(status_code=500, content={"detail": audit.with_reference("Internal server error")})


app.add_middleware(_ErrorLoggingMiddleware)
app.add_middleware(BodySizeLimitMiddleware)
# Outside the body limit, which checks a token's signature; inside CORS, so a browser
# on another origin can read the refusal.
app.add_middleware(example_secret.ExampleSecretMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Custom response headers are invisible to JS unless explicitly exposed.
    #   x-file-name        — original filename on raw-file downloads
    #   x-git-cloned-oid   — the commit a /git/clone landed on. The pull anchors the
    #                        entity to it; unexposed, the client read null and the
    #                        anchor never moved, so a completed pull still reported
    #                        "behind" and blocked the next push with "pull first".
    #   x-request-id       — see core/audit.request_id.
    expose_headers=["x-file-name", "x-git-cloned-oid", audit.REQUEST_ID_HEADER, PROJECTS_LEFT_OUT_HEADER],
)
app.add_middleware(SecurityHeadersMiddleware)
# Outermost, so a request refused by any layer below is still logged.
app.add_middleware(audit.AuditMiddleware)

# Routes
app.include_router(health_router, prefix="/api/v1")
app.include_router(setup_router, prefix="/api/v1")
app.include_router(database_router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api/v1")
app.include_router(audit_log_router, prefix="/api/v1")
app.include_router(workspaces_router, prefix="/api/v1")
app.include_router(projects_router, prefix="/api/v1")
app.include_router(fs_browser_router, prefix="/api/v1")
app.include_router(fs_browser_ws_router, prefix="/api/v1")
app.include_router(members_router, prefix="/api/v1")
app.include_router(organizations_router, prefix="/api/v1")
app.include_router(schema_presets_router, prefix="/api/v1")
app.include_router(entity_visits_router, prefix="/api/v1")
app.include_router(sql_scripts_router, prefix="/api/v1")
app.include_router(wiki_pages_router, prefix="/api/v1")
app.include_router(users_router, prefix="/api/v1")
app.include_router(roles_router, prefix="/api/v1")
app.include_router(uploads_router, prefix="/api/v1")
app.include_router(storage_router, prefix="/api/v1")
app.include_router(cohorts_router, prefix="/api/v1")
app.include_router(notifications_router, prefix="/api/v1")
app.include_router(concept_lists_router, prefix="/api/v1")
app.include_router(dashboards_router, prefix="/api/v1")
app.include_router(patient_dashboards_router, prefix="/api/v1")
app.include_router(readme_router, prefix="/api/v1")
app.include_router(wiki_attachments_router, prefix="/api/v1")
app.include_router(dq_rule_sets_router, prefix="/api/v1")
app.include_router(dq_profiles_router, prefix="/api/v1")
app.include_router(data_catalogs_router, prefix="/api/v1")
app.include_router(concept_sets_router, prefix="/api/v1")
app.include_router(vocabulary_library_router, prefix="/api/v1")
app.include_router(suggestion_engines_router, prefix="/api/v1")
app.include_router(data_dictionaries_router, prefix="/api/v1")
app.include_router(source_concept_ids_router, prefix="/api/v1")
app.include_router(mapping_projects_router, prefix="/api/v1")
app.include_router(ide_connections_router, prefix="/api/v1")
app.include_router(user_plugins_router, prefix="/api/v1")
app.include_router(code_acceptances_router, prefix="/api/v1")
app.include_router(data_sources_router, prefix="/api/v1")
app.include_router(server_runs_router, prefix="/api/v1")
app.include_router(client_lib_router, prefix="/api/v1")
app.include_router(pipelines_router, prefix="/api/v1")
app.include_router(etl_pipelines_router, prefix="/api/v1")
app.include_router(execution_router, prefix="/api/v1")
app.include_router(apps_router, prefix="/api/v1")
app.include_router(environments_router, prefix="/api/v1")
app.include_router(git_router, prefix="/api/v1")
app.include_router(ide_files_router, prefix="/api/v1")
app.include_router(dataset_files_router, prefix="/api/v1")
app.include_router(deferred_router, prefix="/api/v1")
