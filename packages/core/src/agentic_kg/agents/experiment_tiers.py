"""Experiment tiers: what an evaluation is allowed to do, and at what cost.

ADR-0009 gave the evaluation sandbox no network and no secrets, so every
experiment was a simulation. ADR-0014 adds two explicit, human-approved tiers on
top of that baseline:

* **Tier 0** -- offline simulation (the unchanged default).
* **Tier 1** -- real-model access through the internal broker.
* **Tier 2** -- Tier 1 plus a curated, read-only dataset store and a longer
  time/memory budget.

This module is deliberately standard-library only. The experiment image imports
:mod:`experiment_io` without the rest of ``agentic_kg``; keeping the tier policy
free of application imports lets the same rules travel with a generated script
if needed. Availability is read from the environment so a tier that has not been
applied degrades cleanly to Tier 0 instead of failing a run.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

TIER_SIMULATION = 0
TIER_BROKER_MODELS = 1
TIER_REAL_DATA = 2

#: Public Terraform seed value for the run-token signing secret. It is in the
#: repo, so it must never sign a real token; availability treats it as absent.
TOKEN_SECRET_PLACEHOLDER = "unset-seed-not-a-signing-key"

TIER_LABELS = {
    TIER_SIMULATION: "simulation only",
    TIER_BROKER_MODELS: "real models (brokered)",
    TIER_REAL_DATA: "real models and real data",
}

#: Models the broker may forward to. ``LLM_MODEL`` is included automatically so
#: a deployment that changes its chat model does not silently lose the broker.
_DEFAULT_MODELS = ("gpt-6.2-sol", "claude-sonnet-5-5", "text-embedding-3-small")

#: The price table is data, not code: ``config/experiment_model_prices.json``.
#: It records the USD-per-1,000,000-token price for each allow-listed model and
#: is reviewed with the model allow-list. A model absent from the table is
#: rejected by the broker (fail closed) rather than guessed at. Override or
#: extend it with ``EXPERIMENT_MODEL_PRICES`` (JSON: ``{"model": {"input": 1.0,
#: "output": 2.0}}``) or point at another file with
#: ``EXPERIMENT_MODEL_PRICES_FILE``.
_PRICE_TABLE_NAME = "experiment_model_prices.json"
_PRICE_TABLE_ENV = "EXPERIMENT_MODEL_PRICES"
_PRICE_TABLE_FILE_ENV = "EXPERIMENT_MODEL_PRICES_FILE"

#: Chat models have an output price; embedding models do not. A model absent
#: from the price table is rejected rather than guessed at.
_EMBEDDING_PREFIXES = ("text-embedding", "embedding")

#: Default per-run caps for Tier 1/2, before the human edits the USD cap.
_DEFAULT_CAPS = {
    "max_requests": 40,
    "max_input_tokens": 60_000,
    "max_output_tokens": 20_000,
    "max_usd": 0.50,
    "wall_clock_seconds": 900,
}

#: Upper bounds a worker may not exceed when minting a run token. A compromised
#: worker is still bounded by these; Terraform sets them next to the broker.
_SERVER_MAX = {
    "max_requests": 200,
    "max_input_tokens": 400_000,
    "max_output_tokens": 120_000,
    "max_usd": 5.0,
    "wall_clock_seconds": 1_800,
}

_MANIFEST_ENV = "EXPERIMENT_DATASETS_MANIFEST"
_DATASETS_DIR_ENV = "EXPERIMENT_DATASETS_DIR"
_DATASETS_BUCKET_ENV = "EXPERIMENT_DATASETS_BUCKET"
_DEFAULT_MANIFEST_NAME = "experiment_datasets.json"


def _env(environ: Mapping[str, str], name: str, default: str = "") -> str:
    value = environ.get(name)
    return default if value is None else str(value)


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return number


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _repo_root() -> Optional[Path]:
    """Best-effort repository root for the checked-in manifest, if present.

    Walks up from this module first (editable install / the image's ``/app``
    copy), then from the process working directory. The second check matters in
    CI, where the package is installed into site-packages while the manifest
    lives in the checked-out repository.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "config" / _DEFAULT_MANIFEST_NAME
        if candidate.is_file():
            return parent
    cwd = Path.cwd()
    if (cwd / "config" / _DEFAULT_MANIFEST_NAME).is_file():
        return cwd
    return None


