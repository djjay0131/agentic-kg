"""True in-process end-to-end test of the compiled production graph.

The staging failures after #161/#163/#164 were invisible to CI because the
existing tests mocked the agents (and sometimes the runner) instead of walking
the real graph. This test does the opposite:

* the real ``WorkflowRunner`` compiles the real ``build_workflow`` graph;
* the real Ranking/Continuation/Evaluation/Synthesis agents run;
* the real ``OpenAIClient`` + instructor wrapper is used, with only the HTTP
  transport faked to return schema-valid JSON per call site;
* a fake ``GraphPort`` supplies 20 candidates and a fake sandbox returns a
  metric line;
* checkpoints go through ``DurableCheckpointSaver(InMemoryCheckpointStore)``,
  so a second runner over the same store is a process restart.

It walks the success path to synthesis, checks the gate agreement records
(ADR-0013) each human decision writes, and walks a rejection to a clean end.
No Docker, no network, no real model call.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from agentic_kg.agents import experiment_io
from agentic_kg.agents.autonomy import parse_policy
from agentic_kg.agents.checkpoint_store import (
    DurableCheckpointSaver,
    InMemoryCheckpointStore,
)
from agentic_kg.agents.config import AgentConfig, SandboxConfig
from agentic_kg.agents.dispatch import CloudRunJobDispatcher, DispatchOutcome
from agentic_kg.agents.experiment_broker import BrokerService, FakeProvider
from agentic_kg.agents.gate_agreement import build_recommendation
from agentic_kg.agents.graph_port import (
    SOURCE_LEGACY,
    DatasetInfo,
    GraphProblem,
    MetricInfo,
    ProblemContext,
)
from agentic_kg.agents.provenance import InMemoryAgentOutputStore
from agentic_kg.agents.runner import WorkflowRunner
from agentic_kg.agents.sandbox import CloudRunJobClient, SandboxResult
from agentic_kg.agents.schemas import (
    CheckpointDecision,
    CheckpointType,
    WorkflowStatus,
)
from agentic_kg.extraction.llm_client import LLMConfig, LLMProvider, OpenAIClient
from agentic_kg.knowledge_graph.models.research_cycle import (
    CycleBudget,
    CycleWorkflow,
    ResearchCycle,
)
from agentic_kg.pipeline.cycle import (
    ResearchCycleService,
    WorkflowRunnerAdapter,
    derive_pending_gate,
)
from openai import AsyncOpenAI

NOW = "2026-11-27T23:30:00Z"


def _ranking_ids(prompt: str) -> list[str]:
    return re.findall(r"\(ID: ([^)]+)\)", prompt)


class _FakeOpenAI:
    """An HTTP transport that answers each structured call by schema name."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        #: Raise one ``httpx.ReadTimeout`` for this response model's first call.
        self.timeout_on_first: str | None = None
        self._timed_out = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        prompt = body["messages"][-1]["content"]
        self.calls.append(name)
        if name == self.timeout_on_first and not self._timed_out:
            self._timed_out = True
            raise httpx.ReadTimeout("Request timed out")
        content = self._content(name, prompt)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-e2e",
                "object": "chat.completion",
                "created": 1,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "total_tokens": 150,
                },
            },
        )

    def _content(self, name: str, prompt: str) -> str:
        if name == "RankingBatchResult":
            ids = _ranking_ids(prompt)
            assert ids, "ranking batch asked for no ids"
            scores = [
                {
                    "problem_id": problem_id,
                    "score": round(0.95 - index * 0.01, 4),
                    "rationale": "Tractable with available data. " * 8,
                    "invented_extra_field": {"note": "the model added this"},
                }
                for index, problem_id in enumerate(ids)
            ]
            # A plausible invented id must be ignored, not ranked.
            scores.append(
                {
                    "problem_id": "ghost-ranking-id",
                    "score": 1.0,
                    "rationale": "A perfect score for a problem that does not exist.",
                }
            )
            return json.dumps({"scores": scores})
        if name == "ContinuationProposal":
            return json.dumps(
                {
                    # The model invents its own slug. It must be rebound to the
                    # selected problem rather than used as a graph key.
                    "problem_id": "llm-hallucination-knowledge-graphs",
                    "title": "Scale the baseline approach",
                    "methodology": (
                        "Extend the baseline with a deterministic scheduling layer "
                        "and measure the effect on throughput. " * 12
                    ),
                    "expected_outcome": "A measurable throughput improvement.",
                    "required_resources": ["one GPU"],
                    "experimental_steps": [
                        {
                            "step_number": 1,
                            "description": "Build the scheduling layer.",
                            "expected_output": "A runnable prototype.",
                            "tools_or_methods": ["python"],
                        }
                    ],
                    "metrics_to_evaluate": ["accuracy"],
                    "confidence": 0.9,
                    "rationale": "The baseline leaves headroom. " * 6,
                    "invented_extra_field": [1, 2, 3],
                }
            )
        if name == "GeneratedCode":
            return json.dumps(
                {
                    "code": "print('{\"metrics\": {\"accuracy\": 0.9}}')\n",
                    "plan": "1. run the baseline\n2. report accuracy",
                    "explanation": "Plausible but unused extra output. " * 10,
                }
            )
        if name == "SynthesisReport":
            return json.dumps(
                {
                    "summary": (
                        "The continuation improved the metric end to end and "
                        "suggests a follow-up scheduling study. " * 10
                    ),
                    "new_problems": ["How does the scheduler behave under load?"],
                    # Invented endpoints must be dropped, never written.
                    "new_relations": [
                        {
                            "source_id": "ghost-source-id",
                            "target_id": "ghost-target-id",
                            "type": "EXTENDS",
                        }
                    ],
                    "recommendations": ["Run the follow-up at larger scale."],
                    "source_problem_id": "ghost-source-id",
                    "invented_extra_field": {"note": "the model added this"},
                }
            )
        raise AssertionError(f"unexpected response model {name!r}")


class _FakeGraphPort:
    """20 candidates and a context rich enough for a promising evaluation."""

    source = SOURCE_LEGACY

    def __init__(self, count: int = 20) -> None:
        self._candidates = [
            GraphProblem(
                problem_id=f"p{index}",
                statement=f"Research problem {index}",
                status="open",
                confidence=0.8,
            )
            for index in range(count)
        ]

    def list_candidates(self, *, topic_filter, status_filter, max_problems):
        return list(self._candidates[:max_problems])

    def load_context(self, problem_id: str) -> ProblemContext:
        if problem_id not in {c.problem_id for c in self._candidates}:
            raise KeyError(f"Problem not found: {problem_id}")
        return ProblemContext(
            problem_id=problem_id,
            statement=f"Research problem {problem_id}",
            topic="ml",
            constraints=["must run on one GPU"],
            datasets=[DatasetInfo(name="dataset", available=True)],
            baselines=["accuracy 0.5"],
            metrics=[MetricInfo(name="accuracy", baseline_value=0.5)],
        )


class _FakeSandbox:
    def execute(self, code: str, **_: Any) -> SandboxResult:
        return SandboxResult(
            success=True,
            stdout='{"metrics": {"accuracy": 0.9}}',
            stderr="",
            exit_code=0,
            backend="fake",
            experiment_id="exp-e2e",
        )


_BROKER_SECRET = "e2e-broker-secret"
_CHAT_MODEL = "gpt-6.2-sol"
_EMBED_MODEL = "text-embedding-3-small"
_REPO_ROOT = Path(__file__).resolve().parents[4]
_DATASETS_DIR = _REPO_ROOT / "config" / "datasets"
_DATASETS_MANIFEST = _REPO_ROOT / "config" / "experiment_datasets.json"


def _broker_service() -> BrokerService:
    """The real broker code with a deterministic provider behind it."""
    return BrokerService(
        secret=_BROKER_SECRET,
        provider=FakeProvider(reply="ok", input_tokens=12, output_tokens=3),
        caller_allowlist={"agentic-kg-experiment-staging@example.test"},
    )


#: One ledger for the whole module so a sandbox that calls the broker and the
#: worker that reads usage share the same run. Run ids are unique per test.
_BROKER = _broker_service()


class _DirectBrokerClient:
    """Worker-side usage reader that calls the real service in-process."""

    def __init__(self, service: BrokerService) -> None:
        self.service = service

    def usage(self, run_token: str) -> dict:
        return self.service.usage(run_token, caller="agentic-kg-experiment-staging@example.test")


