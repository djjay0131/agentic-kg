"""Experiment tier selection, availability and degradation (ADR-0014)."""

from __future__ import annotations

from agentic_kg.agents.experiment_tiers import (
    TIER_BROKER_MODELS,
    TIER_REAL_DATA,
    TIER_SIMULATION,
    ExperimentTierRequest,
    detect_availability,
    estimate_cost,
    experiment_options,
    load_manifest,
    price_table,
    price_table_path,
    resolve_experiment_request,
    tier_label,
    tier_memory_limit,
    tier_timeout_seconds,
)


def _env(**overrides):
    base = {
        "EXPERIMENT_BROKER_URL": "",
        "EXPERIMENT_BROKER_TOKEN_SECRET": "",
        "EXPERIMENT_ALLOWED_MODELS": "gpt-6.2-sol,text-embedding-3-small",
        "EXPERIMENT_DATASETS_DIR": "",
        "EXPERIMENT_DATASETS_BUCKET": "",
    }
    base.update(overrides)
    return base


class TestRequestNormalisation:
    def test_tier_is_clamped(self):
        request = ExperimentTierRequest.from_mapping(
            {"tier": 9}, environ=_env()
        )
        assert request.tier == TIER_REAL_DATA
        request = ExperimentTierRequest.from_mapping(
            {"tier": -3}, environ=_env()
        )
        assert request.tier == TIER_SIMULATION

    def test_unknown_models_and_datasets_are_dropped(self):
        request = ExperimentTierRequest.from_mapping(
            {
                "tier": 2,
                "models": ["gpt-6.2-sol", "not-a-model"],
                "datasets": ["factoid_qa_tiny", "invented-dataset"],
            },
            environ=_env(),
        )
        assert request.models == ["gpt-6.2-sol"]
        assert request.datasets == ["factoid_qa_tiny"]
        assert any("not-a-model" in note for note in request.notes)
        assert any("invented-dataset" in note for note in request.notes)

    def test_tier_one_defaults_to_a_chat_and_embedding_model(self):
        request = ExperimentTierRequest.from_mapping(
            {"tier": 1}, environ=_env()
        )
        assert "gpt-6.2-sol" in request.models
        assert "text-embedding-3-small" in request.models

    def test_datasets_are_cleared_below_tier_two(self):
        request = ExperimentTierRequest.from_mapping(
            {"tier": 1, "datasets": ["factoid_qa_tiny"]}, environ=_env()
        )
        assert request.datasets == []

    def test_budget_is_clamped(self):
        request = ExperimentTierRequest.from_mapping(
            {"tier": 1, "budget_usd": 999}, environ=_env()
        )
        assert request.budget_usd <= 5.0

    def test_nested_experiment_payload_is_accepted(self):
        request = ExperimentTierRequest.from_mapping(
            {"experiment": {"tier": 1, "budget_usd": 0.2}}, environ=_env()
        )
        assert request.tier == 1
        assert request.budget_usd == 0.2


class TestAvailabilityAndDegradation:
    def test_unconfigured_broker_is_unavailable(self):
        availability = detect_availability(_env())
        assert availability.broker_available is False
        assert "EXPERIMENT_BROKER_URL" in availability.broker_reason

    def test_configured_broker_is_available(self):
        availability = detect_availability(
            _env(
                EXPERIMENT_BROKER_URL="http://broker.test",
                EXPERIMENT_BROKER_TOKEN_SECRET="secret",
            )
        )
        assert availability.available(TIER_BROKER_MODELS) is True

    def test_tier_two_needs_datasets(self):
        availability = detect_availability(
            _env(
                EXPERIMENT_BROKER_URL="http://broker.test",
                EXPERIMENT_BROKER_TOKEN_SECRET="secret",
            )
        )
        assert availability.available(TIER_BROKER_MODELS) is True
        assert availability.available(TIER_REAL_DATA) is False

    def test_requested_tier_degrades_to_zero_when_unavailable(self):
        request = ExperimentTierRequest(
            tier=2, models=["gpt-6.2-sol"], datasets=["factoid_qa_tiny"]
        )
        resolved = resolve_experiment_request(request, detect_availability(_env()))
        assert resolved.tier == TIER_SIMULATION
        assert resolved.degraded is True
        assert "Tier 2 was requested" in resolved.degraded_reason

    def test_tier_two_degrades_to_tier_one_when_only_broker_exists(self):
        request = ExperimentTierRequest(
            tier=2, models=["gpt-6.2-sol"], datasets=["factoid_qa_tiny"]
        )
        availability = detect_availability(
            _env(
                EXPERIMENT_BROKER_URL="http://broker.test",
                EXPERIMENT_BROKER_TOKEN_SECRET="secret",
            )
        )
        resolved = resolve_experiment_request(request, availability)
        assert resolved.tier == TIER_BROKER_MODELS
        assert resolved.degraded is True
        assert resolved.request.datasets == []


class TestManifestAndOptions:
    def test_manifest_records_licences(self):
        manifest = load_manifest()
        assert "factoid_qa_tiny" in manifest
        assert manifest["factoid_qa_tiny"]["licence"]
        assert manifest["kg_link_prediction_tiny"]["licence"]

    def test_options_list_three_tiers(self):
        options = experiment_options(_env())
        assert [tier["tier"] for tier in options["tiers"]] == [0, 1, 2]
        assert options["tiers"][0]["label"] == "simulation only"
        assert options["tiers"][0]["available"] is True
        assert options["tiers"][1]["available"] is False
        assert options["models"]


class TestPricingAndBudgets:
    def test_estimate_cost(self):
        assert estimate_cost("gpt-6.2-sol", 1_000_000, 0) > 0
        assert estimate_cost("unknown-model", 1_000, 1_000) == 0.0

    def test_price_override(self):
        env = _env(EXPERIMENT_MODEL_PRICES='{"gpt-6.2-sol": {"input": 1, "output": 2}}')
        assert estimate_cost("gpt-6.2-sol", 1_000_000, 1_000_000, environ=env) == 3.0

    def test_tier_timeouts_and_memory(self):
        assert tier_timeout_seconds(0) == 300
        assert tier_timeout_seconds(1) == 600
        assert tier_timeout_seconds(2) == 1200
        assert tier_memory_limit(2).endswith("Gi")

    def test_labels(self):
        assert tier_label(0) == "simulation only"
        assert "real" in tier_label(1)
        assert "real" in tier_label(2)


class TestPriceTableIsData:
    def test_default_table_comes_from_the_reviewed_file(self):
        path = price_table_path({})
        assert path is not None and path.name == "experiment_model_prices.json"
        table = price_table({})
        assert set(table) >= {
            "gpt-6.2-sol",
            "claude-sonnet-5-5",
            "text-embedding-3-small",
        }
        assert table["gpt-6.2-sol"]["input"] > 0

    def test_missing_file_fails_closed(self, tmp_path):
        # No data file and no override -> no priced models, so the broker would
        # reject every model instead of inventing a price.
        assert price_table({"EXPERIMENT_MODEL_PRICES_FILE": str(tmp_path / "nope.json")}) == {}

    def test_env_override_merges_over_the_file(self):
        table = price_table(
            {"EXPERIMENT_MODEL_PRICES": '{"gpt-6.2-sol": {"input": 1, "output": 2}}'}
        )
        assert table["gpt-6.2-sol"] == {"input": 1.0, "output": 2.0}
        assert "text-embedding-3-small" in table
