"""
Agent configuration.

Per-agent LLM settings, sandbox configuration, and checkpoint policies.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from agentic_kg.agents.graph_port import graph_source_from_env
from agentic_kg.llm_config import (
    CONTINUATION_MAX_OUTPUT_TOKENS,
    EVALUATION_CODE_MAX_OUTPUT_TOKENS,
    SYNTHESIS_MAX_OUTPUT_TOKENS,
    default_chat_model,
    resolve_max_output_tokens,
)


@dataclass
class AgentLLMConfig:
    """LLM settings for a specific agent.

    ``max_tokens`` is the completion budget for one call (reasoning + visible
    output), passed through to the client per call. The default reads
    ``LLM_MAX_OUTPUT_TOKENS``; an agent that legitimately needs more sets an
    explicit budget below.
    """

    model: str = field(default_factory=default_chat_model)
    temperature: float = 0.3
    max_tokens: int = field(default_factory=resolve_max_output_tokens)


@dataclass
class SandboxConfig:
    """Execution sandbox configuration for the Evaluation Agent."""

    image: str = field(
        default_factory=lambda: os.getenv(
            "SANDBOX_IMAGE", "python:3.12-slim"
        )
    )
    timeout_seconds: int = field(
        default_factory=lambda: int(os.getenv("SANDBOX_TIMEOUT", "300"))
    )
    memory_limit: str = field(
        default_factory=lambda: os.getenv("SANDBOX_MEMORY", "2g")
    )
    cpu_limit: float = field(
        default_factory=lambda: float(os.getenv("SANDBOX_CPU", "1.0"))
    )
    network_disabled: bool = True
    read_only_rootfs: bool = True
    pip_packages: list[str] = field(
        default_factory=lambda: [
            "numpy",
            "scipy",
            "scikit-learn",
            "pandas",
        ]
    )

    # Backend selection. ``docker`` is the local/dev default; staging sets
    # ``cloudrun_job`` because Cloud Run has no Docker daemon.
    backend: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_BACKEND", "docker")
    )
    gcs_bucket: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_GCS_BUCKET", "")
    )
    gcs_prefix: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_GCS_PREFIX", "experiments")
    )
    #: GCS API endpoint. This is a *per-runtime* setting: the API service, the
    #: ingest/nightly worker Job and the experiment Job have different egress,
    #: so a value persisted by one must not be forced on another. The backend
    #: probes this endpoint and falls back to ``gcs_endpoint_fallback`` when the
    #: running process cannot reach it (see ``sandbox.resolve_gcs_endpoint``).
    gcs_endpoint: str = field(
        default_factory=lambda: os.getenv(
            "EXPERIMENT_GCS_ENDPOINT", "https://storage.googleapis.com"
        )
    )
    #: Endpoint used when ``gcs_endpoint`` is unreachable from this process.
    #: The public GCS endpoint is reachable through Cloud Run managed egress
    #: even on a VPC with ``PRIVATE_RANGES_ONLY``; the private VIP is not.
    gcs_endpoint_fallback: str = field(
        default_factory=lambda: os.getenv(
            "EXPERIMENT_GCS_ENDPOINT_FALLBACK", "https://storage.googleapis.com"
        )
    )
    #: Short connect timeout for the endpoint probe. A blocked egress path
    #: should fail in seconds, not after the storage client's 120 s retry loop.
    gcs_connect_timeout_seconds: float = field(
        default_factory=lambda: float(
            os.getenv("EXPERIMENT_GCS_CONNECT_TIMEOUT_SECONDS", "5")
        )
    )
    #: Per-request timeout for GCS reads/writes (retries are disabled so a
    #: broken path surfaces the real error instead of a long RetryError).
    gcs_request_timeout_seconds: float = field(
        default_factory=lambda: float(
            os.getenv("EXPERIMENT_GCS_REQUEST_TIMEOUT_SECONDS", "30")
        )
    )
    project_id: str = field(
        default_factory=lambda: os.getenv("GCP_PROJECT", "")
    )
    region: str = field(
        default_factory=lambda: os.getenv("GCP_REGION", "us-central1")
    )
    job_name: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_JOB_NAME", "")
    )
    image_digest: str | None = field(
        default_factory=lambda: os.getenv("EXPERIMENT_IMAGE_DIGEST") or None
    )
    poll_interval_seconds: float = field(
        default_factory=lambda: float(
            os.getenv("EXPERIMENT_POLL_INTERVAL_SECONDS", "2")
        )
    )
    max_output_chars: int = 50000

    # --- Experiment tiers (ADR-0014) -------------------------------------
    #: Tier 0 (simulation) is the default. A gate may request Tier 1/2; if the
    #: infrastructure below is absent the evaluation degrades to Tier 0 and
    #: records why.
    default_tier: int = field(
        default_factory=lambda: int(os.getenv("EXPERIMENT_DEFAULT_TIER", "0"))
    )
    #: Internal broker endpoint the worker mints against and the sandbox calls.
    broker_url: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_BROKER_URL", "")
    )
    #: Audience of the experiment identity token the sandbox presents.
    broker_audience: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_BROKER_AUDIENCE", "")
    )
    #: HMAC signing secret for run tokens. Readable by the API/worker only; the
    #: sandbox receives a minted token, never this value.
    broker_token_secret: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_BROKER_TOKEN_SECRET", "")
    )
    #: Comma-separated broker model allow-list (empty uses the code default).
    allowed_models: list[str] = field(
        default_factory=lambda: [
            item.strip()
            for item in os.getenv("EXPERIMENT_ALLOWED_MODELS", "").split(",")
            if item.strip()
        ]
    )
    #: Curated dataset locations. The image bundles tiny fixtures; a read-only
    #: bucket prefix can serve larger subsets when Terraform grants it.
    datasets_dir: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_DATASETS_DIR", "")
    )
    datasets_manifest: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_DATASETS_MANIFEST", "")
    )
    datasets_bucket: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_DATASETS_BUCKET", "")
    )
    datasets_prefix: str = field(
        default_factory=lambda: os.getenv("EXPERIMENT_DATASETS_PREFIX", "datasets")
    )
    run_token_ttl_seconds: int = field(
        default_factory=lambda: int(
            os.getenv("EXPERIMENT_RUN_TOKEN_TTL_SECONDS", "1800")
        )
    )


@dataclass
class CheckpointConfig:
    """Which workflow steps require human approval."""

    require_problem_selection: bool = True
    require_proposal_approval: bool = True
    require_evaluation_review: bool = True


@dataclass
class AgentConfig:
    """Top-level configuration for the agent workflow."""

    ranking: AgentLLMConfig = field(default_factory=lambda: AgentLLMConfig(
        temperature=0.2,
        # Per ranking *batch*; the env default already leaves room for
        # reasoning, and batching keeps the visible output small.
        max_tokens=resolve_max_output_tokens(),
    ))
    continuation: AgentLLMConfig = field(default_factory=lambda: AgentLLMConfig(
        temperature=0.5,
        max_tokens=max(
            resolve_max_output_tokens(), CONTINUATION_MAX_OUTPUT_TOKENS
        ),
    ))
    evaluation: AgentLLMConfig = field(default_factory=lambda: AgentLLMConfig(
        temperature=0.2,
        # Evaluation returns a complete Python script, so the visible output is
        # larger than a normal structured response. The override is a floor:
        # an operator can still raise it with LLM_MAX_OUTPUT_TOKENS.
        max_tokens=max(
            resolve_max_output_tokens(), EVALUATION_CODE_MAX_OUTPUT_TOKENS
        ),
    ))
    synthesis: AgentLLMConfig = field(default_factory=lambda: AgentLLMConfig(
        temperature=0.3,
        max_tokens=max(resolve_max_output_tokens(), SYNTHESIS_MAX_OUTPUT_TOKENS),
    ))
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    checkpoints: CheckpointConfig = field(default_factory=CheckpointConfig)
    #: ``AGENT_GRAPH_SOURCE``: legacy (default) or canonical (ADR-0010).
    graph_source: str = field(default_factory=graph_source_from_env)


_config: AgentConfig | None = None


def get_agent_config() -> AgentConfig:
    """Get agent configuration singleton."""
    global _config
    if _config is None:
        _config = AgentConfig()
    return _config


def reset_agent_config() -> None:
    """Reset config singleton (for testing)."""
    global _config
    _config = None