class _BrokerSandbox:
    """Simulates a generated Tier 1 script calling the real broker.

    The script does not get a provider key: it uses the run token from the
    experiment config and the real ``BrokerService`` meters and records the
    call. This is what makes the e2e a real Tier 1 walk rather than a mocked
    one.
    """

    def __init__(self, service: BrokerService) -> None:
        self.service = service
        self.calls = 0

    def execute(self, code: str, *, experiment: dict | None = None, **_: Any):
        self.calls += 1
        token = str((experiment or {}).get("run_token") or "")
        if token:
            self.service.chat(
                token,
                model=_CHAT_MODEL,
                messages=[{"role": "user", "content": "score the simulation"}],
                max_tokens=16,
                caller="agentic-kg-experiment-staging@example.test",
            )
        return SandboxResult(
            success=True,
            stdout=json.dumps(
                {
                    "metrics": {"accuracy": 0.9},
                    "verdict": "promising",
                    "artifacts": {
                        "models_used": [_CHAT_MODEL] if token else [],
                    },
                }
            ),
            stderr="",
            exit_code=0,
            backend="fake-broker",
            experiment_id="exp-e2e",
        )


class _Tier2Sandbox:
    """A Tier 2 script: load a curated fixture, call the broker, report both."""

    def __init__(self, service: BrokerService) -> None:
        self.service = service

    def execute(self, code: str, *, experiment: dict | None = None, **_: Any):
        experiment = experiment or {}
        token = str(experiment.get("run_token") or "")
        datasets_dir = str(experiment.get("datasets_dir") or _DATASETS_DIR)
        manifest = str(experiment.get("datasets_manifest") or _DATASETS_MANIFEST)
        import os

        previous = {
            key: os.environ.get(key)
            for key in ("EXPERIMENT_DATASETS_DIR", "EXPERIMENT_DATASETS_MANIFEST")
        }
        try:
            if datasets_dir and manifest:
                os.environ["EXPERIMENT_DATASETS_DIR"] = datasets_dir
                os.environ["EXPERIMENT_DATASETS_MANIFEST"] = manifest
            dataset = experiment_io.datasets.load("factoid_qa_tiny")
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        if token:
            self.service.chat(
                token,
                model=_CHAT_MODEL,
                messages=[
                    {"role": "user", "content": f"answer using {len(dataset)} facts"}
                ],
                max_tokens=16,
                caller="agentic-kg-experiment-staging@example.test",
            )
        return SandboxResult(
            success=True,
            stdout=json.dumps(
                {
                    "metrics": {"accuracy": 0.8},
                    "verdict": "promising",
                    "artifacts": {
                        "models_used": [_CHAT_MODEL],
                        "datasets_used": ["factoid_qa_tiny"],
                    },
                }
            ),
            stderr="",
            exit_code=0,
            backend="fake-broker-tier2",
            experiment_id="exp-tier2",
        )


def _e2e_agent_config() -> AgentConfig:
    sandbox = SandboxConfig()
    sandbox.default_tier = 1
    sandbox.broker_url = "http://broker.test"
    sandbox.broker_token_secret = _BROKER_SECRET
    sandbox.allowed_models = [_CHAT_MODEL, _EMBED_MODEL]
    sandbox.datasets_dir = str(_DATASETS_DIR)
    sandbox.datasets_manifest = str(_DATASETS_MANIFEST)
    return AgentConfig(graph_source=SOURCE_LEGACY, sandbox=sandbox)


class _FakeRepo:
    """Only the writes the legacy SynthesisAgent performs."""

    def __init__(self) -> None:
        self.created: list[Any] = []
        self.status_updates: list[tuple[str, Any]] = []

    def get_problem(self, problem_id: str):
        from types import SimpleNamespace

        if not problem_id.startswith("p"):
            raise KeyError(f"Problem not found: {problem_id}")
        return SimpleNamespace(id=problem_id, evidence=None)

    def create_problem(self, problem: Any) -> Any:
        self.created.append(problem)
        return problem

    def create_derived_from(self, *args: Any, **kwargs: Any) -> None:
        return None

    def set_problem_status(self, problem_id: str, status: Any) -> None:
        self.status_updates.append((problem_id, status))


class _FakeCycleRepository:
    def __init__(self, cycles: list[ResearchCycle]) -> None:
        self.cycles = {cycle.cycle_id: cycle.model_copy(deep=True) for cycle in cycles}

    def save(self, cycle: ResearchCycle) -> ResearchCycle:
        self.cycles[cycle.cycle_id] = cycle.model_copy(deep=True)
        return cycle

    def get(self, cycle_id: str) -> ResearchCycle:
        from agentic_kg.knowledge_graph.research_cycles import (
            ResearchCycleNotFoundError,
        )

        if cycle_id not in self.cycles:
            raise ResearchCycleNotFoundError(cycle_id)
        return self.cycles[cycle_id].model_copy(deep=True)

    def list(self, limit: int = 50) -> list[ResearchCycle]:
        return [cycle.model_copy(deep=True) for cycle in self.cycles.values()][:limit]

    def find_status(self, statuses: tuple[str, ...]) -> list[ResearchCycle]:
        return [
            cycle.model_copy(deep=True)
            for cycle in self.cycles.values()
            if cycle.status in statuses
        ]

    def list_pending_gates(self, limit: int = 50) -> list[ResearchCycle]:
        return [
            cycle.model_copy(deep=True)
            for cycle in self.cycles.values()
            if cycle.status == "awaiting_gate" and cycle.pending_gates()
        ][:limit]


def _cycle_for(run_id: str, state: dict) -> ResearchCycle:
    workflow_state, gate = derive_pending_gate(state)
    assert gate == CheckpointType.SELECT_PROBLEM.value
    ranked = state.get("ranked_problems") or []
    recommendation = build_recommendation(gate, state, produced_at=NOW)
    return ResearchCycle(
        cycle_id="cycle-e2e",
        namespace="canon",
        started_at=NOW,
        status="awaiting_gate",
        trigger="manual",
        policy_version="1",
        selected_problems=[item["problem_id"] for item in ranked[:1]],
        budget=CycleBudget(max_experiments=5),
        workflow_runs=[
            CycleWorkflow(
                workflow_run_id=run_id,
                problem_id=str((ranked[0] if ranked else {}).get("problem_id", "")),
                problem_statement=str(state.get("selected_problem_statement") or ""),
                state=workflow_state,
                current_step=str(state.get("current_step") or ""),
                pending_gate=gate,
                pending_recommendation=recommendation,
                started_at=NOW,
                updated_at=NOW,
            )
        ],
    )


def _policy():
    return parse_policy(
        {
            "version": "1",
            "gates": {
                "select_problem": {"mode": "human"},
                "approve_proposal": {"mode": "human"},
                "review_evaluation": {"mode": "human"},
            },
        }
    )


