"""Tier plumbing in the sandbox backend and the deploy probes (ADR-0014)."""

from __future__ import annotations

import json
from pathlib import Path

from agentic_kg.agents.config import SandboxConfig
from agentic_kg.agents.sandbox import (
    CloudRunJobBackend,
    run_tier1_check,
    run_tier2_check,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
DATASETS_DIR = REPO_ROOT / "config" / "datasets"
MANIFEST = REPO_ROOT / "config" / "experiment_datasets.json"


class _Store:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_bytes(self, uri, data, content_type=None):
        self.objects[uri] = data

    def download_bytes(self, uri):
        return self.objects.get(uri)


class _Run:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.calls: list[dict] = []

    def run_job(self, job, *, args, env, timeout=None):
        self.calls.append({"job": job, "args": args, "env": env, "timeout": timeout})
        prefix = args[0].rsplit("/", 1)[0]
        self.store.upload_bytes(f"{prefix}/stdout.txt", b'{"metrics": {"accuracy": 0.9}}')
        self.store.upload_bytes(f"{prefix}/stderr.txt", b"")
        self.store.upload_bytes(
            f"{prefix}/result.json", json.dumps({"exit_code": 0}).encode()
        )
        return "projects/p/locations/r/jobs/j/executions/e1"

    def get_execution(self, name):
        return {"completionTime": "2026-12-06T00:00:00Z", "succeededCount": 1}


def _config(**overrides) -> SandboxConfig:
    config = SandboxConfig()
    config.gcs_bucket = "bucket"
    config.project_id = "project"
    config.region = "us-central1"
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _experiment(tier: int = 1) -> dict:
    return {
        "tier": tier,
        "models": ["gpt-6.2-sol"],
        "datasets": ["factoid_qa_tiny"] if tier >= 2 else [],
        "run_token": "v1.payload.signature",
        "broker_url": "http://broker.test",
        "broker_audience": "https://api.test",
        "datasets_dir": str(DATASETS_DIR),
        "datasets_manifest": str(MANIFEST),
    }


class TestBackendTierEnv:
    def test_tier_one_env_and_timeout_override(self):
        store = _Store()
        run = _Run(store)
        backend = CloudRunJobBackend(_config(), store=store, run_client=run)
        backend.execute("print(1)", experiment=_experiment(1))
        call = run.calls[0]
        assert call["env"]["EXPERIMENT_TIER"] == "1"
        assert call["env"]["EXPERIMENT_RUN_TOKEN"] == "v1.payload.signature"
        assert call["env"]["EXPERIMENT_BROKER_URL"] == "http://broker.test"
        assert call["env"]["EXPERIMENT_MODELS"] == "gpt-6.2-sol"
        assert call["timeout"] == 600

    def test_tier_two_gets_a_longer_timeout_and_datasets(self):
        store = _Store()
        run = _Run(store)
        backend = CloudRunJobBackend(_config(), store=store, run_client=run)
        backend.execute("print(1)", experiment=_experiment(2))
        call = run.calls[0]
        assert call["env"]["EXPERIMENT_DATASETS"] == "factoid_qa_tiny"
        assert call["env"]["EXPERIMENT_DATASETS_DIR"] == str(DATASETS_DIR)
        assert call["timeout"] == 1200

    def test_tier_zero_does_not_pass_a_timeout_override(self):
        store = _Store()
        run = _Run(store)
        backend = CloudRunJobBackend(_config(), store=store, run_client=run)
        backend.execute("print(1)")
        call = run.calls[0]
        assert "timeout" not in call or call["timeout"] is None
        assert "EXPERIMENT_RUN_TOKEN" not in call["env"]


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = json.dumps(self._payload)

    def json(self) -> dict:
        return self._payload


class _FakeHttp:
    """A broker-shaped HTTP client: 2 calls succeed, the 3rd is capped."""

    def __init__(self) -> None:
        self.calls = 0

    def post(self, url, *, headers, json, timeout):
        self.calls += 1
        if self.calls <= 2:
            return _Response(200, {"run": {"requests": self.calls}})
        return _Response(429, {"detail": "cap_requests: cap reached"})


class TestTierProbes:
    def test_tier_one_probe_skips_without_infrastructure(self):
        report = run_tier1_check(_config())
        assert report.skipped is True
        assert report.category == "skipped"
        assert report.ok is True

    def test_tier_one_probe_accepts_a_metered_broker(self):
        config = _config()
        config.broker_url = "http://broker.test"
        config.broker_token_secret = "secret"
        config.allowed_models = ["gpt-6.2-sol", "text-embedding-3-small"]
        report = run_tier1_check(config, http=_FakeHttp())
        assert report.ok is True
        assert report.category == "ok"

    def test_tier_one_probe_fails_when_the_cap_is_not_enforced(self):
        class _NoCapHttp(_FakeHttp):
            def post(self, url, *, headers, json, timeout):
                return _Response(200, {"run": {}})

        config = _config()
        config.broker_url = "http://broker.test"
        config.broker_token_secret = "secret"
        config.allowed_models = ["gpt-6.2-sol", "text-embedding-3-small"]
        report = run_tier1_check(config, http=_NoCapHttp())
        assert report.ok is False
        assert report.category == "cap_not_enforced"

    def test_tier_one_probe_accepts_empty_content_with_200(self):
        class _EmptyContentHttp:
            def __init__(self) -> None:
                self.chat_calls = 0
                self.payloads: list[dict] = []

            def post(self, url, *, headers, json, timeout):
                self.payloads.append(json)
                if url.endswith("/embed"):
                    return _Response(
                        200, {"embeddings": [[0.1]], "run": {"requests": 2}}
                    )
                self.chat_calls += 1
                if self.chat_calls == 1:
                    return _Response(200, {"content": "", "run": {"requests": 1}})
                return _Response(429, {"detail": "cap_requests: cap reached"})

        config = _config()
        config.broker_url = "http://broker.test"
        config.broker_token_secret = "secret"
        config.allowed_models = ["gpt-6.2-sol", "text-embedding-3-small"]
        http = _EmptyContentHttp()
        report = run_tier1_check(config, http=http)
        assert report.ok is True
        assert report.category == "ok"
        assert http.payloads[0]["max_tokens"] == 256

    def test_frontend_404_is_reported_as_unreachable_not_a_route_bug(self):
        # The 2026-12-09 staging deploy: the request left over managed egress,
        # so the internal-only broker's Google Frontend answered with an HTML
        # 404. It is a network-path failure, not a missing FastAPI route.
        frontend_page = (
            "<html><head><title>404 Page not found</title></head>"
            "<body><h1>Error: Page not found</h1>"
            "<h2>The requested URL was not found on this server.</h2></body></html>"
        )

        class _Frontend404(_Response):
            def __init__(self) -> None:
                super().__init__(404)
                self.text = frontend_page

        class _Http:
            def post(self, url, *, headers, json, timeout):
                return _Frontend404()

        config = _config()
        config.broker_url = "http://broker.test"
        config.broker_token_secret = "secret"
        config.allowed_models = ["gpt-6.2-sol", "text-embedding-3-small"]
        report = run_tier1_check(config, http=_Http())
        assert report.ok is False
        assert report.category == "broker_error"
        assert "Google Frontend" in report.message
        assert "did not reach a container" in report.message
        assert "VPC/Private Google Access" in report.message

    def test_tier_two_probe_loads_a_fixture(self, monkeypatch):
        monkeypatch.setenv("EXPERIMENT_DATASETS_MANIFEST", str(MANIFEST))
        config = _config()
        config.datasets_dir = str(DATASETS_DIR)
        report = run_tier2_check(config)
        assert report.ok is True, report.message
        assert report.category == "ok"

    def test_tier_two_probe_skips_without_datasets(self, monkeypatch, tmp_path):
        monkeypatch.setenv("EXPERIMENT_DATASETS_MANIFEST", str(MANIFEST))
        monkeypatch.delenv("EXPERIMENT_DATASETS_BUCKET", raising=False)
        config = _config()
        config.datasets_dir = str(tmp_path)
        report = run_tier2_check(config)
        assert report.skipped is True
        assert report.category == "skipped"
