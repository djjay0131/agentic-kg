"""Offline tests for the scheduled research-progression cycle.

Everything here runs with fakes: a cycle repository that keeps records in a
dict and a workflow runner that produces deterministic states. The real Neo4j
and LangGraph paths are covered by their own tests; these pin the scheduling
and gate semantics the brief asks for.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import pytest
from agentic_kg.agents.autonomy import parse_policy
from agentic_kg.agents.schemas import CheckpointDecision, CheckpointType
from agentic_kg.knowledge_graph.models.research_cycle import (
    CycleBudget,
    CycleWorkflow,
    GateDecision,
    ResearchCycle,
)
from agentic_kg.pipeline.cycle import (
    CycleBudgetExceeded,
    CycleConfig,
    ResearchCycleService,
    derive_pending_gate,
    run_cycle,
    sync_cycle_run,
)

NOW = datetime(2026, 10, 26, 3, 0, 0, tzinfo=timezone.utc)


class FakeCycleRepository:
    def __init__(self, cycles: list[ResearchCycle] | None = None):
        self.cycles: dict[str, ResearchCycle] = {
            cycle.cycle_id: cycle.model_copy(deep=True) for cycle in (cycles or [])
        }

    def save(self, cycle: ResearchCycle) -> ResearchCycle:
        self.cycles[cycle.cycle_id] = cycle.model_copy(deep=True)
        return cycle

    def get(self, cycle_id: str) -> ResearchCycle:
        from agentic_kg.knowledge_graph.research_cycles import (
            ResearchCycleNotFoundError,
        )

        if cycle_id not in self.cycles:
            raise ResearchCycleNotFoundError(cycle_id)
        return self.cycles[cycle_id]

    def find_running(self) -> list[ResearchCycle]:
        return self.find_status(("running",))

    def find_status(self, statuses: tuple[str, ...]) -> list[ResearchCycle]:
        return [
            cycle
            for cycle in self.cycles.values()
            if cycle.status in statuses
        ]

    def list(self, limit: int = 50) -> list[ResearchCycle]:
        return list(self.cycles.values())[:limit]

    def list_pending_gates(self, limit: int = 50) -> list[ResearchCycle]:
        return [
            cycle
            for cycle in self.find_status(("awaiting_gate",))
            if cycle.pending_gates()
        ][:limit]


class FakeRunner:
    def __init__(self, ranked: list[dict] | None = None):
        self.ranked = ranked or [
            {"problem_id": f"p{i}", "statement": f"Problem {i}", "score": 0.9 - i / 10}
            for i in range(5)
        ]
        self.states: dict[str, dict] = {}
        self.started: list[list[str]] = []
        self.resumes: list[dict[str, Any]] = []

    async def rank_candidates(self, *, max_problems: int = 20) -> list[dict]:
        return list(self.ranked)

    async def start_workflow(
        self, *, candidate_problem_ids: list[str], max_problems: int = 20
    ) -> str:
        run_id = f"wf-{len(self.started) + 1}"
        self.started.append(list(candidate_problem_ids))
        self.states[run_id] = {
            "run_id": run_id,
            "status": "running",
            "current_step": "ranking",
            "ranked_problems": [
                {"problem_id": pid, "statement": f"Problem {pid}"}
                for pid in candidate_problem_ids
            ],
            "selected_problem_id": None,
            "proposal": None,
            "proposal_approved": False,
            "evaluation_result": None,
            "evaluation_approved": False,
            "synthesis_report": None,
            "errors": [],
        }
        return run_id

    async def get_state(self, run_id: str) -> dict:
        return dict(self.states[run_id])

    async def resume_workflow(
        self,
        run_id: str,
        *,
        checkpoint_type: CheckpointType,
        decision: CheckpointDecision,
        feedback: str = "",
        edited_data: dict[str, Any] | None = None,
    ) -> dict:
        self.resumes.append(
            {
                "run_id": run_id,
                "gate": checkpoint_type.value,
                "decision": decision.value,
                "feedback": feedback,
                "edited_data": edited_data,
            }
        )
        state = dict(self.states[run_id])
        gate = checkpoint_type
        if gate == CheckpointType.SELECT_PROBLEM:
            if decision == CheckpointDecision.REJECT:
                state["selected_problem_id"] = None
            else:
                problem_id = (edited_data or {}).get(
                    "problem_id",
                    state["ranked_problems"][0]["problem_id"],
                )
                state["selected_problem_id"] = problem_id
                state["selected_problem_statement"] = f"Problem {problem_id}"
                state["proposal"] = {
                    "problem_id": problem_id,
                    "title": "A proposal",
                    "methodology": "Do the thing in a valid length way.",
                }
                state["proposal_approved"] = False
        elif gate == CheckpointType.APPROVE_PROPOSAL:
            state["proposal_approved"] = decision != CheckpointDecision.REJECT
            if state["proposal_approved"]:
                state["evaluation_result"] = {
                    "proposal_id": state["proposal"]["problem_id"],
                    "verdict": "promising",
                }
                state["evaluation_approved"] = False
        elif gate == CheckpointType.REVIEW_EVALUATION:
            state["evaluation_approved"] = decision != CheckpointDecision.REJECT
            if state["evaluation_approved"]:
                state["synthesis_report"] = {"summary": "Wrote the result."}
                state["status"] = "completed"
        self.states[run_id] = state
        return dict(state)


def _policy_all_human():
    return parse_policy(
        {
            "version": "test",
            "gates": {
                "select_problem": {"mode": "human"},
                "approve_proposal": {"mode": "human"},
                "review_evaluation": {"mode": "human"},
            },
        }
    )


async def test_cycle_starts_top_k_and_stops_at_selection_gate():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=2, trigger="schedule"),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )

    assert result.exit_code == 0
    cycle = result.cycle
    assert cycle is not None
    assert cycle.status == "awaiting_gate"
    assert cycle.selected_problems == ["p0", "p1"]
    assert len(cycle.workflow_runs) == 2
    assert runner.started == [["p0"], ["p1"]]
    assert all(item.pending_gate == "select_problem" for item in cycle.workflow_runs)
    assert result.report is not None
    assert result.report.trigger == "research_cycle"
    assert result.report.status == "running"
    assert repo.cycles[cycle.cycle_id].status == "awaiting_gate"


def _only_stdout_line(capsys) -> dict:
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    return json.loads(lines[0])


async def test_cycle_emits_the_shared_completed_event(capsys):
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1, trigger="schedule"),
        cycles=FakeCycleRepository(),
        runner=FakeRunner(),
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )

    event = _only_stdout_line(capsys)
    assert event["event"] == "pipeline_run_completed"
    assert event["trigger"] == "research_cycle"
    assert event["run_id"] == result.report.run_id
    assert event["status"] == "running"
    assert event["run_url"] is None


async def test_cycle_emits_the_shared_failed_event(capsys):
    class BrokenRankingRunner(FakeRunner):
        async def rank_candidates(self, *, max_problems: int = 20) -> list[dict]:
            raise RuntimeError("ranking exploded")

    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=FakeCycleRepository(),
        runner=BrokenRankingRunner(),
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )

    event = _only_stdout_line(capsys)
    assert event["event"] == "pipeline_run_failed"
    assert event["trigger"] == "research_cycle"
    assert event["run_id"] == result.report.run_id
    assert event["status"] == "failed"


async def test_disabled_kill_switch_does_nothing():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    result = await run_cycle(
        config=CycleConfig(enabled=False),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
    )
    assert result.skipped_reason == "disabled"
    assert result.report is None
    assert repo.cycles == {}
    assert runner.started == []


async def test_another_running_cycle_blocks_a_new_one():
    running = ResearchCycle(
        cycle_id="cycle-running",
        namespace="canon",
        started_at="2026-10-26T03:00:00Z",
        status="running",
    )
    repo = FakeCycleRepository([running])
    runner = FakeRunner()
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=2),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    assert result.skipped_reason == "another_cycle_running"
    assert runner.started == []
    assert list(repo.cycles) == ["cycle-running"]


async def test_max_experiments_stops_starting_more_workflows():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=3, max_experiments=1),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    cycle = result.cycle
    assert cycle is not None
    assert len(cycle.workflow_runs) == 1
    assert cycle.budget.stopped_by_budget is True
    assert "max_experiments=1" in (cycle.note or "")
    assert result.exit_code == 1


async def test_usd_cap_stops_before_a_second_workflow():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    result = await run_cycle(
        config=CycleConfig(
            enabled=True,
            top_k=3,
            max_llm_usd=0.05,
            est_usd_per_workflow=0.05,
        ),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    cycle = result.cycle
    assert cycle is not None
    assert len(cycle.workflow_runs) == 1
    assert cycle.budget.est_llm_usd == 0.05
    assert cycle.budget.stopped_by_budget is True
    assert "cap" in (cycle.note or "")


async def test_reconcile_closes_a_cycle_whose_workflows_finished():
    finished_state = {
        "status": "completed",
        "current_step": "synthesis",
        "selected_problem_id": "p0",
        "proposal": {"problem_id": "p0"},
        "proposal_approved": True,
        "evaluation_result": {"verdict": "promising"},
        "evaluation_approved": True,
        "synthesis_report": {"summary": "done"},
        "errors": [],
    }
    runner = FakeRunner()
    runner.states["wf-old"] = finished_state
    old = ResearchCycle(
        cycle_id="cycle-old",
        namespace="canon",
        started_at="2026-10-25T03:00:00Z",
        status="awaiting_gate",
        workflow_runs=[
            CycleWorkflow(
                workflow_run_id="wf-old",
                problem_id="p0",
                state="awaiting_gate",
                pending_gate="review_evaluation",
                gate_decisions=[
                    GateDecision(
                        gate="select_problem",
                        decision="approve",
                        decided_by="alice",
                        decided_at="2026-10-25T04:00:00Z",
                    ),
                    GateDecision(
                        gate="approve_proposal",
                        decision="approve",
                        decided_by="alice",
                        decided_at="2026-10-25T04:10:00Z",
                    ),
                    GateDecision(
                        gate="review_evaluation",
                        decision="approve",
                        decided_by="alice",
                        decided_at="2026-10-25T04:20:00Z",
                    ),
                ],
            )
        ],
    )
    repo = FakeCycleRepository([old])
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    assert repo.cycles["cycle-old"].status == "completed"
    assert repo.cycles["cycle-old"].finished_at is not None
    assert result.cycle is not None and result.cycle.cycle_id != "cycle-old"


def test_derive_pending_gate_reads_workflow_facts():
    ranked_only = {"status": "running", "ranked_problems": [{"problem_id": "p0"}]}
    assert derive_pending_gate(ranked_only) == ("awaiting_gate", "select_problem")

    after_select = {
        **ranked_only,
        "selected_problem_id": "p0",
        "proposal": {"problem_id": "p0"},
    }
    assert derive_pending_gate(after_select) == (
        "awaiting_gate",
        "approve_proposal",
    )

    after_approval = {
        **after_select,
        "proposal_approved": True,
        "evaluation_result": {"verdict": "promising"},
    }
    assert derive_pending_gate(after_approval) == (
        "awaiting_gate",
        "review_evaluation",
    )

    completed = {
        **after_approval,
        "evaluation_approved": True,
        "synthesis_report": {"summary": "done"},
        "status": "completed",
    }
    assert derive_pending_gate(completed) == ("completed", None)


def _gated_cycle(*, budget: CycleBudget | None = None) -> ResearchCycle:
    return ResearchCycle(
        cycle_id="cycle-1",
        namespace="canon",
        started_at="2026-10-26T03:00:00Z",
        status="awaiting_gate",
        workflow_runs=[
            CycleWorkflow(
                workflow_run_id="wf-1",
                problem_id="p0",
                state="awaiting_gate",
                pending_gate="select_problem",
            )
        ],
        budget=budget or CycleBudget(),
    )


async def test_gate_decision_is_audited_and_resumes_the_workflow():
    cycle = _gated_cycle()
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-1"] = {
        "status": "running",
        "ranked_problems": [{"problem_id": "p0"}],
        "selected_problem_id": None,
    }
    service = ResearchCycleService(repo, runner, policy=_policy_all_human())

    updated = await service.decide_gate(
        "cycle-1",
        "wf-1",
        gate="select_problem",
        decision="approve",
        user_id="alice",
        note="looks tractable",
        now=NOW,
    )

    workflow = updated.workflow("wf-1")
    assert workflow is not None
    decision = workflow.gate_decisions[0]
    assert decision.decided_by == "alice"
    assert decision.note == "looks tractable"
    assert decision.decided_at == "2026-10-26T03:00:00Z"
    assert runner.resumes[0]["decision"] == "approve"
    assert workflow.pending_gate == "approve_proposal"


async def test_rejecting_the_evaluation_gate_never_reaches_synthesis():
    cycle = _gated_cycle()
    workflow = cycle.workflow_runs[0]
    workflow.pending_gate = "review_evaluation"
    workflow.problem_id = "p0"
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-1"] = {
        "status": "running",
        "selected_problem_id": "p0",
        "proposal": {"problem_id": "p0"},
        "proposal_approved": True,
        "evaluation_result": {"verdict": "inconclusive"},
        "evaluation_approved": False,
        "synthesis_report": None,
        "errors": [],
    }
    service = ResearchCycleService(repo, runner, policy=_policy_all_human())

    updated = await service.decide_gate(
        "cycle-1",
        "wf-1",
        gate="review_evaluation",
        decision="reject",
        user_id="alice",
        note="not convincing",
        now=NOW,
    )

    saved = updated.workflow("wf-1")
    assert saved is not None
    assert saved.state == "rejected"
    assert runner.resumes[0]["decision"] == "reject"
    assert runner.states["wf-1"].get("synthesis_report") is None


async def test_experiment_budget_refuses_an_approval():
    budget = CycleBudget(max_experiments=1, experiments=1)
    cycle = _gated_cycle(budget=budget)
    workflow = cycle.workflow_runs[0]
    workflow.pending_gate = "approve_proposal"
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    service = ResearchCycleService(repo, runner, policy=_policy_all_human())

    with pytest.raises(CycleBudgetExceeded):
        await service.decide_gate(
            "cycle-1",
            "wf-1",
            gate="approve_proposal",
            decision="approve",
            user_id="alice",
            now=NOW,
        )
    assert runner.resumes == []
    saved = repo.cycles["cycle-1"]
    assert saved.budget.stopped_by_budget is True
    assert "max_experiments=1" in (saved.note or "")


async def test_auto_policy_resolves_a_gate_without_a_human():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    policy = parse_policy(
        {
            "version": "auto-select",
            "gates": {
                "select_problem": {
                    "mode": "auto",
                    "promotion": {
                        "min_decisions": 0,
                        "min_agreement_lower_bound": 0.0,
                    },
                },
                "approve_proposal": {"mode": "human"},
                "review_evaluation": {"mode": "human"},
            },
        }
    )
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=policy,
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    workflow = result.cycle.workflow_runs[0]
    assert workflow.pending_gate == "approve_proposal"
    assert workflow.gate_decisions[0].decision == "auto_approve"
    assert workflow.gate_decisions[0].decided_by == "policy:auto"
    assert result.cycle.policy_version == "auto-select"


def test_read_paths_do_not_require_the_autonomy_policy(monkeypatch):
    """Listing cycles/gates must not 500 when the policy file is absent.

    The API builds a ``ResearchCycleService`` per process; it used to load the
    autonomy YAML eagerly, so ``GET /api/research/cycles`` and ``/gates`` both
    returned 500 FileNotFoundError in an image without ``config/``.
    """
    from agentic_kg.pipeline import cycle as cycle_module

    def missing_policy():
        raise FileNotFoundError("autonomy policy not found: config/research-autonomy.yaml")

    monkeypatch.setattr(cycle_module, "load_policy", missing_policy)
    service = ResearchCycleService(
        FakeCycleRepository([_gated_cycle()]), FakeRunner()
    )

    assert [cycle.cycle_id for cycle in service.list()] == ["cycle-1"]
    assert [cycle.cycle_id for cycle in service.pending_gates()] == ["cycle-1"]

    with pytest.raises(FileNotFoundError):
        _ = service.policy


def _policy_with_promotion(gate: str, *, mode: str = "auto") -> object:
    gates = {
        "select_problem": {"mode": "human"},
        "approve_proposal": {"mode": "human"},
        "review_evaluation": {"mode": "human"},
    }
    gates[gate] = {
        "mode": mode,
        "promotion": {"min_decisions": 0, "min_agreement_lower_bound": 0.0},
    }
    return parse_policy({"version": "evidence-test", "gates": gates})


async def test_auto_mode_falls_back_when_promotion_criteria_are_unmet():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    policy = parse_policy(
        {
            "version": "unmet",
            "gates": {
                "select_problem": {
                    "mode": "auto",
                    "promotion": {
                        "min_decisions": 5,
                        "min_agreement_lower_bound": 0.9,
                    },
                },
                "approve_proposal": {"mode": "human"},
                "review_evaluation": {"mode": "human"},
            },
        }
    )
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=policy,
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    workflow = result.cycle.workflow_runs[0]
    assert workflow.pending_gate == "select_problem"
    assert workflow.gate_decisions == []
    assert runner.resumes == []


async def test_auto_mode_without_promotion_criteria_is_refused():
    repo = FakeCycleRepository()
    runner = FakeRunner()
    policy = parse_policy(
        {
            "version": "no-criteria",
            "gates": {
                "select_problem": {"mode": "auto"},
                "approve_proposal": {"mode": "human"},
                "review_evaluation": {"mode": "human"},
            },
        }
    )
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=policy,
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    assert result.cycle.workflow_runs[0].pending_gate == "select_problem"
    assert runner.resumes == []


def _evaluation_state(*, abstained: bool) -> dict:
    return {
        "status": "running",
        "selected_problem_id": "p0",
        "proposal": {"problem_id": "p0", "confidence": 0.9},
        "proposal_approved": True,
        "evaluation_result": {
            "proposal_id": "p0",
            "verdict": "promising",
            "feasibility_score": 0.9,
            "provenance": {"abstained": abstained, "citations": []},
            # ADR-0014: a real Tier 1 result, so the review gate may treat the
            # verdict as evidence rather than a simulation.
            "experiment": {
                "tier": 1,
                "tier_label": "real models (brokered)",
                "real_evidence": True,
                "models_used": ["gpt-6.2-sol"],
                "usage": {"requests": 2, "cost_usd": 0.01},
            },
        },
        "evaluation_approved": False,
        "synthesis_report": None,
        "errors": [],
    }


async def test_review_evaluation_auto_is_refused_when_provenance_abstains():
    cycle = _gated_cycle()
    workflow = cycle.workflow_runs[0]
    workflow.pending_gate = "review_evaluation"
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-1"] = _evaluation_state(abstained=True)
    await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=_policy_with_promotion("review_evaluation"),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    saved = repo.cycles["cycle-1"].workflow("wf-1")
    assert saved is not None
    assert saved.pending_gate == "review_evaluation"
    assert [d for d in saved.gate_decisions if d.gate == "review_evaluation"] == []
    assert runner.resumes == []


async def test_review_evaluation_auto_proceeds_with_grounded_provenance():
    cycle = _gated_cycle()
    workflow = cycle.workflow_runs[0]
    workflow.pending_gate = "review_evaluation"
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-1"] = _evaluation_state(abstained=False)
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=_policy_with_promotion("review_evaluation"),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    saved = repo.cycles["cycle-1"].workflow("wf-1")
    assert saved is not None
    decision = saved.gate("review_evaluation")
    assert decision is not None
    assert decision.decision == "auto_approve"
    assert decision.human_decision is None
    assert decision.agreed is None
    assert result.exit_code == 0


async def test_recommendation_is_persisted_while_the_gate_is_pending():
    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=FakeCycleRepository(),
        runner=FakeRunner(),
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )
    workflow = result.cycle.workflow_runs[0]
    recommendation = workflow.pending_recommendation
    assert recommendation is not None
    assert recommendation.action == "approve"
    assert recommendation.details["problem_id"] == "p0"


async def test_human_decision_records_recommendation_and_agreement():
    cycle = _gated_cycle()
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-1"] = {
        "status": "running",
        "ranked_problems": [
            {"problem_id": "p0", "score": 0.9},
            {"problem_id": "p1", "score": 0.7},
        ],
        "selected_problem_id": None,
    }
    service = ResearchCycleService(repo, runner, policy=_policy_all_human())

    updated = await service.decide_gate(
        "cycle-1",
        "wf-1",
        gate="select_problem",
        decision="approve",
        user_id="alice",
        note="go",
        now=NOW,
    )
    decision = updated.workflow("wf-1").gate("select_problem")
    assert decision.agent_recommendation is not None
    assert decision.agent_recommendation.details["problem_id"] == "p0"
    assert decision.agent_recommendation.details["score_margin"] == 0.2
    assert decision.human_decision == "approve"
    assert decision.agreed is True
    assert decision.disagreement_reason == ""
    assert decision.cycle_id == "cycle-1"
    assert decision.workflow_run_id == "wf-1"
    assert decision.policy_version == cycle.policy_version


async def test_human_disagreement_preserves_the_free_text_reason():
    cycle = _gated_cycle()
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-1"] = {
        "status": "running",
        "ranked_problems": [{"problem_id": "p0", "score": 0.9}],
        "selected_problem_id": None,
    }
    service = ResearchCycleService(repo, runner, policy=_policy_all_human())

    updated = await service.decide_gate(
        "cycle-1",
        "wf-1",
        gate="select_problem",
        decision="reject",
        user_id="alice",
        note="wrong problem for this cycle",
        now=NOW,
    )
    decision = updated.workflow("wf-1").gate("select_problem")
    assert decision.agreed is False
    assert decision.human_decision == "reject"
    assert decision.disagreement_reason == "wrong problem for this cycle"


def _cycle_with(run_id: str, *, status: str = "running") -> ResearchCycle:
    return ResearchCycle(
        cycle_id="cycle-sync",
        namespace="canon",
        started_at="2026-10-26T03:00:00Z",
        status=status,
        trigger="manual",
        policy_version="1",
        workflow_runs=[
            CycleWorkflow(
                workflow_run_id=run_id,
                problem_id="p0",
                state="running",
                current_step="continuation",
                started_at="2026-10-26T03:00:00Z",
                updated_at="2026-10-26T03:00:00Z",
            )
        ],
    )


def test_sync_cycle_run_moves_a_running_cycle_to_the_next_gate():
    repo = FakeCycleRepository([_cycle_with("wf-1")])
    state = {
        "run_id": "wf-1",
        "status": "waiting_checkpoint",
        "current_step": "approve_proposal",
        "ranked_problems": [{"problem_id": "p0", "score": 0.9}],
        "selected_problem_id": "p0",
        "proposal": {"problem_id": "p0", "title": "t"},
        "proposal_approved": False,
    }

    updated = sync_cycle_run("wf-1", state, repo)

    assert updated == ["cycle-sync"]
    cycle = repo.get("cycle-sync")
    assert cycle.workflow_runs[0].state == "awaiting_gate"
    assert cycle.workflow_runs[0].pending_gate == "approve_proposal"
    assert cycle.status == "awaiting_gate"


async def test_running_cycle_with_a_dead_worker_is_recovered_before_the_guard():
    cycle = _cycle_with("wf-dead", status="running")
    repo = FakeCycleRepository([cycle])
    runner = FakeRunner()
    runner.states["wf-dead"] = {
        "run_id": "wf-dead",
        "status": "failed",
        "current_step": "evaluation",
        "errors": ["background execution lease expired"],
    }

    result = await run_cycle(
        config=CycleConfig(enabled=True, top_k=1),
        cycles=repo,
        runner=runner,
        policy=_policy_all_human(),
        now=NOW,
        write_json=False,
        write_neo4j=False,
    )

    assert result.skipped_reason is None
    recovered = repo.get("cycle-sync")
    assert recovered.status in ("failed", "partial")
    assert recovered.workflow_runs[0].state == "failed"