def _build_llm(handler: _FakeOpenAI) -> tuple[OpenAIClient, httpx.AsyncClient]:
    client = OpenAIClient(
        LLMConfig(
            provider=LLMProvider.OPENAI,
            model="gpt-6.2-sol",
            api_key="test-key",
            reasoning_effort="medium",
        )
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client._client = AsyncOpenAI(api_key="test-key", http_client=http_client)
    return client, http_client


def _build_runner(
    llm: OpenAIClient,
    store: InMemoryCheckpointStore,
    *,
    outputs: InMemoryAgentOutputStore,
    repo: _FakeRepo,
    sandbox: Any | None = None,
    dispatcher: Any | None = None,
    service: BrokerService | None = None,
) -> WorkflowRunner:
    service = service or _BROKER
    return WorkflowRunner(
        llm_client=llm,
        repository=repo,
        checkpointer=DurableCheckpointSaver(store),
        config=_e2e_agent_config(),
        graph_port=_FakeGraphPort(),
        sandbox=sandbox if sandbox is not None else _BrokerSandbox(service),
        output_store=outputs,
        dispatcher=dispatcher,
        broker_client=_DirectBrokerClient(service),
    )


class _RecordingDispatcher:
    """Records a dispatch and leaves the work for the test to drive."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail

    def dispatch(self, run_id: str, *, phase: str) -> bool:
        self.calls.append((run_id, phase))
        if self.fail:
            raise RuntimeError(
                "403 run.jobs.runWithOverrides; needs "
                "roles/run.jobsExecutorWithOverrides"
            )
        return True


class _FailedSandbox:
    def __init__(self, mode: str) -> None:
        self.mode = mode

    def execute(self, code: str, **_: Any) -> SandboxResult:
        if self.mode == "unavailable":
            raise RuntimeError("EXPERIMENT_GCS_BUCKET is required")
        if self.mode == "timeout":
            return SandboxResult(
                success=False,
                stdout="",
                stderr="execution exceeded 300s",
                exit_code=-1,
                timed_out=True,
                backend="cloudrun_job",
            )
        return SandboxResult(
            success=False,
            stdout="",
            stderr="Traceback: ZeroDivisionError",
            exit_code=1,
            backend="cloudrun_job",
        )


@pytest.fixture
def e2e(monkeypatch):
    monkeypatch.setenv("LLM_RANKING_BATCH_SIZE", "8")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    store = InMemoryCheckpointStore()
    handler = _FakeOpenAI()
    llm, http_client = _build_llm(handler)
    outputs = InMemoryAgentOutputStore()
    repo = _FakeRepo()
    runner = _build_runner(llm, store, outputs=outputs, repo=repo)
    try:
        yield {
            "store": store,
            "handler": handler,
            "llm": llm,
            "outputs": outputs,
            "repo": repo,
            "runner": runner,
        }
    finally:
        import asyncio

        try:
            asyncio.run(http_client.aclose())
        except RuntimeError:  # a test loop is still active; mock transport is inert
            pass


def _assert_recommendation_written(cycle: ResearchCycle, gate: str) -> None:
    workflow = cycle.workflow_runs[0]
    decision = next(d for d in workflow.gate_decisions if d.gate == gate)
    assert decision.agent_recommendation is not None, gate
    assert decision.human_decision == decision.decision
    assert decision.agreed is True, gate
    assert decision.decided_by == "alice"


@pytest.mark.asyncio
async def test_compiled_graph_walks_to_synthesis_across_a_restart(e2e):
    store = e2e["store"]
    runner = e2e["runner"]
    outputs = e2e["outputs"]

    run_id = await runner.start_workflow(max_problems=20)
    state = await runner.get_state(run_id)

    # --- stop 1: select_problem -------------------------------------------
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value
    assert len(state["ranked_problems"]) == 20
    assert e2e["handler"].calls.count("RankingBatchResult") == 3
    # The invented ranking id was offered a perfect score and still ignored.
    assert "ghost-ranking-id" not in {
        ranked["problem_id"] for ranked in state["ranked_problems"]
    }
    for ranked in state["ranked_problems"]:
        assert ranked["output_id"]
        assert ranked["provenance"]["abstained"] is True
    assert outputs.list_for_run(run_id)  # every ranked problem recorded one

    # A fresh runner over the same store is a process restart.
    restarted = _build_runner(
        e2e["llm"], store, outputs=outputs, repo=e2e["repo"]
    )
    listed = {item["run_id"]: item for item in restarted.list_workflows()}
    assert run_id in listed
    assert listed[run_id]["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert listed[run_id]["current_step"] == CheckpointType.SELECT_PROBLEM.value

    cycles = _FakeCycleRepository([_cycle_for(run_id, state)])
    service = ResearchCycleService(
        cycles,
        WorkflowRunnerAdapter(restarted),
        policy=_policy(),
    )
    cycle = service.get("cycle-e2e")
    assert cycle.workflow_runs[0].pending_recommendation is not None

    cycle = await service.decide_gate(
        "cycle-e2e",
        run_id,
        gate=CheckpointType.SELECT_PROBLEM.value,
        decision="approve",
        user_id="alice",
        note="go",
        now=datetime(2026, 11, 27, 23, 31, tzinfo=timezone.utc),
    )
    _assert_recommendation_written(cycle, CheckpointType.SELECT_PROBLEM.value)

    # --- stop 2: approve_proposal -----------------------------------------
    state = await restarted.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value
    assert state["selected_problem_id"] == "p0"
    # The model wrote its own slug; the stored proposal must use the selected id.
    assert state["proposal"]["problem_id"] == "p0"
    assert state["proposal"]["provenance"]["abstained"] is True
    assert state["proposal"]["output_id"]

    # A third process resumes the approval.
    restarted_again = _build_runner(
        e2e["llm"], store, outputs=outputs, repo=e2e["repo"]
    )
    service = ResearchCycleService(
        cycles, WorkflowRunnerAdapter(restarted_again), policy=_policy()
    )
    cycle = await service.decide_gate(
        "cycle-e2e",
        run_id,
        gate=CheckpointType.APPROVE_PROPOSAL.value,
        decision="approve",
        user_id="alice",
        note="approved",
        now=datetime(2026, 11, 27, 23, 32, tzinfo=timezone.utc),
    )
    _assert_recommendation_written(cycle, CheckpointType.APPROVE_PROPOSAL.value)

    # --- stop 3: review_evaluation ----------------------------------------
    state = await restarted_again.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    assert state["evaluation_result"]["verdict"] == "promising"
    assert state["evaluation_result"]["proposal_id"] == "p0"
    assert state["evaluation_result"]["provenance"]["abstained"] is True
    assert state["evaluation_result"]["output_id"]

    service = ResearchCycleService(
        cycles, WorkflowRunnerAdapter(restarted_again), policy=_policy()
    )
    cycle = await service.decide_gate(
        "cycle-e2e",
        run_id,
        gate=CheckpointType.REVIEW_EVALUATION.value,
        decision="approve",
        user_id="alice",
        note="write it",
        now=datetime(2026, 11, 27, 23, 33, tzinfo=timezone.utc),
    )
    _assert_recommendation_written(cycle, CheckpointType.REVIEW_EVALUATION.value)

    # --- completed: synthesis --------------------------------------------
    state = await restarted_again.get_state(run_id)
    assert state["status"] == WorkflowStatus.COMPLETED.value
    assert state["current_step"] == "synthesis"
    assert state["synthesis_report"]["source_problem_id"] == "p0"
    assert state["synthesis_report"]["provenance"]["abstained"] is True
    assert state["synthesis_report"]["graph_updates"]
    assert e2e["repo"].created  # the legacy path wrote the new problem
    # The invented relation endpoints were dropped, not written as edges.
    assert "ghost" not in json.dumps(state["synthesis_report"])

    final_cycle = service.get("cycle-e2e")
    assert final_cycle.workflow_runs[0].state == "completed"
    assert [d.gate for d in final_cycle.workflow_runs[0].gate_decisions] == [
        "select_problem",
        "approve_proposal",
        "review_evaluation",
    ]


@pytest.mark.asyncio
async def test_rejection_ends_the_graph_cleanly_at_every_gate(e2e):
    store = e2e["store"]
    llm = e2e["llm"]
    outputs = e2e["outputs"]
    repo = e2e["repo"]

    for gate_index, gate in enumerate(
        (
            CheckpointType.SELECT_PROBLEM,
            CheckpointType.APPROVE_PROPOSAL,
            CheckpointType.REVIEW_EVALUATION,
        )
    ):
        runner = _build_runner(llm, store, outputs=outputs, repo=repo)
        run_id = await runner.start_workflow(max_problems=20)
        state = await runner.get_state(run_id)
        service = ResearchCycleService(
            _FakeCycleRepository([_cycle_for(run_id, state)]),
            WorkflowRunnerAdapter(runner),
            policy=_policy(),
        )

        for index in range(gate_index):
            pending = service.get("cycle-e2e").workflow_runs[0].pending_gate
            assert pending is not None
            await service.decide_gate(
                "cycle-e2e",
                run_id,
                gate=pending,
                decision="approve",
                user_id="alice",
                note="continue",
            )

        cycle = await service.decide_gate(
            "cycle-e2e",
            run_id,
            gate=gate.value,
            decision="reject",
            user_id="alice",
            note="not this one",
        )

        state = await runner.get_state(run_id)
        assert state["status"] == WorkflowStatus.REJECTED.value
        assert state["synthesis_report"] is None
        assert state["current_step"] == gate.value
        snapshot = await runner._graph.aget_state(
            {"configurable": {"thread_id": run_id}}
        )
        assert snapshot.next == ()

        workflow = cycle.workflow_runs[0]
        assert workflow.state == "rejected"
        decision = workflow.gate_decisions[-1]
        assert decision.gate == gate.value
        assert decision.decision == "reject"
        assert decision.agent_recommendation is not None
        assert decision.agreed is False


@pytest.mark.asyncio
async def test_async_start_and_resume_transition_through_running(e2e):
    """A dispatched step returns immediately, then the worker completes it."""
    store = e2e["store"]
    dispatcher = _RecordingDispatcher()
    runner = _build_runner(
        e2e["llm"],
        store,
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=dispatcher,
    )

    run_id, dispatched = await runner.start_workflow_async(
        max_problems=20, tag="e2e-post-deploy"
    )
    assert dispatched is True
    assert dispatcher.calls == [(run_id, "start")]
    listed = {item["run_id"]: item for item in runner.list_workflows()}
    assert listed[run_id]["tag"] == "e2e-post-deploy"
    # Ranking has not run yet: the request returned the created run.
    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.RUNNING.value
    assert state["current_step"] == "ranking"
    assert state.get("ranked_problems", []) == []
    assert e2e["handler"].calls == []

    # The Job is the worker; the test drives the same entry point.
    await runner.advance_workflow(run_id)
    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value

    # A gate decision is persisted and dispatched; the following agent runs
    # only when the worker advances.
    state, dispatched = await runner.submit_checkpoint(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )
    assert dispatched is True
    assert dispatcher.calls[-1] == (run_id, "resume")
    assert state["status"] == WorkflowStatus.RUNNING.value
    assert state["current_step"] == "continuation"
    # The checkpoint itself already carries the decision.
    assert (await runner.get_state(run_id))["selected_problem_id"] == "p0"

    await runner.advance_workflow(run_id)
    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value


@pytest.mark.asyncio
async def test_dispatch_failure_falls_back_in_request_without_regressing(e2e):
    """No IAM yet: the Job call fails, the historical path still reaches a gate."""
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_RecordingDispatcher(fail=True),
    )

    run_id, dispatched = await runner.start_workflow_async(max_problems=20)

    assert dispatched is False
    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value
    assert state["ranked_problems"]


@pytest.mark.asyncio
async def test_expired_background_lease_becomes_a_failed_run(e2e):
    """A killed worker cannot write its own failure; the lease says it is gone."""
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_RecordingDispatcher(),
    )
    run_id, _ = await runner.start_workflow_async(max_problems=20)

    # A lease only governs a worker that started and then went silent; record
    # the start so this simulates a killed worker, not a dispatch never picked
    # up (the dispatch watchdog owns that case).
    runner._workflows[run_id]["worker_started_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=200)
    ).isoformat()
    runner._workflows[run_id]["lease_until"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()
    runner._persist_metadata(run_id)

    expired = await runner.expire_stale_leases()

    assert expired == [run_id]
    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.FAILED.value
    assert "lease expired" in state["errors"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["non_zero", "timeout", "unavailable"])
async def test_sandbox_failures_reach_the_review_evaluation_gate(e2e, mode):
    """A script failure, sandbox timeout or missing backend is reviewable."""
    store = InMemoryCheckpointStore()
    runner = _build_runner(
        e2e["llm"],
        store,
        outputs=InMemoryAgentOutputStore(),
        repo=e2e["repo"],
        sandbox=_FailedSandbox(mode),
    )

    run_id = await runner.start_workflow(max_problems=20)
    state = await runner.get_state(run_id)
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value

    await runner.resume_workflow(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        edited_data={"problem_id": "p0"},
    )
    state = await runner.get_state(run_id)
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value

    await runner.resume_workflow(
        run_id,
        CheckpointType.APPROVE_PROPOSAL,
        CheckpointDecision.APPROVE,
    )
    state = await runner.get_state(run_id)

    # The run did not crash; it stopped at the gate with a failed result.
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    result = state["evaluation_result"]
    assert result["execution_success"] is False
    if mode == "timeout":
        assert result["verdict"] == "not_viable"
        assert "timed out" in " ".join(result["limitations"]).lower()
    elif mode == "unavailable":
        # The sandbox backend could not even be built: infrastructure, not
        # science. It must be retryable rather than an inconclusive result.
        assert result["verdict"] == "infrastructure_failed"
        assert result["failure_kind"] == "infrastructure"
        assert result["retryable"] is True
        assert result["execution_provenance"]["backend"] == "unavailable"
    else:
        assert result["verdict"] == "inconclusive"


class _PayloadSandbox:
    """Returns one adversarial stdout payload, as a generated script might."""

    def __init__(self, stdout: str) -> None:
        self.stdout = stdout

    def execute(self, code: str, **_: Any) -> SandboxResult:
        return SandboxResult(
            success=True,
            stdout=self.stdout,
            stderr="",
            exit_code=0,
            backend="cloudrun_job",
            experiment_id="exp-adversarial",
        )


#: The exact shape from run b1a39d65: a metric whose value is a verdict word,
#: plus no JSON, truncated JSON, non-finite numbers and a 2 MB stdout.
_ADVERSARIAL_PAYLOADS = {
    "verdict_word": '{"metrics": {"accuracy": "inconclusive"}}',
    "no_json": "training log line one\ntraining log line two\n",
    "truncated": '{"metrics": {"accuracy": 0.9',
    "non_finite": '{"metrics": {"accuracy": NaN, "loss": Infinity}}',
    "huge": ("x" * 2_000_000) + '\n{"metrics": {"accuracy": 0.9}}',
}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", sorted(_ADVERSARIAL_PAYLOADS))
async def test_adversarial_sandbox_output_still_reaches_review(e2e, payload):
    """Nothing a script prints may turn the run into ``failed``.

    Each payload must produce an ``EvaluationResult`` at the review gate. The
    verdict-word payload is the exact class of failure from the 2026-11-28
    run: the word is preserved as a text metric, never fed to a float field.
    """
    runner = _build_runner(
        e2e["llm"],
        InMemoryCheckpointStore(),
        outputs=InMemoryAgentOutputStore(),
        repo=e2e["repo"],
        sandbox=_PayloadSandbox(_ADVERSARIAL_PAYLOADS[payload]),
    )

    run_id = await runner.start_workflow(max_problems=20)
    await runner.resume_workflow(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        edited_data={"problem_id": "p0"},
    )
    state = await runner.resume_workflow(
        run_id,
        CheckpointType.APPROVE_PROPOSAL,
        CheckpointDecision.APPROVE,
    )

    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value, payload
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value, payload
    result = state["evaluation_result"]
    assert result is not None
    assert result["execution_success"] is True
    assert result["failure_kind"] != "interpretation", payload

    if payload == "verdict_word":
        text = [
            metric
            for metric in result["metrics_results"]
            if metric["name"] == "accuracy"
        ]
        assert text, result["metrics_results"]
        assert text[0]["value"] is None
        assert "non-numeric" in text[0]["notes"]
    if payload in {"no_json", "truncated"}:
        assert result["metrics_results"] == []
        assert result["verdict"] == "inconclusive"
        assert "No structured metrics output produced" in result["limitations"]
    if payload in {"non_finite"}:
        names = {m["name"] for m in result["metrics_results"]}
        assert {"accuracy", "loss"} <= names
        assert all(
            m["value"] is None for m in result["metrics_results"]
            if m["name"] in {"accuracy", "loss"}
        )
    if payload == "huge":
        numeric = [
            m for m in result["metrics_results"] if m["name"] == "accuracy"
        ]
        assert numeric and numeric[0]["value"] == 0.9


class _FlakySandbox:
    """Fails the first execution with an infrastructure error, then succeeds."""

    def __init__(self, service: BrokerService | None = None) -> None:
        self.calls = 0
        self.service = service or _BROKER

    def execute(self, code: str, *, experiment: dict | None = None, **_: Any) -> SandboxResult:
        self.calls += 1
        if self.calls == 1:
            return SandboxResult(
                success=False,
                stdout="",
                stderr="Cloud Run Job execution exceeded 330s: .../executions/e1",
                exit_code=-1,
                timed_out=True,
                infrastructure_failure=True,
                failure_stage="poll",
                failure_category="job_timeout",
                backend="cloudrun_job",
            )
        token = str((experiment or {}).get("run_token") or "")
        if token:
            self.service.chat(
                token,
                model=_CHAT_MODEL,
                messages=[{"role": "user", "content": "retry"}],
                max_tokens=16,
                caller="agentic-kg-experiment-staging@example.test",
            )
        return SandboxResult(
            success=True,
            stdout=json.dumps(
                {
                    "metrics": {"accuracy": 0.9},
                    "verdict": "promising",
                    "artifacts": {"models_used": [_CHAT_MODEL] if token else []},
                }
            ),
            stderr="",
            exit_code=0,
            backend="fake",
            experiment_id="exp-retry",
        )


@pytest.mark.asyncio
async def test_infrastructure_failure_is_retried_from_the_approved_proposal(e2e):
    """Retry re-runs evaluation only; ranking/continuation are not replayed."""
    store = InMemoryCheckpointStore()
    sandbox = _FlakySandbox()
    runner = _build_runner(
        e2e["llm"],
        store,
        outputs=InMemoryAgentOutputStore(),
        repo=e2e["repo"],
        sandbox=sandbox,
    )

    run_id = await runner.start_workflow(max_problems=20)
    await runner.resume_workflow(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        edited_data={"problem_id": "p0"},
    )
    state = await runner.resume_workflow(
        run_id,
        CheckpointType.APPROVE_PROPOSAL,
        CheckpointDecision.APPROVE,
    )

    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    evaluation = state["evaluation_result"]
    assert evaluation["verdict"] == "infrastructure_failed"
    assert evaluation["failure_kind"] == "infrastructure"
    assert evaluation["retryable"] is True
    recommendation = build_recommendation(
        CheckpointType.REVIEW_EVALUATION.value, state
    )
    assert recommendation is not None and recommendation.action == "retry"

    ranking_calls = e2e["handler"].calls.count("RankingBatchResult")
    continuation_calls = e2e["handler"].calls.count("ContinuationProposal")
    codegen_calls = e2e["handler"].calls.count("GeneratedCode")

    retried, dispatched = await runner.retry_evaluation(run_id)

    assert dispatched is False  # no dispatcher: runs in request
    assert retried["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert retried["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    result = retried["evaluation_result"]
    assert result["verdict"] == "promising"
    assert result["execution_success"] is True
    assert result["failure_kind"] == ""
    # The earlier steps were not replayed.
    assert e2e["handler"].calls.count("RankingBatchResult") == ranking_calls
    assert e2e["handler"].calls.count("ContinuationProposal") == continuation_calls
    assert e2e["handler"].calls.count("GeneratedCode") == codegen_calls + 1
    assert sandbox.calls == 2


@pytest.mark.asyncio
async def test_retry_evaluation_refuses_outside_the_review_gate(e2e):
    from agentic_kg.agents.errors import GateMismatchError

    runner = _build_runner(
        e2e["llm"],
        InMemoryCheckpointStore(),
        outputs=InMemoryAgentOutputStore(),
        repo=e2e["repo"],
    )
    run_id = await runner.start_workflow(max_problems=20)

    with pytest.raises(GateMismatchError):
        await runner.retry_evaluation(run_id)


@pytest.mark.asyncio
async def test_code_generation_times_out_once_then_succeeds(monkeypatch):
    """A slow code-generation call retries once instead of hanging the run."""
    monkeypatch.setenv("LLM_RANKING_BATCH_SIZE", "8")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setattr(
        "agentic_kg.extraction.llm_client.TIMEOUT_RETRY_BACKOFF_SECONDS", 0
    )
    handler = _FakeOpenAI()
    handler.timeout_on_first = "GeneratedCode"
    llm, http_client = _build_llm(handler)
    runner = _build_runner(
        llm,
        InMemoryCheckpointStore(),
        outputs=InMemoryAgentOutputStore(),
        repo=_FakeRepo(),
    )

    try:
        run_id = await runner.start_workflow(max_problems=20)
        await runner.resume_workflow(
            run_id,
            CheckpointType.SELECT_PROBLEM,
            CheckpointDecision.APPROVE,
            edited_data={"problem_id": "p0"},
        )
        state = await runner.resume_workflow(
            run_id,
            CheckpointType.APPROVE_PROPOSAL,
            CheckpointDecision.APPROVE,
        )
    finally:
        await http_client.aclose()

    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    assert state["evaluation_result"]["verdict"] == "promising"
    # The timeout happened once and the retry produced the script.
    assert handler.calls.count("GeneratedCode") == 2


class _OutcomeDispatcher:
    """Returns a structured dispatch outcome (execution name included)."""

    def __init__(self, outcome: DispatchOutcome) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, str]] = []

    def dispatch(self, run_id: str, *, phase: str) -> DispatchOutcome:
        self.calls.append((run_id, phase))
        return self.outcome


class _ExecutionReadDispatcher(_OutcomeDispatcher):
    """A dispatcher whose Run Admin client reports one execution's state.

    This is what the watchdog uses to tell a slow cold start (execution still
    pending/starting) from a dead dispatch (execution terminal, no heartbeat).
    """

    def __init__(self, outcome: DispatchOutcome, execution_state: dict) -> None:
        super().__init__(outcome)
        self.execution_state = execution_state
        dispatcher = self

        class _Client:
            def get_execution(self, name: str) -> dict:
                return dispatcher.execution_state

        self._run_client = _Client()


@pytest.mark.asyncio
async def test_permission_denied_resume_completes_in_request(e2e):
    """No IAM grant: the decision still advances before the response returns."""
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_RecordingDispatcher(fail=True),
    )
    run_id, _ = await runner.start_workflow_async(max_problems=20)
    assert (await runner.get_state(run_id))["current_step"] == "select_problem"

    state, dispatched = await runner.submit_checkpoint(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )

    assert dispatched is False
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value
    meta = runner.get_run_metadata(run_id)
    assert meta["execution_mode"] == "in_request"
    assert meta["dispatch_result"] == "refused"
    assert "running in request" in " ".join(
        str(message.get("content") or "") for message in state.get("messages", [])
    )


@pytest.mark.asyncio
async def test_dispatched_worker_that_never_starts_is_failed_by_watchdog(
    e2e, monkeypatch
):
    """Accepted is not started: a dead worker becomes a named failure."""
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_OutcomeDispatcher(
            DispatchOutcome(
                dispatched=True,
                execution="projects/p/locations/r/executions/e-dead",
            )
        ),
    )
    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    assert runner.get_run_metadata(run_id)["worker_started_at"] == ""

    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    runner._persist_metadata(run_id)

    state = await runner.get_state(run_id)

    assert state["status"] == WorkflowStatus.FAILED.value
    reason = state["errors"][-1]
    assert "no worker started" in reason
    assert "dispatch_result=dispatched" in reason
    assert "e-dead" in reason


@pytest.mark.asyncio
async def test_late_worker_clears_the_watchdog_failure_and_reaches_the_gate(
    e2e, monkeypatch
):
    """A late worker wins: the watchdog failure is recoverable, not terminal.

    The staging run e3c5d87e started 134 s after dispatch, 14 s after the old
    120 s watchdog had failed it. A worker that then starts must clear *that*
    failure and continue to the next gate.
    """
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_OutcomeDispatcher(
            DispatchOutcome(dispatched=True, execution="exec-late")
        ),
    )
    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    runner._persist_metadata(run_id)

    failed = await runner.get_state(run_id)
    assert failed["status"] == WorkflowStatus.FAILED.value
    meta = runner.get_run_metadata(run_id)
    assert meta["failure_kind"] == "dispatch_watchdog"
    assert meta["retryable"] is True

    # The slow execution finally starts. It must clear the watchdog failure and
    # proceed rather than stay failed.
    runner.record_worker_start(run_id, execution="exec-late")
    meta = runner.get_run_metadata(run_id)
    assert meta["status"] == WorkflowStatus.RUNNING.value
    assert meta["failure_kind"] == ""
    assert meta["retryable"] is False
    assert meta["error"] == ""

    state = await runner.advance_workflow(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value

    # The dispatch -> worker-start latency is recorded for the step.
    meta = runner.get_run_metadata(run_id)
    assert meta["dispatch_latency_seconds"] is not None
    assert any(
        "after dispatch" in str(message.get("content") or "")
        for message in state.get("messages", [])
    )


@pytest.mark.asyncio
async def test_pending_execution_past_the_old_watchdog_does_not_fail(
    e2e, monkeypatch
):
    """A still-starting Cloud Run execution is not a dead dispatch.

    The old 120 s bound failed a run while the execution was still pending.
    With execution evidence the watchdog keeps waiting (up to the hard ceiling).
    """
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "120")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_ExecutionReadDispatcher(
            DispatchOutcome(dispatched=True, execution="exec-starting"),
            {"name": "exec-starting", "runningCount": 1, "reconciling": True},
        ),
    )
    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    # 200 s: past the old 120 s bound, still below the 600 s hard ceiling.
    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=200)
    ).isoformat()
    runner._persist_metadata(run_id)

    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.RUNNING.value
    assert runner.get_run_metadata(run_id).get("failure_kind", "") == ""


@pytest.mark.asyncio
async def test_terminal_execution_without_a_heartbeat_fails_retryable(
    e2e, monkeypatch
):
    """A terminal execution with no worker heartbeat is a retryable failure."""
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_ExecutionReadDispatcher(
            DispatchOutcome(dispatched=True, execution="exec-dead"),
            {
                "name": "exec-dead",
                "state": "FAILED",
                "completionTime": "2026-12-07T03:21:14Z",
            },
        ),
    )
    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    runner._persist_metadata(run_id)

    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.FAILED.value
    assert "execution finished without a worker heartbeat" in state["errors"][-1]
    meta = runner.get_run_metadata(run_id)
    assert meta["failure_kind"] == "dispatch_watchdog"
    assert meta["retryable"] is True


@pytest.mark.asyncio
async def test_retry_step_redispatches_start_and_reaches_the_gate(e2e, monkeypatch):
    """Retry re-dispatches ranking from the saved run without re-asking a gate."""
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    dispatcher = _OutcomeDispatcher(
        DispatchOutcome(dispatched=True, execution="exec-retry-start")
    )
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=dispatcher,
    )
    run_id, _ = await runner.start_workflow_async(max_problems=20)
    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    runner._persist_metadata(run_id)
    assert (await runner.get_state(run_id))["status"] == (
        WorkflowStatus.FAILED.value
    )

    state, dispatched = await runner.retry_step(run_id)
    assert dispatched is True
    assert dispatcher.calls[-1] == (run_id, "start")
    assert state["status"] == WorkflowStatus.RUNNING.value
    assert state["current_step"] == "ranking"
    assert runner.get_run_metadata(run_id)["failure_kind"] == ""

    runner.record_worker_start(run_id, execution="exec-retry-start")
    state = await runner.advance_workflow(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value


@pytest.mark.asyncio
async def test_retry_step_resumes_the_saved_decision_without_the_gate(
    e2e, monkeypatch
):
    """Retry after a decision re-runs that step; the gate is not asked again."""
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    dispatcher = _OutcomeDispatcher(
        DispatchOutcome(dispatched=True, execution="exec-retry-resume")
    )
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=dispatcher,
    )
    run_id, _ = await runner.start_workflow_async(max_problems=20)
    runner.record_worker_start(run_id, execution="exec-ranking")
    await runner.advance_workflow(run_id)
    await runner.submit_checkpoint(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )
    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    runner._persist_metadata(run_id)

    failed = await runner.get_state(run_id)
    assert failed["status"] == WorkflowStatus.FAILED.value
    assert failed["current_step"] == "continuation"
    assert runner.get_run_metadata(run_id)["failure_kind"] == "dispatch_watchdog"

    state, dispatched = await runner.retry_step(run_id)
    assert dispatched is True
    assert dispatcher.calls[-1] == (run_id, "resume")
    assert state["current_step"] == "continuation"

    runner.record_worker_start(run_id, execution="exec-retry-resume")
    state = await runner.advance_workflow(run_id)
    # The saved select_problem approval ran continuation; the next gate is
    # approve_proposal, never the gate the human already decided.
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value


@pytest.mark.asyncio
async def test_retry_step_refuses_a_real_failure(e2e):
    """A run that failed for a real error is not silently retried."""
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_OutcomeDispatcher(
            DispatchOutcome(dispatched=True, execution="exec-real")
        ),
    )
    run_id, _ = await runner.start_workflow_async(max_problems=20)
    await runner._mark_failed(
        run_id,
        {"configurable": {"thread_id": run_id}},
        "LLMTruncationError: output token limit hit",
    )
    with pytest.raises(ValueError, match="did not fail for a retryable"):
        await runner.retry_step(run_id)


@pytest.mark.asyncio
async def test_worker_started_heartbeat_advances_to_the_next_gate(e2e):
    """A dispatched worker that starts and runs reaches the next gate."""
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_OutcomeDispatcher(
            DispatchOutcome(dispatched=True, execution="exec-1")
        ),
    )
    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True

    runner.record_worker_start(run_id, execution="exec-1")
    meta = runner.get_run_metadata(run_id)
    assert meta["worker_started_at"]
    assert meta["heartbeat_at"]
    assert meta["job_execution"] == "exec-1"

    await runner.advance_workflow(run_id)
    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value

    _, dispatched = await runner.submit_checkpoint(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )
    assert dispatched is True
    runner.record_worker_start(run_id, execution="exec-2")
    await runner.advance_workflow(run_id)

    state = await runner.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value


@pytest.mark.asyncio
async def test_get_state_presents_running_not_the_stale_gate(e2e):
    """A dispatched step must not look like it is still waiting at the gate."""
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_RecordingDispatcher(),
    )
    run_id, _ = await runner.start_workflow_async(max_problems=20)
    await runner.advance_workflow(run_id)

    state, dispatched = await runner.submit_checkpoint(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )
    assert dispatched is True

    # The graph checkpoint still points at the gate whose decision was written;
    # the read must present the in-flight step instead.
    live = await runner.get_state(run_id)
    assert live["status"] == WorkflowStatus.RUNNING.value
    assert live["current_step"] == "continuation"


@pytest.mark.asyncio
async def test_api_process_sees_the_job_process_heartbeat(e2e, monkeypatch):
    """The creating process must not mask the Job's store copy.

    A dispatched run is owned by a different process. The API's in-process
    row from creation has no worker heartbeat; if reads kept preferring it the
    watchdog would kill a live run, and a later decision would clobber the
    worker's progress. Two runners over one durable store simulate that split.
    """
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    store = e2e["store"]
    api = _build_runner(
        e2e["llm"],
        store,
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_OutcomeDispatcher(
            DispatchOutcome(dispatched=True, execution="exec-cross")
        ),
    )
    job = _build_runner(
        e2e["llm"], store, outputs=e2e["outputs"], repo=e2e["repo"]
    )

    run_id, dispatched = await api.start_workflow_async(max_problems=20)
    assert dispatched is True
    # Make the local dispatch look old enough to trip the watchdog.
    api._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    api._persist_metadata(run_id)

    # The Job process proves it is alive. The API process must see that and
    # not fail the run.
    job.record_worker_start(run_id, execution="exec-cross")
    live = await api.get_state(run_id)
    assert live["status"] == WorkflowStatus.RUNNING.value
    assert api.get_run_metadata(run_id)["worker_started_at"]
    assert api.get_run_metadata(run_id)["job_execution"] == "exec-cross"

    # The Job finishes ranking; the API's next read is the new gate.
    await job.advance_workflow(run_id)
    state = await api.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value


@pytest.mark.asyncio
async def test_two_process_walk_reads_every_job_advance_and_rejects_a_stale_gate(e2e):
    """API instance A and Job instance B share one store, never a cache.

    A only reads and applies gate decisions; B does the paid work. After every
    B step A's detail/list must show the new state without a restart, and a
    decision for the gate A used to show must be rejected with the real one.
    """
    from agentic_kg.agents.errors import GateMismatchError

    store = e2e["store"]
    outputs = e2e["outputs"]
    repo = e2e["repo"]
    api = _build_runner(e2e["llm"], store, outputs=outputs, repo=repo)
    job = _build_runner(e2e["llm"], store, outputs=outputs, repo=repo)

    run_id = job.create_workflow(max_problems=20)
    # A reads before B has written a checkpoint, caching "no thread yet".
    before = await api.get_state(run_id)
    assert before["status"] == WorkflowStatus.RUNNING.value

    job.record_worker_start(run_id, execution="exec-job")
    await job.advance_workflow(run_id)
    state = await api.get_state(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value
    assert len(state["ranked_problems"]) == 20
    listed = {row["run_id"]: row for row in api.list_workflows()}
    assert listed[run_id]["current_step"] == CheckpointType.SELECT_PROBLEM.value

    await api.apply_checkpoint_decision(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )
    # The decision is consumed; a second one for the same gate is stale.
    with pytest.raises(GateMismatchError) as stale:
        await api.apply_checkpoint_decision(
            run_id,
            CheckpointType.SELECT_PROBLEM,
            CheckpointDecision.APPROVE,
            edited_data={"problem_id": "p1"},
        )
    assert stale.value.pending_gate is None

    await job.advance_workflow(run_id)
    state = await api.get_state(run_id)
    assert state["current_step"] == CheckpointType.APPROVE_PROPOSAL.value
    assert state["selected_problem_id"] == "p0"
    assert state["proposal"]["problem_id"] == "p0"
    listed = {row["run_id"]: row for row in api.list_workflows()}
    assert listed[run_id]["current_step"] == CheckpointType.APPROVE_PROPOSAL.value

    await api.apply_checkpoint_decision(
        run_id,
        CheckpointType.APPROVE_PROPOSAL,
        CheckpointDecision.APPROVE,
        feedback="approved",
    )
    await job.advance_workflow(run_id)
    state = await api.get_state(run_id)
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    assert state["evaluation_result"]["verdict"] == "promising"
    assert state["evaluation_result"]["code_generated"]
    assert state["evaluation_result"]["execution_exit_code"] == 0

    # The API still has the old gate in no cached copy; naming it is a 409.
    with pytest.raises(GateMismatchError) as stale:
        await api.apply_checkpoint_decision(
            run_id,
            CheckpointType.SELECT_PROBLEM,
            CheckpointDecision.APPROVE,
        )
    assert stale.value.pending_gate == CheckpointType.REVIEW_EVALUATION.value

    await api.apply_checkpoint_decision(
        run_id,
        CheckpointType.REVIEW_EVALUATION,
        CheckpointDecision.APPROVE,
        feedback="write it",
    )
    await job.advance_workflow(run_id)
    state = await api.get_state(run_id)
    assert state["status"] == WorkflowStatus.COMPLETED.value
    assert state["synthesis_report"]["source_problem_id"] == "p0"
    listed = {row["run_id"]: row for row in api.list_workflows()}
    assert listed[run_id]["status"] == WorkflowStatus.COMPLETED.value


@pytest.mark.asyncio
async def test_tier_two_run_loads_a_fixture_dataset(e2e):
    """A Tier 2 walk loads a curated fixture through experiment_io (ADR-0014)."""
    runner = _build_runner(
        e2e["llm"],
        InMemoryCheckpointStore(),
        outputs=InMemoryAgentOutputStore(),
        repo=e2e["repo"],
        sandbox=_Tier2Sandbox(_BROKER),
    )
    run_id = await runner.start_workflow(max_problems=20)
    await runner.resume_workflow(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        edited_data={"problem_id": "p0"},
    )
    state = await runner.resume_workflow(
        run_id,
        CheckpointType.APPROVE_PROPOSAL,
        CheckpointDecision.APPROVE,
        edited_data={
            "experiment": {
                "tier": 2,
                "models": [_CHAT_MODEL],
                "datasets": ["factoid_qa_tiny"],
                "budget_usd": 0.1,
            }
        },
    )

    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.REVIEW_EVALUATION.value
    result = state["evaluation_result"]
    experiment = result["experiment"]
    assert experiment["tier"] == 2
    assert experiment["real_evidence"] is True
    assert "factoid_qa_tiny" in experiment["datasets_used"]
    assert experiment["dataset_versions"]["factoid_qa_tiny"] == "v1"
    assert experiment["usage"]["requests"] >= 1
    recommendation = build_recommendation(
        CheckpointType.REVIEW_EVALUATION.value, state
    )
    assert recommendation is not None
    assert recommendation.action == "approve"
    assert "real evidence" in recommendation.rationale


# --- Dispatch watchdog against real Cloud Run Admin v2 shapes ----------------
#
# The earlier watchdog tests used a fake client returning ``exec-1``. Staging
# uses two different real shapes: ``POST .../jobs/<job>:run`` returns a
# long-running Operation, the worker reports a short ``CLOUD_RUN_EXECUTION``,
# and the operation's completed response names the Execution. These tests drive
# the real ``CloudRunJobClient`` over an ``httpx.MockTransport`` so the request
# and response parsing is exercised, and reuse the recorded fixtures under
# ``tests/fixtures/cloud_run_v2`` (Operation and Execution per the Cloud Run
# Admin API v2 docs; the workflow-job variants name ``agentic-kg-ingest-staging``
# like the staging worker).

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cloud_run_v2"
_WORKFLOW_JOB = (
    "projects/vt-gcp-00042/locations/us-central1/jobs/agentic-kg-ingest-staging"
)
_OPERATIONS_BASE = "projects/vt-gcp-00042/locations/us-central1/operations"


def _cloud_run_fixture(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


class _RunApi:
    """A Run Admin v2 endpoint over recorded/renamed resource shapes.

    ``post_operations`` is the queue of Operation names returned by successive
    ``:run`` calls; ``resources`` maps a resource name to the JSON body a GET
    returns. Unknown resources 404, exactly like the API.
    """

    def __init__(self, post_operations: list[str], resources: dict[str, dict]):
        self.post_operations = list(post_operations)
        self.resources = resources
        self.posts = 0
        self.gets: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        resource = path.split("/v2/", 1)[1] if "/v2/" in path else path.lstrip("/")
        if request.method == "POST":
            if not resource.endswith(":run"):
                return httpx.Response(404, json={"error": {"code": 404}})
            index = min(self.posts, len(self.post_operations) - 1)
            name = self.post_operations[index]
            self.posts += 1
            return httpx.Response(200, json={"name": name})
        self.gets.append(resource)
        body = self.resources.get(resource)
        if body is None:
            return httpx.Response(
                404, json={"error": {"code": 404, "message": "not found"}}
            )
        return httpx.Response(200, json=body)


def _client_dispatcher(api: _RunApi, monkeypatch) -> CloudRunJobDispatcher:
    """A real dispatcher + real client over a mocked httpx transport."""
    monkeypatch.setattr(
        CloudRunJobClient, "_token", lambda self: "test-token"
    )
    http_client = httpx.Client(transport=httpx.MockTransport(api.handler))
    client = CloudRunJobClient(
        SandboxConfig(region="us-central1", project_id="vt-gcp-00042"),
        http_client=http_client,
    )
    return CloudRunJobDispatcher(job_resource=_WORKFLOW_JOB, run_client=client)


def _execution_fixture(short: str) -> dict:
    """The recorded failed Execution, renamed to a specific staging execution."""
    execution = _cloud_run_fixture("workflow-execution-failed.json")
    execution["name"] = f"{_WORKFLOW_JOB}/executions/{short}"
    execution["uid"] = f"uid-{short}"
    execution["conditions"][0]["message"] = (
        f"Task {short}-task0 failed with exit code: 1 and message: the worker "
        "entrypoint crashed."
    )
    return execution


def _done_operation(operation_uuid: str, short: str) -> dict:
    operation = _cloud_run_fixture("workflow-operation-done.json")
    operation["name"] = f"{_OPERATIONS_BASE}/{operation_uuid}"
    operation["response"]["name"] = f"{_WORKFLOW_JOB}/executions/{short}"
    return operation


def _age_dispatch(runner: WorkflowRunner, run_id: str, seconds: int = 10) -> None:
    runner._workflows[run_id]["dispatched_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=seconds)
    ).isoformat()
    runner._persist_metadata(run_id)


@pytest.mark.asyncio
async def test_late_worker_with_a_short_execution_name_clears_a_real_operation_failure(
    e2e, monkeypatch
):
    """The incident: stored Operation name, late short-named worker must win.

    Dispatch stores the ``:run`` Operation name (``.../operations/<uuid>``) while
    the worker reports ``CLOUD_RUN_EXECUTION`` as the short Execution name
    (``agentic-kg-ingest-staging-x7k2p``). Those never compare equal, which is
    why the late worker never cleared the watchdog on staging.
    """
    pending = _cloud_run_fixture("workflow-operation-not-done.json")
    operation_name = pending["name"]
    api = _RunApi([operation_name], {operation_name: pending})
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    monkeypatch.setenv("WORKFLOW_DISPATCH_HARD_CEILING_SECONDS", "5")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_client_dispatcher(api, monkeypatch),
    )

    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    meta = runner.get_run_metadata(run_id)
    assert meta["job_execution"] == operation_name
    assert meta["job_operation"] == operation_name

    # The operation is still pending; the hard ceiling fails the dispatch (as
    # the old 120 s watchdog did) before the worker starts.
    _age_dispatch(runner, run_id)
    failed = await runner.get_state(run_id)

    assert failed["status"] == WorkflowStatus.FAILED.value
    meta = runner.get_run_metadata(run_id)
    assert meta["failure_kind"] == "dispatch_watchdog"
    assert meta["retryable"] is True
    # The watchdog actually read the Operation through the real client.
    assert operation_name in api.gets

    # The worker starts late, reporting only its short execution name.
    short = "agentic-kg-ingest-staging-x7k2p"
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", short)
    runner.record_worker_start(
        run_id, execution=os.environ["CLOUD_RUN_EXECUTION"]
    )

    meta = runner.get_run_metadata(run_id)
    assert meta["status"] == WorkflowStatus.RUNNING.value
    assert meta["failure_kind"] == ""
    assert meta["retryable"] is False
    assert meta["error"] == ""

    state = await runner.advance_workflow(run_id)
    assert state["status"] == WorkflowStatus.WAITING_CHECKPOINT.value
    assert state["current_step"] == CheckpointType.SELECT_PROBLEM.value


@pytest.mark.asyncio
async def test_pending_operation_past_the_soft_bound_is_not_failed(e2e, monkeypatch):
    """A not-``done`` Operation past the soft bound is still starting."""
    pending = _cloud_run_fixture("workflow-operation-not-done.json")
    operation_name = pending["name"]
    api = _RunApi([operation_name], {operation_name: pending})
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "120")
    monkeypatch.setenv("WORKFLOW_DISPATCH_HARD_CEILING_SECONDS", "600")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_client_dispatcher(api, monkeypatch),
    )

    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    _age_dispatch(runner, run_id, seconds=200)

    state = await runner.get_state(run_id)

    assert state["status"] == WorkflowStatus.RUNNING.value
    assert runner.get_run_metadata(run_id).get("failure_kind", "") == ""
    assert operation_name in api.gets


@pytest.mark.asyncio
async def test_operation_done_with_an_error_fails_retryable_before_the_ceiling(
    e2e, monkeypatch
):
    """A ``done`` Operation carrying ``error`` is a terminal dispatch failure."""
    bad = _cloud_run_fixture("workflow-operation-done-error.json")
    operation_name = bad["name"]
    api = _RunApi([operation_name], {operation_name: bad})
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    monkeypatch.setenv("WORKFLOW_DISPATCH_HARD_CEILING_SECONDS", "600")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_client_dispatcher(api, monkeypatch),
    )

    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    _age_dispatch(runner, run_id)

    # 10 s is far below the 600 s hard ceiling: only the operation error can
    # explain the failure.
    state = await runner.get_state(run_id)

    assert state["status"] == WorkflowStatus.FAILED.value
    reason = state["errors"][-1]
    assert "Cloud Run Job start failed" in reason
    assert "Quota exceeded" in reason
    meta = runner.get_run_metadata(run_id)
    assert meta["failure_kind"] == "dispatch_watchdog"
    assert meta["retryable"] is True


@pytest.mark.asyncio
async def test_done_operation_resolves_a_failed_execution_and_fails_retryable(
    e2e, monkeypatch
):
    """A done Operation's response Execution is read and judged, not the Operation."""
    short = "agentic-kg-ingest-staging-x7k2p"
    operation = _done_operation("cf13df57-4c8e-40c4-85ef-e4bb0473d670", short)
    execution = _execution_fixture(short)
    operation_name = operation["name"]
    execution_name = execution["name"]
    api = _RunApi(
        [operation_name],
        {operation_name: operation, execution_name: execution},
    )
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    monkeypatch.setenv("WORKFLOW_DISPATCH_HARD_CEILING_SECONDS", "600")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_client_dispatcher(api, monkeypatch),
    )

    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    _age_dispatch(runner, run_id)

    state = await runner.get_state(run_id)

    assert state["status"] == WorkflowStatus.FAILED.value
    assert "execution finished without a worker heartbeat" in state["errors"][-1]
    meta = runner.get_run_metadata(run_id)
    assert meta["failure_kind"] == "dispatch_watchdog"
    assert meta["retryable"] is True
    # The resolved Execution is persisted beside the Operation for later sweeps.
    assert meta["job_execution"] == execution_name
    assert meta["job_operation"] == operation_name
    assert api.gets == [operation_name, execution_name]


