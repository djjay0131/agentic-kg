"""Estimate and record the live-model extraction over the committed corpus.

The retrieval baseline's graph arm replays ``importer_replay_client``, whose
responses are derived from the legacy importer's committed output — not from a
model.  This module is the missing half of that story: it sends the *same*
prompts (same section chunker, same configured extractors, same order) to the
configured model and captures ``(prompt, system) -> response`` into a fixture
that :func:`agentic_kg.migration.ingestion.replay.replay_client_from_file` can
replay forever.

Two modes share one prompt enumeration:

``estimate`` (the default)
    Counts the calls and tokens for the whole corpus and prices them with the
    reviewed table under ``config/``.  No provider client is constructed and no
    credential is read; this mode is deterministic and runs on the test path.

``record``
    Refuses to start if the worst-case estimate exceeds ``--max-usd``, then
    sends each prompt through ``recording_client(<real client>)``, stops as soon
    as measured spend passes the cap, writes the fixture with
    ``save_recording`` and a run summary (calls, tokens, cost, model, effort,
    git SHA, UTC time).  It never writes a partial fixture: a missing prompt is
    a hard ``ReplayMiss`` on replay, so aborting is safer than committing an
    incomplete capture.

The real client is injected; :class:`LiveOpenAICompletionClient` (in
``agentic_kg.migration.live``) is the production adapter and reports provider
usage so the spend cap is measured rather than guessed.  A client that does not
expose cumulative ``input_tokens``/``output_tokens`` falls back to the repo's
heuristic token estimator.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentic_kg.agents.experiment_tiers import estimate_cost, price_table
from agentic_kg.extraction.llm_client import estimate_tokens
from agentic_kg.llm_config import (
    resolve_llm_model,
    resolve_max_output_tokens,
    resolve_reasoning_effort,
)
from agentic_kg.migration.ingestion._contracts import ExtractorConfig
from agentic_kg.migration.ingestion.corpus import CorpusPaper, load_corpus
from agentic_kg.migration.ingestion.replay import (
    PromptRequest,
    iter_requests,
    recording_client,
    save_recording,
)

MODEL_PROVIDER = "openai"
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_MAX_USD = 10.0

#: Fixture path relative to the declared ``Artifacts directory`` slot.
RECORDING_RELATIVE_PATH = Path("ground-truth") / "extraction-recording.json"


def extraction_recording_path(start: Path | str | None = None) -> Path:
    """The committed-recording slot, resolved from the governance delta."""
    from agentic_kg.paths import load_layout

    return load_layout(start=start).artifacts / RECORDING_RELATIVE_PATH


def _model_prices(model: str, environ: Mapping[str, str] | None) -> dict[str, float]:
    prices = price_table(environ).get(model)
    if prices is None:
        raise ValueError(
            f"model {model!r} has no entry in the price table under config/ "
            "(or EXPERIMENT_MODEL_PRICES); cannot estimate or meter spend"
        )
    return prices


def extractor_requests(
    papers: Sequence[CorpusPaper],
    *,
    extractors: Sequence[ExtractorConfig] | None = None,
) -> list[PromptRequest]:
    """Every prompt the recording would send, in the order it would send it."""
    return list(iter_requests(papers, extractors=extractors))


def _estimate_from_requests(
    requests: Sequence[PromptRequest],
    *,
    model: str,
    reasoning_effort: str,
    max_output_tokens: int | None,
    papers: int,
    environ: Mapping[str, str] | None,
) -> dict[str, Any]:
    output_budget = resolve_max_output_tokens(max_output_tokens, env=environ)
    calls = len(requests)
    input_tokens = sum(
        estimate_tokens(request.prompt, request.system, 0) for request in requests
    )
    max_output_tokens_total = calls * output_budget
    prices = _model_prices(model, environ)
    usd = estimate_cost(
        model,
        input_tokens,
        max_output_tokens_total,
        environ=environ,
    )
    return {
        "mode": "estimate",
        "model": model,
        "reasoning_effort": reasoning_effort,
        "papers": papers,
        "calls": calls,
        "input_tokens": input_tokens,
        "max_output_tokens_per_call": output_budget,
        "max_output_tokens": max_output_tokens_total,
        "usd_estimate": usd,
        "price_per_million_input": prices.get("input", 0.0),
        "price_per_million_output": prices.get("output", 0.0),
        "assumption": (
            "worst case: every call consumes its full max_output_tokens budget"
        ),
    }


def build_estimate(
    papers: Sequence[CorpusPaper] | None = None,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    max_output_tokens: int | None = None,
    extractors: Sequence[ExtractorConfig] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The deterministic, offline cost estimate for one full recording run."""
    resolved_model = resolve_llm_model(MODEL_PROVIDER, explicit=model, env=environ)
    resolved_effort = resolve_reasoning_effort(reasoning_effort, env=environ)
    corpus = tuple(load_corpus()) if papers is None else tuple(papers)
    requests = extractor_requests(corpus, extractors=extractors)
    return _estimate_from_requests(
        requests,
        model=resolved_model,
        reasoning_effort=resolved_effort,
        max_output_tokens=max_output_tokens,
        papers=len(corpus),
        environ=environ,
    )


