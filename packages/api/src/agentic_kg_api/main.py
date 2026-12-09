"""
FastAPI application for Agentic Knowledge Graphs.

Run with: uvicorn agentic_kg_api.main:app --reload
"""

import asyncio
import json
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import Optional

from agentic_kg.logging_config import get_logger, setup_logging
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from agentic_kg_api import __version__
from agentic_kg_api.authorisation import (
    authorisation_bootstrapped,
    enforce_authorisation,
    get_user_store,
    set_authorisation_bootstrapped,
)
from agentic_kg_api.config import get_api_config
from agentic_kg_api.dependencies import (
    get_agent_outputs,
    get_relations,
    get_repo,
    get_search,
    reset_dependencies,
)
from agentic_kg_api.routers import (
    agents,
    auth,
    canonical,
    concepts,
    extract,
    graph,
    ingest,
    papers,
    problems,
    research,
    review,
    reviews,
    runs,
    search,
    topics,
    users,
)
from agentic_kg_api.routers import methods as methods_router
from agentic_kg_api.routers import models as models_router
from agentic_kg_api.schemas import HealthResponse, StatsResponse
from agentic_kg_api.tasks import setup_event_bridge, teardown_event_bridge

# Configure centralized logging
setup_logging(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format=os.getenv("LOG_FORMAT", "text"),  # Use "json" in production
    enable_cloud_logging=os.getenv("ENABLE_CLOUD_LOGGING", "false").lower() == "true",
)

logger = get_logger(__name__)


# --- Runtime readiness ------------------------------------------------------
# `/health` is a liveness probe and must answer without touching Neo4j. The
# deeper facts (the database answers, the workflow runner built) are cached here
# and refreshed by the background initializer / the `/ready` endpoint. A cold
# instance therefore starts serving immediately instead of blocking the
# lifespan on Neo4j, the LLM client and ``reconcile_stale_runs``.
_runtime_state: dict[str, object] = {
    "neo4j_connected": False,
    "workflow_runner_ready": False,
}
_runtime_state_lock = threading.Lock()
_init_task: Optional[asyncio.Task] = None

# The first *user* request an instance serves is flagged cold_start=true so the
# log-based latency metric can separate cold start from warm steady state. The
# startup/liveness probes themselves do not consume the flag: otherwise the
# infrastructure probe would always be the "cold" request and a real first
# visit would look warm.
_PROBE_PATHS = {"/health", "/ready", "/healthz", "/api/health"}
_cold_start_lock = threading.Lock()
_instance_served_user_request = False


def _set_runtime_state(**changes: object) -> None:
    with _runtime_state_lock:
        _runtime_state.update(changes)


def _runtime_snapshot() -> dict[str, object]:
    with _runtime_state_lock:
        return dict(_runtime_state)


def _is_cold_start(path: str) -> bool:
    """Return True exactly once per instance for a non-probe request."""
    global _instance_served_user_request
    if path in _PROBE_PATHS:
        return False
    with _cold_start_lock:
        if not _instance_served_user_request:
            _instance_served_user_request = True
            return True
        return False