@pytest.mark.asyncio
async def test_a_superseded_worker_does_not_clear_the_retry_attempt(
    e2e, monkeypatch
):
    """After Retry, the previous attempt's worker must not own the new attempt."""
    op_a = f"{_OPERATIONS_BASE}/aaaa1111-0000-4000-8000-000000000001"
    op_b = f"{_OPERATIONS_BASE}/bbbb2222-0000-4000-8000-000000000002"
    op_c = f"{_OPERATIONS_BASE}/cccc3333-0000-4000-8000-000000000003"
    pending_a = _cloud_run_fixture("workflow-operation-not-done.json")
    pending_a["name"] = op_a
    short_b = "agentic-kg-ingest-staging-b"
    short_c = "agentic-kg-ingest-staging-c"
    operation_b = _done_operation("bbbb2222-0000-4000-8000-000000000002", short_b)
    operation_c = _done_operation("cccc3333-0000-4000-8000-000000000003", short_c)
    execution_b = _execution_fixture(short_b)
    execution_c = _execution_fixture(short_c)
    api = _RunApi(
        [op_a, op_b, op_c],
        {
            op_a: pending_a,
            op_b: operation_b,
            execution_b["name"]: execution_b,
            op_c: operation_c,
            execution_c["name"]: execution_c,
        },
    )
    monkeypatch.setenv("WORKFLOW_DISPATCH_WATCHDOG_SECONDS", "1")
    monkeypatch.setenv("WORKFLOW_DISPATCH_HARD_CEILING_SECONDS", "600")
    runner = _build_runner(
        e2e["llm"],
        e2e["store"],
        outputs=e2e["outputs"],
        repo=e2e["repo"],
        dispatcher=_client_dispatcher(api, monkeypatch),
    )

    # Attempt A: start and reach the first gate with the real worker.
    run_id, dispatched = await runner.start_workflow_async(max_problems=20)
    assert dispatched is True
    runner.record_worker_start(run_id, execution="agentic-kg-ingest-staging-a")
    await runner.advance_workflow(run_id)

    # Attempt B: the approved continuation dispatch fails at the execution.
    _, dispatched = await runner.submit_checkpoint(
        run_id,
        CheckpointType.SELECT_PROBLEM,
        CheckpointDecision.APPROVE,
        feedback="go",
        edited_data={"problem_id": "p0"},
    )
    assert dispatched is True
    _age_dispatch(runner, run_id)
    failed_b = await runner.get_state(run_id)
    assert failed_b["status"] == WorkflowStatus.FAILED.value
    assert runner.get_run_metadata(run_id)["job_execution"] == execution_b["name"]

    # Retry dispatches attempt C, which also fails at its execution.
    _, redispatched = await runner.retry_step(run_id)
    assert redispatched is True
    _age_dispatch(runner, run_id)
    failed_c = await runner.get_state(run_id)
    assert failed_c["status"] == WorkflowStatus.FAILED.value
    meta_c = runner.get_run_metadata(run_id)
    assert meta_c["failure_kind"] == "dispatch_watchdog"
    assert meta_c["job_execution"] == execution_c["name"]

    # The superseded attempt-B worker must not clear attempt C.
    runner.record_worker_start(run_id, execution=short_b)

    meta = runner.get_run_metadata(run_id)
    assert meta["status"] == WorkflowStatus.FAILED.value
    assert meta["failure_kind"] == "dispatch_watchdog"
    assert meta["retryable"] is True
    assert meta["job_execution"] == execution_c["name"]
    assert meta["job_operation"] == op_c
