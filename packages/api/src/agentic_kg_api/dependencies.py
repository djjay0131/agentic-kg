"""Shared API dependencies for dependency injection."""

import hmac
import logging
import os
from typing import Optional

from agentic_kg.knowledge_graph.pipeline_runs import PipelineRunRepository
from agentic_kg.knowledge_graph.relations import RelationService, get_relation_service
from agentic_kg.knowledge_graph.repository import Neo4jRepository, get_repository
from agentic_kg.knowledge_graph.review_items import (
    CandidateReviewService,
    ReviewItemRepository,
)
from agentic_kg.knowledge_graph.search import SearchService, get_search_service
from fastapi import Depends, Header, HTTPException

logger = logging.getLogger(__name__)

_repository: Optional[Neo4jRepository] = None
_search_service: Optional[SearchService] = None
_relation_service: Optional[RelationService] = None
# ``review_queue`` pulls in the matching agents package, which imports
# langgraph (~0.8 s of cold-start import). It is only needed when the review
# endpoints are actually called, so it is imported lazily to keep API startup
# and scale-from-zero faster.
_review_queue_service: Optional[object] = None
_agent_output_store: Optional[object] = None
#: One read-only canonical reader per worker process. The Neo4j driver it holds
#: is lazy and pool-backed, so caching it avoids opening a fresh driver on every
#: request; it is released when the worker exits (FastAPI lifespan calls
#: ``reset_dependencies``).
_canonical_reader: Optional[object] = None
#: Research-cycle gate service. Per-request construction is cheap, but the
#: workflow runner is a process singleton resolved lazily so reading cycles
#: does not require a configured LLM client.
_research_cycle_service: Optional[object] = None


def get_repo() -> Neo4jRepository:
    """Get repository instance for API routes."""
    global _repository
    if _repository is None:
        _repository = get_repository()
    return _repository


def get_search() -> SearchService:
    """Get search service for API routes."""
    global _search_service
    if _search_service is None:
        _search_service = get_search_service()
    return _search_service


def get_relations() -> RelationService:
    """Get relation service for API routes."""
    global _relation_service
    if _relation_service is None:
        _relation_service = get_relation_service()
    return _relation_service


def get_review_queue():
    """Get review queue service for API routes.

    The service module imports the matching agents (and langgraph); import it
    here, not at module load, so a cold API instance can serve read traffic
    before that heavy dependency is needed.
    """
    global _review_queue_service
    if _review_queue_service is None:
        from agentic_kg.knowledge_graph.review_queue import get_review_queue_service

        repo = get_repo()
        _review_queue_service = get_review_queue_service(repo)
    return _review_queue_service


def get_pipeline_runs(
    repo: Neo4jRepository = Depends(get_repo),
) -> PipelineRunRepository:
    """A PipelineRunRepository bound to the request's Neo4j repository.

    Deliberately not a module singleton: the object only holds a reference to
    the repository, so building one per request is free and it always reflects
    a dependency override in tests.
    """
    return PipelineRunRepository(repo)


def get_review_items(
    repo: Neo4jRepository = Depends(get_repo),
) -> CandidateReviewService:
    """The nightly review-queue service for the canonical namespace.

    Per-request (the object only holds a repository reference), so a test's
    dependency override is always the one the router uses. The default commit
    path is KGCS; the API test overrides the service with a fake committer.
    """
    namespace = os.getenv("KGCS_CANONICAL_NAMESPACE", "canon")
    return CandidateReviewService(
        ReviewItemRepository(repo, namespace=namespace)
    )


class _LazyWorkflowRunner:
    """Resolve the agent runner only when a resume actually needs it.

    Listing cycles and pending gates must work even when the LLM client or the
    workflow runner failed to initialise; only a decision needs the graph.
    """

    async def rank_candidates(self, *, max_problems: int = 20) -> list[dict]:
        from agentic_kg_api.routers.agents import _get_runner

        return await _get_runner().rank_candidates(max_problems=max_problems)

    async def start_workflow(
        self, *, candidate_problem_ids: list[str], max_problems: int = 20
    ) -> str:
        from agentic_kg_api.routers.agents import _get_runner

        return await _get_runner().start_workflow(
            candidate_problem_ids=candidate_problem_ids,
            max_problems=max_problems,
        )

    async def get_state(self, run_id: str) -> dict:
        from agentic_kg_api.routers.agents import _get_runner

        return dict(await _get_runner().get_state(run_id))

    async def resume_workflow(self, run_id: str, **kwargs):
        from agentic_kg_api.routers.agents import _get_runner

        return dict(await _get_runner().resume_workflow(run_id, **kwargs))

    async def submit_checkpoint(self, run_id: str, **kwargs):
        from agentic_kg_api.routers.agents import _get_runner

        state, dispatched = await _get_runner().submit_checkpoint(run_id, **kwargs)
        return dict(state), dispatched


def get_research_cycles(
    repo: Neo4jRepository = Depends(get_repo),
):
    """The research-cycle gate service for the canonical namespace."""
    global _research_cycle_service
    if _research_cycle_service is None:
        from agentic_kg.knowledge_graph.research_cycles import ResearchCycleRepository
        from agentic_kg.pipeline.cycle import ResearchCycleService

        namespace = os.getenv("KGCS_CANONICAL_NAMESPACE", "canon")
        _research_cycle_service = ResearchCycleService(
            ResearchCycleRepository(repo, namespace=namespace),
            _LazyWorkflowRunner(),
        )
    return _research_cycle_service


