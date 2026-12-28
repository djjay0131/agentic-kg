"""Offline estimate and recording-control tests for live extraction capture.

The estimate must be deterministic, offline and exactly reflect the prompts the
recording would send over the committed corpus.  Recording tests use a fake
real client (with and without provider usage attributes) and never touch a
provider; the production client stays behind ``default_real_client``.
"""

from __future__ import annotations

import json
import re
import sys
import types
from pathlib import Path

import pytest
from agentic_kg.migration.ingestion._contracts import ReplayMiss
from agentic_kg.migration.ingestion.corpus import load_corpus
from agentic_kg.migration.ingestion.recording import (
    CompletionBudgetExceeded,
    build_estimate,
    extraction_recording_path,
    extractor_requests,
    main,
    run_recording,
)
from agentic_kg.migration.ingestion.replay import (
    PromptRequest,
    replay_client_from_file,
)
from agentic_kg.paths import load_layout

#: Snapshot of the committed corpus prompts: 8 papers, 26 SectionChunker
#: sections, 5 research extractors = 130 calls.  input_tokens is the repo's
#: heuristic estimator summed over those prompts (max_output_tokens=0); the USD
#: figure prices input plus every call's full 16384-token output budget at
#: gpt-6.2-sol ($2/M input, $10/M output).
EXPECTED_CALLS = 130
EXPECTED_INPUT_TOKENS = 279563
EXPECTED_MAX_OUTPUT_TOKENS = 130 * 16384
EXPECTED_USD = 21.858326


def test_estimate_over_the_committed_corpus_is_deterministic_and_offline() -> None:
    first = build_estimate(environ={})
    second = build_estimate(environ={})

    assert first == second
    assert first["papers"] == 8
    assert first["calls"] == EXPECTED_CALLS
    assert first["input_tokens"] == EXPECTED_INPUT_TOKENS
    assert first["max_output_tokens_per_call"] == 16384
    assert first["max_output_tokens"] == EXPECTED_MAX_OUTPUT_TOKENS
    assert first["model"] == "gpt-6.2-sol"
    assert first["reasoning_effort"] == "medium"
    assert first["usd_estimate"] == pytest.approx(EXPECTED_USD)