async def _initialize_runtime() -> None:
    """Build the workflow runner and reconcile stale runs *after* serving starts.

    Everything here (LLM SDK import and client construction, the durable
    checkpointer, the background event bridge and the stale-run sweep) is not
    needed to answer the first read request. Deferring it to the event loop
    takes it off the startup critical path, which is what the 15-25 s "Loading"
    was dominated by after an idle scale-to-zero.
    """
    # Seed the bootstrap admins/reviewers first: authorisation must work even if
    # the LLM client or workflow runner fails to build. It is idempotent and
    # never demotes an existing admin (ADR-0016). If the store is empty and no
    # bootstrap source exists (code deployed before the Terraform env apply),
    # record it so protected routes answer 503 authorisation_not_bootstrapped —
    # a deploy problem the health surfaces show — instead of a silent 403
    # lockout for every user.
    try:
        from agentic_kg.app_users import ensure_authorisation_bootstrapped

        bootstrapped = ensure_authorisation_bootstrapped(get_user_store())
        set_authorisation_bootstrapped(bootstrapped)
        if bootstrapped:
            logger.info("user authorisation store is bootstrapped")
        else:
            logger.error(
                "authorisation not bootstrapped: the user store is empty and "
                "neither APP_ADMIN_BOOTSTRAP nor APP_BOOTSTRAP_REVIEWERS (nor "
                "the legacy APP_ALLOWED_MEMBERS source) is configured; refusing "
                "signed-in users with 503 authorisation_not_bootstrapped until "
                "the bootstrap env is applied"
            )
    except Exception as e:  # noqa: BLE001 - never take the API down for bootstrap
        logger.warning("user bootstrap failed: %s", e)

    try:
        from agentic_kg.extraction.llm_client import create_llm_client

        llm_client = create_llm_client()
        repo = get_repo()
        search_svc = get_search()
        relation_svc = get_relations()

        from agentic_kg.agents.checkpoint_store import create_durable_checkpointer
        from agentic_kg.agents.runner import WorkflowRunner

        # Gate decisions resume days later and may be made in a different
        # process than the one that started the workflow, so the API uses the
        # Neo4j-backed checkpoint store rather than an in-memory saver.
        checkpointer = create_durable_checkpointer(
            repo, namespace=os.getenv("KGCS_CANONICAL_NAMESPACE", "canon")
        )
        graph_source = os.getenv("AGENT_GRAPH_SOURCE", "legacy")
        # Gate decisions and workflow start run the next agent step on the
        # existing Job image when its coordinates are present; otherwise they
        # fall back to the historical in-request path. See agents/dispatch.py
        # for the one IAM grant the Job path needs.
        from agentic_kg.agents.dispatch import build_dispatcher

        dispatcher = build_dispatcher()
        runner = WorkflowRunner(
            llm_client=llm_client,
            repository=repo,
            search_service=search_svc,
            relation_service=relation_svc,
            checkpointer=checkpointer,
            graph_source=graph_source,
            output_store=get_agent_outputs(repo),
            dispatcher=dispatcher,
        )
        agents.set_workflow_runner(runner)
        _set_runtime_state(workflow_runner_ready=True)
        _set_runtime_state(neo4j_connected=bool(repo.verify_connectivity()))
        setup_event_bridge()

        # Close runs a previous process left ``running`` with no resumable
        # checkpoint; a human gate is still resumable and is left alone. This is
        # a one-time sweep and may take a moment, so it runs here rather than
        # before the lifespan yields.
        stale = await runner.reconcile_stale_runs()
        if stale:
            logger.warning("marked %d stale workflow run(s) failed", len(stale))
        logger.info("WorkflowRunner initialized successfully")
    except Exception as e:  # noqa: BLE001 - never take the whole API down
        logger.warning(
            f"WorkflowRunner initialization failed: {e}. "
            "Agent workflows will be unavailable."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle.

    Startup only schedules the background initializer and returns, so uvicorn
    begins serving (and Cloud Run's startup probe passes) before the expensive
    work runs. Read endpoints need neither Neo4j connectivity nor the workflow
    runner to be constructed. The deeper check is exposed at ``/ready``.
    """
    logger.info("Starting Agentic KG API...")

    global _init_task
    _init_task = asyncio.create_task(_initialize_runtime())

    yield

    logger.info("Shutting down Agentic KG API...")
    if _init_task is not None and not _init_task.done():
        _init_task.cancel()
    teardown_event_bridge()
    reset_dependencies()


app = FastAPI(
    title="Agentic Knowledge Graph API",
    description="API for research problem extraction and knowledge graph management",
    version=__version__,
    lifespan=lifespan,
    # ADR-0016: authorise every HTTP request against the in-app user store.
    # Routes the table does not classify fail closed unless they are public.
    dependencies=[Depends(enforce_authorisation)],
)

# CORS
config = get_api_config()
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Request logging middleware.
#
# One structured JSON line per request, written straight to stdout so Cloud
# Logging parses it as jsonPayload regardless of the LOG_FORMAT used for the
# rest of the app. The log-based metric `api_request_latency` reads
# jsonPayload.duration_ms and groups by jsonPayload.route, so the *route
# template* (e.g. /api/problems, not /api/problems/abc) is what is logged.
def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if template:
        return template
    # Unmatched path (404) - keep the concrete path but bounded.
    return request.url.path


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log every request as structured JSON with timing.

    ``cold_start`` is true on the first non-probe request this process serves,
    which lets the latency dashboard distinguish the first hit after a new
    revision from steady state. The startup/liveness probes do not consume it.
    """
    start = time.perf_counter()
    request_id = str(id(request))[-6:]  # Use last 6 digits of object id
    method = request.method
    path = request.url.path
    cold_start = _is_cold_start(path)

    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        duration_ms = round((time.perf_counter() - start) * 1000, 1)
        _emit_request_log(
            request_id=request_id,
            method=method,
            route=_route_template(request),
            status=500,
            duration_ms=duration_ms,
            cold_start=cold_start,
        )
        raise

    duration_ms = round((time.perf_counter() - start) * 1000, 1)
    _emit_request_log(
        request_id=request_id,
        method=method,
        route=_route_template(request),
        status=status,
        duration_ms=duration_ms,
        cold_start=cold_start,
    )
    return response


def _emit_request_log(
    *,
    request_id: str,
    method: str,
    route: str,
    status: int,
    duration_ms: float,
    cold_start: bool,
) -> None:
    """Write one JSON request event to stdout (Cloud Logging jsonPayload)."""
    payload = {
        "event": "http_request",
        "severity": "INFO",
        "message": f"{method} {route} {status} {duration_ms:.0f}ms",
        "request_id": request_id,
        "method": method,
        "route": route,
        "status": status,
        "duration_ms": duration_ms,
        "cold_start": cold_start,
    }
    try:
        sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - logging must never break a request
        logger.debug("failed to emit structured request log")


# Error handling
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Handle uncaught exceptions."""
    logger.exception(f"Unhandled error: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "type": type(exc).__name__},
    )


# Include routers
app.include_router(auth.router)
app.include_router(problems.router)
app.include_router(papers.router)
app.include_router(search.router)
app.include_router(extract.router)
app.include_router(graph.router)
app.include_router(agents.router)
# The experiment broker is its own service (agentic_kg_api.broker_app,
# ADR-0014 amendment); it is deliberately not mounted on the user-facing API.
app.include_router(reviews.router)
app.include_router(review.router)
app.include_router(research.router)
app.include_router(ingest.router)
app.include_router(topics.router)
app.include_router(concepts.router)
app.include_router(models_router.router)
app.include_router(methods_router.router)
app.include_router(canonical.router)
app.include_router(runs.router)
# In-app user management (ADR-0016): self-service identity + admin pages.
app.include_router(users.router)
app.include_router(users.admin_router)


# Health and stats endpoints
@app.get("/health", response_model=HealthResponse, tags=["health"])
def health_check() -> HealthResponse:
    """Liveness probe: cheap, never touches Neo4j.

    This is what the Cloud Run startup probe and the container HEALTHCHECK hit.
    It must answer even while the database is unreachable or the workflow runner
    is still initialising, or a healthy revision would be kept out of rotation.
    The cached ``neo4j_connected`` reflects the last background/``/ready``
    check; use ``/ready`` for the authoritative, on-demand answer.
    """
    state = _runtime_snapshot()
    return HealthResponse(
        status="ok",
        version=__version__,
        neo4j_connected=bool(state.get("neo4j_connected", False)),
    )


@app.get("/ready", tags=["health"])
def readiness_check():
    """Deep readiness: verifies Neo4j connectivity on demand.

    Returns 503 when the database cannot be reached, so a deploy/load-balancer
    probe can wait for a real backend. This is deliberately separate from
    ``/health`` so slow database startup cannot delay serving.
    """
    neo4j_connected = False
    try:
        repo = get_repo()
        neo4j_connected = bool(repo.verify_connectivity())
    except Exception as e:  # noqa: BLE001 - reported as not-ready, not a crash
        logger.warning(f"Neo4j readiness check failed: {e}")

    bootstrapped = authorisation_bootstrapped()
    state = _runtime_snapshot()
    ready = neo4j_connected and bootstrapped
    payload = {
        "status": "ready" if ready else "not_ready",
        "version": __version__,
        "neo4j_connected": neo4j_connected,
        # False means the user store is empty and no bootstrap source is
        # configured: a deploy problem, not a per-user authorisation decision.
        "authorisation_bootstrapped": bootstrapped,
        "workflow_runner_ready": bool(state.get("workflow_runner_ready", False)),
    }
    _set_runtime_state(neo4j_connected=neo4j_connected)
    if not ready:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/api/stats", response_model=StatsResponse, tags=["stats"])
def get_stats() -> StatsResponse:
    """Get system statistics.

    Counts the canonical ``ProblemConcept`` read model (unioned with any
    legacy ``:Problem`` nodes). Before the fix this counted only
    ``:Problem``, so a run that ingested 45 problems reported 0.
    """
    try:
        repo = get_repo()
        stats = repo.get_problem_stats()
        return StatsResponse(
            total_problems=stats["total_problems"],
            total_papers=stats["total_papers"],
            total_topics=stats["total_topics"],
            problems_by_status=stats["problems_by_status"],
            problems_by_topic=stats["problems_by_topic"],
        )
    except Exception as e:
        logger.error(f"Failed to get stats: {e}")
        return StatsResponse()


@app.get("/")
def root():
    """Root endpoint."""
    return {
        "name": "Agentic Knowledge Graph API",
        "version": __version__,
        "docs": "/docs",
    }