def get_agent_outputs(
    repo: Neo4jRepository = Depends(get_repo),
) -> object:
    """The agent-output store, shared by the runner and the provenance route.

    A module singleton (not per-request) because the runner writes into it and
    the route reads from it; both live in the same worker process. Tests
    override this dependency with an in-memory store.
    """
    from agentic_kg.agents.provenance import InMemoryAgentOutputStore

    global _agent_output_store
    if _agent_output_store is None:
        _agent_output_store = InMemoryAgentOutputStore()
    return _agent_output_store


def reset_dependencies() -> None:
    """Reset all dependency singletons (for testing)."""
    global _repository, _search_service, _relation_service, _review_queue_service
    global _canonical_reader, _research_cycle_service, _agent_output_store
    _repository = None
    _search_service = None
    _relation_service = None
    _review_queue_service = None
    _canonical_reader = None
    _research_cycle_service = None
    _agent_output_store = None
    from agentic_kg.knowledge_graph.review_queue import reset_review_queue_service

    reset_review_queue_service()


def require_api_key(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> None:
    """Gate a router behind the shared API key (ADR-0007, spec C5).

    Compares in constant time. Missing and wrong keys are deliberately
    indistinguishable: both get the same 401 body.

    If no usable key is installed the dependency **fails closed** with 503,
    never open. A key is unusable when ``API_KEY`` is unset/empty or still the
    public Terraform placeholder seed. Only routers that opt in with
    ``dependencies=[Depends(require_api_key)]`` are affected; public endpoints
    stay public.
    """
    from agentic_kg_api.config import API_KEY_PLACEHOLDER, get_api_config

    expected = get_api_config().api_key
    if not expected or expected == API_KEY_PLACEHOLDER:
        raise HTTPException(status_code=503, detail="auth not configured")

    supplied = x_api_key or ""
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid or missing API key")


def current_user(
    x_user_id: Optional[str] = Header(default=None, alias="X-User-ID"),
    iap_assertion: Optional[str] = Header(default=None, alias="x-goog-iap-jwt-assertion"),
    iap_assertion_alias: Optional[str] = Header(
        default=None, alias="x-iap-jwt-assertion"
    ),
) -> str:
    """Return the verified human identity for a decision (ADR-0012).

    ``AUTH_MODE=iap`` is the staging/default posture: the request must carry a
    signed IAP assertion whose audience is this deployment's IAP resource, and
    the returned value is the verified email. There is deliberately **no**
    ``X-User-ID`` fallback in this mode, so an unauthenticated header cannot
    impersonate a human.

    ``AUTH_MODE=dev`` is the local-only escape hatch: it accepts the historical
    ``X-User-ID`` header. The default mode is ``dev`` so existing local tests
    and development keep working; staging sets ``AUTH_MODE=iap`` in Terraform.

    A missing audience in iap mode is a server misconfiguration and fails
    closed with 503, never open.
    """
    from agentic_kg_api.config import AUTH_MODE_DEV, get_api_config
    from agentic_kg_api.iap import IapAuthError, verify_iap_jwt

    config = get_api_config()

    if config.auth_mode == AUTH_MODE_DEV:
        if not x_user_id or not x_user_id.strip():
            raise HTTPException(
                status_code=401,
                detail="no verified identity (dev mode requires X-User-ID)",
            )
        return x_user_id.strip()

    # Any non-dev mode is iap (config normalises unknown values to iap).
    if not config.iap_audience:
        raise HTTPException(status_code=503, detail="auth not configured")
    # ``x-iap-jwt-assertion`` is a transport alias the UI proxy sets beside the
    # canonical IAP header. Some intermediate platforms/proxies drop
    # ``x-goog-*`` headers; the alias carries the same signed JWT, which is
    # still fully verified below, so it grants no additional trust.
    assertion = iap_assertion or iap_assertion_alias
    if not assertion:
        # The UI proxy should always forward this header. Log its absence in
        # IAP mode so an edge/proxy regression is visible server-side; header
        # values (and the token) are never logged.
        logger.warning(
            "IAP mode request reached the API without an IAP assertion header "
            "(x-goog-iap-jwt-assertion or x-iap-jwt-assertion)"
        )
        raise HTTPException(status_code=401, detail="IAP authentication required")
    try:
        return verify_iap_jwt(assertion, config.iap_audience)
    except IapAuthError:
        logger.info("rejected an invalid IAP assertion")
        raise HTTPException(status_code=401, detail="invalid IAP assertion")


def require_canonical_enabled() -> None:
    """Gate the read-only canonical router. Disabled => 404, before any I/O."""
    from agentic_kg_api.config import get_api_config

    if not get_api_config().canonical_api_enabled:
        raise HTTPException(
            status_code=404,
            detail=(
                "the canonical projection API is disabled; set CANONICAL_API_ENABLED=1 to expose it"
            ),
        )


def get_canonical_reader(_: None = Depends(require_canonical_enabled)):
    """A read-only canonical reader.

    The reader is structurally not a ``GraphMutationStore`` (no ``apply``, no
    writer primitive, no store reference), so application code that receives it
    has no canonical write surface. Building one requires the opt-in
    ``migration`` extra; a flag-on deployment without it gets 503, not a 500.
    """
    from agentic_kg.migration.canonical_read import (
        canonical_read_target_from_env,
        open_canonical_reader,
    )

    global _canonical_reader
    if _canonical_reader is not None:
        return _canonical_reader
    try:
        _canonical_reader = open_canonical_reader(canonical_read_target_from_env())
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - reported as unavailable, not a crash
        logger.error("failed to open the canonical reader: %s", e)
        raise HTTPException(
            status_code=503,
            detail=f"canonical reader unavailable: {type(e).__name__}",
        ) from e
    return _canonical_reader