def test_estimate_cli_prints_json_without_a_provider_key(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)

    assert main(["--estimate-only"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "estimate"
    assert payload["calls"] == EXPECTED_CALLS
    assert payload["input_tokens"] == EXPECTED_INPUT_TOKENS


def test_an_unpriced_model_fails_closed() -> None:
    with pytest.raises(ValueError, match="price table"):
        build_estimate(model="no-such-priced-model", environ={})


def test_the_recording_path_resolves_under_the_artifacts_slot() -> None:
    layout = load_layout(start=Path(__file__))
    path = extraction_recording_path(start=Path(__file__))
    assert path == layout.artifacts / "ground-truth" / "extraction-recording.json"
    assert path.is_relative_to(layout.artifacts)


class _FakeRealClient:
    deterministic = False

    def __init__(self, *, input_tokens: int = 10, output_tokens: int = 5) -> None:
        self._in = input_tokens
        self._out = output_tokens
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        self.calls += 1
        self.input_tokens += self._in
        self.output_tokens += self._out
        return "[]"


class _NoUsageClient:
    deterministic = False

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        self.calls += 1
        return '[{"name": "knowledge graph", "confidence": 0.9}]'


def _requests(count: int = 2) -> list[PromptRequest]:
    return [
        PromptRequest(
            paper_slug="cskg",
            chunk_position=index,
            chunk_fragment=f"sec:abstract#chars:{index}-{index + 1}",
            extractor_id="topic",
            system=None,
            prompt=f"prompt {index}",
        )
        for index in range(count)
    ]


def test_record_refuses_to_start_when_the_estimate_exceeds_max_usd(
    tmp_path: Path,
) -> None:
    class _ExplodingClient:
        deterministic = False

        def complete(self, prompt: str, *, system: str | None = None) -> str:
            raise AssertionError("provider must not be called")

    requests = extractor_requests(load_corpus())
    out = tmp_path / "capture.json"
    with pytest.raises(CompletionBudgetExceeded) as excinfo:
        run_recording(
            requests,
            real_client=_ExplodingClient(),
            out_path=out,
            max_usd=1.0,
            model="gpt-6.2-sol",
            reasoning_effort="medium",
            environ={},
        )
    assert excinfo.value.summary["refused"] is True
    assert excinfo.value.summary["estimate"]["calls"] == EXPECTED_CALLS
    assert not out.exists()


def test_record_writes_a_prompt_response_fixture_and_summary(tmp_path: Path) -> None:
    fake = _FakeRealClient(input_tokens=10, output_tokens=5)
    out = tmp_path / "capture.json"

    result = run_recording(
        _requests(2),
        real_client=fake,
        out_path=out,
        max_usd=1.0,
        model="gpt-6.2-sol",
        reasoning_effort="medium",
        git_sha="deadbeef",
        utc_time="2026-12-28T00:00:00Z",
        environ={},
    )

    assert result.path == out
    assert out.is_file()
    summary = result.summary
    assert summary["status"] == "recorded"
    assert summary["calls"] == 2
    assert summary["input_tokens"] == 20
    assert summary["output_tokens"] == 10
    assert summary["total_tokens"] == 30
    assert summary["actual_cost_usd"] == pytest.approx((20 * 2.0 + 10 * 10.0) / 1e6)
    assert summary["model"] == "gpt-6.2-sol"
    assert summary["reasoning_effort"] == "medium"
    assert summary["git_sha"] == "deadbeef"
    assert summary["utc_time"] == "2026-12-28T00:00:00Z"
    assert summary["responses"] == 2

    fixture = json.loads(out.read_text(encoding="utf-8"))
    assert len(fixture) == 2
    assert all(re.fullmatch(r"[0-9a-f]{32}", key) for key in fixture)
    assert all(value == "[]" for value in fixture.values())
    text = out.read_text(encoding="utf-8").lower()
    for forbidden in ("authorization", "bearer", "api_key", "sk-"):
        assert forbidden not in text

    replay = replay_client_from_file(out)
    assert replay.complete("prompt 0") == "[]"
    with pytest.raises(ReplayMiss):
        replay.complete("unrecorded prompt")


def test_record_stops_when_measured_spend_passes_max_usd(tmp_path: Path) -> None:
    class _ExpensiveClient:
        deterministic = False

        def __init__(self) -> None:
            self.calls = 0
            self.input_tokens = 0
            self.output_tokens = 0

        def complete(self, prompt: str, *, system: str | None = None) -> str:
            self.calls += 1
            self.input_tokens += 100_000
            self.output_tokens += 100_000
            return "[]"

    fake = _ExpensiveClient()
    out = tmp_path / "capture.json"
    with pytest.raises(CompletionBudgetExceeded) as excinfo:
        run_recording(
            _requests(2),
            real_client=fake,
            out_path=out,
            max_usd=1.0,
            model="gpt-6.2-sol",
            reasoning_effort="medium",
            environ={},
        )
    assert excinfo.value.summary["aborted"] == "budget"
    assert fake.calls == 1, "recording kept calling after crossing the cap"
    assert not out.exists(), "a partial fixture must not be written"


def test_record_meters_usage_even_when_the_client_reports_none(tmp_path: Path) -> None:
    fake = _NoUsageClient()
    out = tmp_path / "capture.json"
    result = run_recording(
        _requests(1),
        real_client=fake,
        out_path=out,
        max_usd=1.0,
        model="gpt-6.2-sol",
        reasoning_effort="medium",
        environ={},
    )
    assert result.summary["calls"] == 1
    assert result.summary["input_tokens"] > 0
    assert result.summary["output_tokens"] > 0
    assert out.is_file()


def test_live_client_bounds_output_and_reports_provider_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentic_kg.migration.live import LiveOpenAICompletionClient

    captured: dict[str, object] = {}

    class _Completions:
        async def create(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return types.SimpleNamespace(
                choices=[
                    types.SimpleNamespace(
                        message=types.SimpleNamespace(content="[]")
                    )
                ],
                usage=types.SimpleNamespace(
                    prompt_tokens=12, completion_tokens=7, total_tokens=19
                ),
            )

    class _AsyncOpenAI:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            self.chat = types.SimpleNamespace(completions=_Completions())

        async def close(self) -> None:
            return None

    fake_openai = types.ModuleType("openai")
    fake_openai.AsyncOpenAI = _AsyncOpenAI  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openai", fake_openai)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "medium")
    monkeypatch.delenv("LLM_MAX_OUTPUT_TOKENS", raising=False)

    client = LiveOpenAICompletionClient()
    assert client.complete("hello", system="sys") == "[]"
    assert captured["model"] == "gpt-6.2-sol"
    assert captured["reasoning_effort"] == "medium"
    assert captured["max_completion_tokens"] == 16384
    assert "temperature" not in captured
    assert client.calls == 1
    assert client.input_tokens == 12
    assert client.output_tokens == 7