def manifest_path(environ: Mapping[str, str] | None = None) -> Optional[Path]:
    """Locate the dataset manifest without importing anything external.

    Order: explicit env path, the image copy beside the script, then the repo's
    ``config/`` directory. ``None`` means the manifest is not present.
    """
    environ = environ if environ is not None else os.environ
    explicit = _env(environ, _MANIFEST_ENV).strip()
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None
    beside = Path(__file__).resolve().with_name(_DEFAULT_MANIFEST_NAME)
    if beside.is_file():
        return beside
    root = _repo_root()
    if root is not None:
        return root / "config" / _DEFAULT_MANIFEST_NAME
    return None


def load_manifest(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return the dataset manifest, or an empty mapping when absent/invalid."""
    path = manifest_path(environ)
    if path is None:
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    datasets = parsed.get("datasets")
    return datasets if isinstance(datasets, dict) else {}


def allowed_models(environ: Mapping[str, str] | None = None) -> list[str]:
    """The broker's model allow-list (keyed by model id, order preserved)."""
    environ = environ if environ is not None else os.environ
    configured = _csv(_env(environ, "EXPERIMENT_ALLOWED_MODELS"))
    models = configured or list(_DEFAULT_MODELS)
    chat_model = _env(environ, "LLM_MODEL").strip()
    if chat_model and chat_model not in models:
        models.append(chat_model)
    return list(dict.fromkeys(models))


def price_table_path(
    environ: Mapping[str, str] | None = None,
) -> Optional[Path]:
    """Locate the checked-in price table, or ``None`` when it is absent."""
    environ = environ if environ is not None else os.environ
    explicit = _env(environ, _PRICE_TABLE_FILE_ENV).strip()
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None
    beside = Path(__file__).resolve().with_name(_PRICE_TABLE_NAME)
    if beside.is_file():
        return beside
    root = _repo_root()
    if root is not None:
        return root / "config" / _PRICE_TABLE_NAME
    return None


def _price_data(environ: Mapping[str, str]) -> dict[str, dict[str, float]]:
    path = price_table_path(environ)
    if path is None:
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    prices = parsed.get("prices") if isinstance(parsed, dict) else None
    if not isinstance(prices, dict):
        return {}
    table: dict[str, dict[str, float]] = {}
    for model, price in prices.items():
        if isinstance(price, dict):
            table[str(model)] = {
                "input": _as_float(price.get("input"), 0.0),
                "output": _as_float(price.get("output"), 0.0),
            }
    return table


def price_table(
    environ: Mapping[str, str] | None = None,
) -> dict[str, dict[str, float]]:
    """The configured per-model price table (USD per 1M tokens).

    The default is the reviewed data file. An env override is merged on top so
    an operator can correct one price without editing the file. Unknown models
    have no entry and the broker refuses them.
    """
    environ = environ if environ is not None else os.environ
    table = _price_data(environ)
    override = _env(environ, _PRICE_TABLE_ENV).strip()
    if override:
        try:
            parsed = json.loads(override)
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            for model, price in parsed.items():
                if isinstance(price, dict):
                    table[str(model)] = {
                        "input": _as_float(price.get("input"), 0.0),
                        "output": _as_float(price.get("output"), 0.0),
                    }
    return table


def is_embedding_model(model: str) -> bool:
    lowered = (model or "").lower()
    return any(lowered.startswith(prefix) for prefix in _EMBEDDING_PREFIXES)


def estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Estimate USD for one call from the configured price table.

    An unknown model has no price and therefore cannot be metered; the broker
    rejects it before this is called. Here it costs nothing rather than guessing.
    """
    prices = price_table(environ).get(model)
    if not prices:
        return 0.0
    cost = (
        max(0, input_tokens) * prices.get("input", 0.0)
        + max(0, output_tokens) * prices.get("output", 0.0)
    ) / 1_000_000.0
    return round(cost, 8)


def server_caps(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Absolute caps the broker enforces regardless of the minted token."""
    environ = environ if environ is not None else os.environ
    return {
        "max_requests": _as_int(
            _env(environ, "EXPERIMENT_SERVER_MAX_REQUESTS"),
            _SERVER_MAX["max_requests"],
        ),
        "max_input_tokens": _as_int(
            _env(environ, "EXPERIMENT_SERVER_MAX_INPUT_TOKENS"),
            _SERVER_MAX["max_input_tokens"],
        ),
        "max_output_tokens": _as_int(
            _env(environ, "EXPERIMENT_SERVER_MAX_OUTPUT_TOKENS"),
            _SERVER_MAX["max_output_tokens"],
        ),
        "max_usd": _as_float(
            _env(environ, "EXPERIMENT_SERVER_MAX_USD"), _SERVER_MAX["max_usd"]
        ),
        "wall_clock_seconds": _as_int(
            _env(environ, "EXPERIMENT_SERVER_MAX_WALL_CLOCK_SECONDS"),
            _SERVER_MAX["wall_clock_seconds"],
        ),
    }


@dataclass
class ExperimentTierRequest:
    """The tier and resources a human granted at the proposal gate."""

    tier: int = TIER_SIMULATION
    models: list[str] = field(default_factory=list)
    datasets: list[str] = field(default_factory=list)
    budget_usd: float = 0.0
    max_requests: int = 0
    max_input_tokens: int = 0
    max_output_tokens: int = 0
    wall_clock_seconds: int = 0
    source: str = "default"
    notes: list[str] = field(default_factory=list)

    @property
    def is_real(self) -> bool:
        return self.tier >= TIER_BROKER_MODELS

    @property
    def label(self) -> str:
        return tier_label(self.tier)

    def caps(self, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
        """The effective caps for the run token (defaults filled in)."""
        defaults = dict(_DEFAULT_CAPS)
        return {
            "max_requests": self.max_requests or defaults["max_requests"],
            "max_input_tokens": self.max_input_tokens
            or defaults["max_input_tokens"],
            "max_output_tokens": self.max_output_tokens
            or defaults["max_output_tokens"],
            "max_usd": self.budget_usd or defaults["max_usd"],
            "wall_clock_seconds": self.wall_clock_seconds
            or defaults["wall_clock_seconds"],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "models": list(self.models),
            "datasets": list(self.datasets),
            "budget_usd": self.budget_usd,
            "max_requests": self.max_requests,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "wall_clock_seconds": self.wall_clock_seconds,
            "source": self.source,
        }

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        environ: Mapping[str, str] | None = None,
        source: str = "gate",
    ) -> "ExperimentTierRequest":
        """Normalise a gate payload (or a bare config) into a request.

        Accepts either ``{"experiment": {...}}`` (what the UI submits) or a flat
        mapping. Unknown models and datasets are dropped with a note: a human
        typo must not become a broker call or an invented dataset.
        """
        environ = environ if environ is not None else os.environ
        data = data or {}
        nested = data.get("experiment")
        payload: Mapping[str, Any] = nested if isinstance(nested, Mapping) else data

        models = _csv_or_list(payload.get("models"))
        datasets = _csv_or_list(payload.get("datasets"))
        notes: list[str] = []
        allowed = allowed_models(environ)
        if models:
            kept = [model for model in models if model in allowed]
            dropped = [model for model in models if model not in allowed]
            if dropped:
                notes.append(f"ignored models not in the allow-list: {dropped}")
            models = kept
        manifest = load_manifest(environ)
        if datasets:
            kept_ds = [name for name in datasets if name in manifest]
            dropped_ds = [name for name in datasets if name not in manifest]
            if dropped_ds:
                notes.append(
                    f"ignored datasets not in the manifest: {dropped_ds}"
                )
            datasets = kept_ds

        tier = _as_int(payload.get("tier", payload.get("experiment_tier")), 0)
        tier = int(_clamp(tier, TIER_SIMULATION, TIER_REAL_DATA))
        budget = _as_float(
            payload.get("budget_usd", payload.get("experiment_budget_usd")), 0.0
        )
        if budget < 0:
            notes.append("negative budget ignored; using the default cap")
            budget = 0.0
        elif budget > _SERVER_MAX["max_usd"]:
            notes.append(
                f"budget {budget:.2f} exceeds the server maximum; clamped"
            )
            budget = _SERVER_MAX["max_usd"]

        request = cls(
            tier=tier,
            models=models,
            datasets=datasets if tier >= TIER_REAL_DATA else [],
            budget_usd=round(budget, 4),
            max_requests=_as_int(payload.get("max_requests"), 0),
            max_input_tokens=_as_int(payload.get("max_input_tokens"), 0),
            max_output_tokens=_as_int(payload.get("max_output_tokens"), 0),
            wall_clock_seconds=_as_int(payload.get("wall_clock_seconds"), 0),
            source=source,
            notes=notes,
        )
        if request.tier >= TIER_BROKER_MODELS and not request.models:
            request.models = default_models_for_tier(request.tier, environ)
        return request


def _csv_or_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return _csv(value)
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def default_models_for_tier(
    tier: int, environ: Mapping[str, str] | None = None
) -> list[str]:
    """One chat model and one embedding model from the allow-list."""
    models = allowed_models(environ)
    chat = next((m for m in models if not is_embedding_model(m)), None)
    embed = next((m for m in models if is_embedding_model(m)), None)
    chosen = [model for model in (chat, embed) if model]
    return chosen or models[:2]


def tier_label(tier: int) -> str:
    return TIER_LABELS.get(int(tier), TIER_LABELS[TIER_SIMULATION])


@dataclass
class TierAvailability:
    """Which tier infrastructure exists in this runtime."""

    broker_available: bool = False
    broker_reason: str = ""
    datasets_available: bool = False
    datasets_reason: str = ""
    models: list[str] = field(default_factory=list)
    datasets: list[str] = field(default_factory=list)

    def available(self, tier: int) -> bool:
        if tier <= TIER_SIMULATION:
            return True
        if not self.broker_available:
            return False
        if tier >= TIER_REAL_DATA and not self.datasets_available:
            return False
        return True

    def reason(self, tier: int) -> str:
        if tier <= TIER_SIMULATION:
            return ""
        if not self.broker_available:
            return self.broker_reason or "broker not configured"
        if tier >= TIER_REAL_DATA and not self.datasets_available:
            return self.datasets_reason or "dataset store not configured"
        return ""


def detect_availability(
    environ: Mapping[str, str] | None = None,
    *,
    datasets_dir: str | None = None,
) -> TierAvailability:
    """Report which tiers can run here, with a human-readable reason."""
    environ = environ if environ is not None else os.environ
    broker_url = _env(environ, "EXPERIMENT_BROKER_URL").strip()
    secret = _env(environ, "EXPERIMENT_BROKER_TOKEN_SECRET").strip()
    if secret == TOKEN_SECRET_PLACEHOLDER:
        secret = ""
    if broker_url and secret:
        broker_available = True
        broker_reason = ""
    elif not broker_url and not secret:
        broker_available = False
        broker_reason = "EXPERIMENT_BROKER_URL and its token secret are not configured"
    elif not broker_url:
        broker_available = False
        broker_reason = "EXPERIMENT_BROKER_URL is not configured"
    else:
        broker_available = False
        broker_reason = "EXPERIMENT_BROKER_TOKEN_SECRET is not configured"

    manifest = load_manifest(environ)
    directory = datasets_dir or _env(environ, _DATASETS_DIR_ENV)
    bucket = _env(environ, _DATASETS_BUCKET_ENV).strip()
    dataset_names = sorted(manifest)
    present = False
    if directory:
        root = Path(directory)
        present = any(
            (root / str(entry.get("file") or "")).is_file()
            for entry in manifest.values()
            if isinstance(entry, dict) and entry.get("file")
        )
    bundled = any(
        isinstance(entry, dict) and entry.get("bundled")
        for entry in manifest.values()
    )
    datasets_available = bool(manifest) and (present or bool(bucket))
    if datasets_available:
        datasets_reason = ""
    elif not manifest:
        datasets_reason = "dataset manifest is not present"
    else:
        datasets_reason = (
            "no dataset directory and no read-only dataset bucket configured"
        )
    # A bundled manifest without a directory is only usable if the caller sets
    # the directory; report what is actually reachable rather than assume.
    if bundled and not present and not bucket:
        datasets_reason = (
            "bundled fixtures exist but EXPERIMENT_DATASETS_DIR is not set"
        )

    return TierAvailability(
        broker_available=broker_available,
        broker_reason=broker_reason,
        datasets_available=datasets_available,
        datasets_reason=datasets_reason,
        models=allowed_models(environ),
        datasets=dataset_names,
    )


@dataclass
class ResolvedExperiment:
    """The request after availability has been applied."""

    request: ExperimentTierRequest
    requested_tier: int
    degraded: bool = False
    degraded_reason: str = ""

    @property
    def tier(self) -> int:
        return self.request.tier


def resolve_experiment_request(
    requested: ExperimentTierRequest,
    availability: TierAvailability,
) -> ResolvedExperiment:
    """Degrade a requested tier to the highest one that exists here."""
    requested_tier = requested.tier
    if availability.available(requested_tier):
        return ResolvedExperiment(request=requested, requested_tier=requested_tier)
    reason = availability.reason(requested_tier)
    effective = min(requested_tier, TIER_SIMULATION)
    if availability.available(TIER_BROKER_MODELS) and requested_tier >= TIER_BROKER_MODELS:
        effective = TIER_BROKER_MODELS
    degraded = ExperimentTierRequest(
        tier=effective,
        models=list(requested.models) if effective >= TIER_BROKER_MODELS else [],
        datasets=list(requested.datasets) if effective >= TIER_REAL_DATA else [],
        budget_usd=requested.budget_usd if effective >= TIER_BROKER_MODELS else 0.0,
        max_requests=requested.max_requests,
        max_input_tokens=requested.max_input_tokens,
        max_output_tokens=requested.max_output_tokens,
        wall_clock_seconds=requested.wall_clock_seconds,
        source=requested.source,
        notes=list(requested.notes),
    )
    return ResolvedExperiment(
        request=degraded,
        requested_tier=requested_tier,
        degraded=True,
        degraded_reason=(
            f"Tier {requested_tier} was requested but is unavailable "
            f"({reason}); ran Tier {effective} instead"
        ),
    )


def tier_timeout_seconds(
    tier: int, environ: Mapping[str, str] | None = None
) -> int:
    """The per-tier wall budget the sandbox backend should use."""
    environ = environ if environ is not None else os.environ
    if tier >= TIER_REAL_DATA:
        return _as_int(_env(environ, "EXPERIMENT_TIER2_TIMEOUT_SECONDS"), 1200)
    if tier >= TIER_BROKER_MODELS:
        return _as_int(_env(environ, "EXPERIMENT_TIER1_TIMEOUT_SECONDS"), 600)
    return _as_int(_env(environ, "EXPERIMENT_TIMEOUT_S"), 300)


def tier_memory_limit(
    tier: int, environ: Mapping[str, str] | None = None
) -> str:
    """The per-tier memory request for the sandbox backend."""
    environ = environ if environ is not None else os.environ
    if tier >= TIER_REAL_DATA:
        return _env(environ, "EXPERIMENT_TIER2_MEMORY", "4Gi")
    return _env(environ, "EXPERIMENT_TIER1_MEMORY", "2Gi")


def default_tier(environ: Mapping[str, str] | None = None) -> int:
    environ = environ if environ is not None else os.environ
    tier = _as_int(_env(environ, "EXPERIMENT_DEFAULT_TIER"), TIER_SIMULATION)
    return int(_clamp(tier, TIER_SIMULATION, TIER_REAL_DATA))


def experiment_options(
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The tier menu a gate renders: availability, models, datasets, caps."""
    environ = environ if environ is not None else os.environ
    availability = detect_availability(environ)
    manifest = load_manifest(environ)
    dataset_entries = []
    for name in availability.datasets:
        entry = manifest.get(name, {})
        dataset_entries.append(
            {
                "name": name,
                "task": str(entry.get("task") or ""),
                "version": str(entry.get("version") or ""),
                "licence": str(entry.get("licence") or ""),
                "bundled": bool(entry.get("bundled")),
            }
        )
    tiers = []
    for tier in (TIER_SIMULATION, TIER_BROKER_MODELS, TIER_REAL_DATA):
        caps = ExperimentTierRequest(tier=tier).caps(environ)
        tiers.append(
            {
                "tier": tier,
                "label": tier_label(tier),
                "available": availability.available(tier),
                "reason": availability.reason(tier),
                "default_budget_usd": caps["max_usd"],
                "max_requests": caps["max_requests"],
                "max_input_tokens": caps["max_input_tokens"],
                "max_output_tokens": caps["max_output_tokens"],
                "wall_clock_seconds": tier_timeout_seconds(tier, environ),
                "memory": tier_memory_limit(tier, environ),
                "models": list(availability.models) if tier >= TIER_BROKER_MODELS else [],
                "datasets": list(availability.datasets) if tier >= TIER_REAL_DATA else [],
            }
        )
    return {
        "default_tier": default_tier(environ),
        "tiers": tiers,
        "models": availability.models,
        "datasets": dataset_entries,
        "server_max_usd": _SERVER_MAX["max_usd"],
    }


def sanitize_dataset_name(name: str) -> bool:
    """Whether a dataset name is safe to use as a manifest key / filename."""
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", name or ""))