class CompletionBudgetExceeded(RuntimeError):
    """Measured spend passed ``--max-usd``; the recording must stop."""

    def __init__(self, message: str, *, summary: dict[str, Any]) -> None:
        super().__init__(message)
        self.summary = summary


class MeteredCompletionClient:
    """Wrap a real completion client and meter provider-reported usage.

    The inner client may expose cumulative ``input_tokens`` and
    ``output_tokens`` (``LiveOpenAICompletionClient`` does).  When it does not,
    the delta is estimated from the prompt and response text with the repo's
    heuristic estimator, so the cap is always enforced against *some* number
    rather than silently bypassed.
    """

    def __init__(
        self,
        inner: Any,
        *,
        model: str,
        max_usd: float,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if max_usd <= 0:
            raise ValueError("max_usd must be positive")
        _model_prices(model, environ)
        self._inner = inner
        self._model = model
        self._max_usd = max_usd
        self._environ = environ
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.usd = 0.0

    @property
    def deterministic(self) -> bool:
        return bool(getattr(self._inner, "deterministic", False))

    def _inner_usage(self) -> tuple[int, int]:
        return (
            int(getattr(self._inner, "input_tokens", 0) or 0),
            int(getattr(self._inner, "output_tokens", 0) or 0),
        )

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        if self.usd > self._max_usd:
            raise CompletionBudgetExceeded(
                f"measured spend ${self.usd:.4f} already exceeds max_usd ${self._max_usd:.2f}",
                summary=self.summary(),
            )
        before_in, before_out = self._inner_usage()
        response = self._inner.complete(prompt, system=system)
        after_in, after_out = self._inner_usage()
        delta_in = after_in - before_in
        delta_out = after_out - before_out
        if delta_in <= 0 and delta_out <= 0:
            delta_in = estimate_tokens(prompt, system, 0)
            delta_out = estimate_tokens(response, None, 0)
        self.calls += 1
        self.input_tokens += max(0, delta_in)
        self.output_tokens += max(0, delta_out)
        self.usd = estimate_cost(
            self._model,
            self.input_tokens,
            self.output_tokens,
            environ=self._environ,
        )
        return response

    def summary(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "actual_cost_usd": self.usd,
            "max_usd": self._max_usd,
        }


@dataclass(frozen=True)
class RecordingResult:
    """The saved fixture path plus the measured run summary."""

    path: Path
    summary: dict[str, Any]


def _git_sha() -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return completed.stdout.strip() or "unknown"


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_recording(
    requests: Sequence[PromptRequest],
    *,
    real_client: Any,
    out_path: Path | str,
    max_usd: float,
    model: str | None = None,
    reasoning_effort: str | None = None,
    max_output_tokens: int | None = None,
    papers: int | None = None,
    git_sha: str | None = None,
    utc_time: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> RecordingResult:
    """Send every prompt through ``recording_client(real_client)`` and save it."""
    resolved_model = resolve_llm_model(MODEL_PROVIDER, explicit=model, env=environ)
    resolved_effort = resolve_reasoning_effort(reasoning_effort, env=environ)
    # Fail closed on an unpriced model before spending anything.
    _model_prices(resolved_model, environ)

    paper_count = (
        papers if papers is not None else len({r.paper_slug for r in requests})
    )
    estimate = _estimate_from_requests(
        requests,
        model=resolved_model,
        reasoning_effort=resolved_effort,
        max_output_tokens=max_output_tokens,
        papers=paper_count,
        environ=environ,
    )
    if estimate["usd_estimate"] > max_usd:
        raise CompletionBudgetExceeded(
            (
                f"worst-case estimate ${estimate['usd_estimate']:.2f} exceeds "
                f"max_usd ${max_usd:.2f}; refusing to call the provider"
            ),
            summary={"mode": "record", "refused": True, "estimate": estimate},
        )

    metered = MeteredCompletionClient(
        real_client, model=resolved_model, max_usd=max_usd, environ=environ
    )
    recording = recording_client(metered)
    total = len(requests)
    for position, request in enumerate(requests, start=1):
        recording.complete(request.prompt, system=request.system)
        if metered.usd > max_usd:
            raise CompletionBudgetExceeded(
                (
                    f"measured spend ${metered.usd:.4f} exceeded max_usd "
                    f"${max_usd:.2f} after {position}/{total} calls; no partial "
                    "fixture was written"
                ),
                summary={
                    "mode": "record",
                    "aborted": "budget",
                    "requested_calls": total,
                    **metered.summary(),
                },
            )

    destination = save_recording(recording, out_path)
    summary: dict[str, Any] = {
        "mode": "record",
        "status": "recorded",
        "model": resolved_model,
        "reasoning_effort": resolved_effort,
        "papers": paper_count,
        "calls": metered.calls,
        "requested_calls": total,
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "total_tokens": metered.input_tokens + metered.output_tokens,
        "actual_cost_usd": metered.usd,
        "max_usd": max_usd,
        "git_sha": git_sha if git_sha is not None else _git_sha(),
        "utc_time": utc_time if utc_time is not None else _utc_now(),
        "recording_file": Path(destination).name,
        "responses": len(recording.responses),
    }
    return RecordingResult(path=Path(destination), summary=summary)


def default_real_client() -> Any:
    """The production completion client for a recording run."""
    from agentic_kg.migration.live import LiveOpenAICompletionClient

    return LiveOpenAICompletionClient()


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agentic_kg.migration.ingestion.recording",
        description=__doc__,
    )
    parser.add_argument(
        "--mode",
        choices=("estimate", "record"),
        default="estimate",
        help="estimate (offline, default) or record (calls the provider)",
    )
    parser.add_argument(
        "--estimate-only",
        action="store_true",
        help="alias that forces estimate mode; reads no credential",
    )
    parser.add_argument(
        "--max-usd",
        type=float,
        default=DEFAULT_MAX_USD,
        help=f"maximum USD to spend in record mode (default {DEFAULT_MAX_USD})",
    )
    parser.add_argument("--out", help="recording fixture destination (record mode)")
    parser.add_argument(
        "--summary-out",
        help="optional path for the JSON run summary (estimate or record)",
    )
    parser.add_argument("--model", help="override the resolved model id")
    parser.add_argument("--reasoning-effort", help="override the resolved effort")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    mode = "estimate" if args.estimate_only else args.mode
    try:
        if args.max_usd <= 0:
            raise ValueError("--max-usd must be positive")
        if mode == "estimate":
            payload = build_estimate(
                model=args.model, reasoning_effort=args.reasoning_effort
            )
            if args.summary_out:
                _write_json(Path(args.summary_out), payload)
            print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
            return 0
        if not args.out:
            raise ValueError("--out is required in record mode")
        papers = load_corpus()
        requests = extractor_requests(papers)
        resolved_model = resolve_llm_model(MODEL_PROVIDER, explicit=args.model)
        resolved_effort = resolve_reasoning_effort(args.reasoning_effort)
        result = run_recording(
            requests,
            real_client=default_real_client(),
            out_path=args.out,
            max_usd=args.max_usd,
            model=resolved_model,
            reasoning_effort=resolved_effort,
            papers=len(papers),
        )
    except CompletionBudgetExceeded as exc:
        if args.summary_out:
            _write_json(Path(args.summary_out), exc.summary)
        print(f"error: {exc}", file=sys.stderr)
        print(json.dumps(exc.summary, indent=2, sort_keys=True), file=sys.stderr)
        return 3
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.summary_out:
        _write_json(Path(args.summary_out), result.summary)
    print(json.dumps(result.summary, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())


__all__ = [
    "DEFAULT_MAX_USD",
    "DEFAULT_MODEL",
    "MODEL_PROVIDER",
    "RECORDING_RELATIVE_PATH",
    "CompletionBudgetExceeded",
    "MeteredCompletionClient",
    "RecordingResult",
    "build_estimate",
    "default_real_client",
    "extraction_recording_path",
    "extractor_requests",
    "main",
    "run_recording",
]
