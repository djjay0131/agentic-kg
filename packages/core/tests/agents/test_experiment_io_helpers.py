"""The sandbox-side helpers: brokered calls and curated datasets (ADR-0014)."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest
from agentic_kg.agents import experiment_io
from agentic_kg.agents.experiment_broker import mint_run_token

REPO_ROOT = Path(__file__).resolve().parents[4]
DATASETS_DIR = REPO_ROOT / "config" / "datasets"
MANIFEST = REPO_ROOT / "config" / "experiment_datasets.json"
SECRET = "helper-secret"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _token(run_id: str = "run-helper") -> str:
    return mint_run_token(
        run_id=run_id,
        experiment_id="exp-helper",
        tier=1,
        models=["gpt-6.2-sol", "text-embedding-3-small"],
        datasets=[],
        caps={
            "max_requests": 2,
            "max_input_tokens": 1000,
            "max_output_tokens": 1000,
            "max_usd": 0.1,
            "wall_clock_seconds": 60,
        },
        secret=SECRET,
    )


@pytest.fixture
def broker_env(monkeypatch):
    monkeypatch.setenv("EXPERIMENT_BROKER_URL", "http://broker.test")
    monkeypatch.setenv("EXPERIMENT_RUN_TOKEN", _token())
    monkeypatch.delenv("EXPERIMENT_BROKER_AUDIENCE", raising=False)


class TestLLMHelper:
    def test_chat_returns_content(self, broker_env, monkeypatch):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(
                {
                    "url": request.full_url,
                    "body": json.loads(request.data),
                    "run_token": request.headers.get("X-experiment-run-token"),
                }
            )
            return _FakeResponse({"content": "hello", "usage": {}})

        monkeypatch.setattr(experiment_io.urllib.request, "urlopen", fake_urlopen)
        assert (
            experiment_io.llm.chat(
                model="gpt-6.2-sol",
                messages=[{"role": "user", "content": "hi"}],
            )
            == "hello"
        )
        assert calls[0]["url"].endswith("/internal/experiments/broker/chat")
        assert calls[0]["run_token"]

    def test_completion_wraps_a_prompt(self, broker_env, monkeypatch):
        seen = {}

        def fake_urlopen(request, timeout=0):
            seen.update(json.loads(request.data))
            return _FakeResponse({"content": "ok"})

        monkeypatch.setattr(experiment_io.urllib.request, "urlopen", fake_urlopen)
        assert (
            experiment_io.llm.completion(
                model="gpt-6.2-sol", prompt="hello", system="be terse"
            )
            == "ok"
        )
        assert seen["messages"][0] == {"role": "system", "content": "be terse"}
        assert seen["messages"][1]["content"] == "hello"

    def test_embed_returns_vectors(self, broker_env, monkeypatch):
        def fake_urlopen(request, timeout=0):
            return _FakeResponse({"embeddings": [[0.1, 0.2], [0.3, 0.4]]})

        monkeypatch.setattr(experiment_io.urllib.request, "urlopen", fake_urlopen)
        vectors = experiment_io.llm.embed(
            model="text-embedding-3-small", input=["a", "b"]
        )
        assert vectors == [[0.1, 0.2], [0.3, 0.4]]

    def test_usage_targets_the_token_run(self, broker_env, monkeypatch):
        seen = {}

        def fake_urlopen(request, timeout=0):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            return _FakeResponse({"run_id": "run-helper", "requests": 1})

        monkeypatch.setattr(experiment_io.urllib.request, "urlopen", fake_urlopen)
        usage = experiment_io.llm.usage()
        assert usage["requests"] == 1
        assert seen["url"].endswith("/usage/run-helper")
        assert seen["method"] == "GET"

    def test_over_cap_is_a_clear_broker_error(self, broker_env, monkeypatch):
        def fake_urlopen(request, timeout=0):
            body = json.dumps(
                {
                    "detail": "cap_requests: request cap of 2 reached",
                    "code": "cap_requests",
                }
            ).encode("utf-8")
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {}, io.BytesIO(body)
            )

        monkeypatch.setattr(experiment_io.urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(experiment_io.BrokerError) as exc:
            experiment_io.llm.chat(
                model="gpt-6.2-sol",
                messages=[{"role": "user", "content": "again"}],
            )
        assert "cap_requests" in str(exc.value)

    def test_missing_configuration_is_a_clear_error(self, monkeypatch):
        monkeypatch.delenv("EXPERIMENT_BROKER_URL", raising=False)
        monkeypatch.delenv("EXPERIMENT_RUN_TOKEN", raising=False)
        with pytest.raises(experiment_io.BrokerError):
            experiment_io.llm.chat(
                model="gpt-6.2-sol",
                messages=[{"role": "user", "content": "hi"}],
            )


class TestDatasetsHelper:
    @pytest.fixture
    def dataset_env(self, monkeypatch):
        monkeypatch.setenv("EXPERIMENT_DATASETS_DIR", str(DATASETS_DIR))
        monkeypatch.setenv("EXPERIMENT_DATASETS_MANIFEST", str(MANIFEST))
        monkeypatch.delenv("EXPERIMENT_DATASETS_BUCKET", raising=False)

    def test_load_a_fixture(self, dataset_env):
        dataset = experiment_io.datasets.load("factoid_qa_tiny")
        assert len(dataset) == 5
        assert dataset.rows[0]["question"]
        assert dataset.version == "v1"
        assert dataset.licence == "CC0-1.0"

    def test_list_reports_manifest_entries(self, dataset_env):
        names = {entry["name"] for entry in experiment_io.datasets.list()}
        assert {"factoid_qa_tiny", "kg_link_prediction_tiny"} <= names

    def test_unknown_dataset_is_refused(self, dataset_env):
        with pytest.raises(experiment_io.DatasetError):
            experiment_io.datasets.load("totally-invented")

    def test_missing_file_is_refused(self, dataset_env):
        # squad2_dev_subset is in the manifest but not bundled/downloadable.
        with pytest.raises(experiment_io.DatasetError):
            experiment_io.datasets.load("squad2_dev_subset")
