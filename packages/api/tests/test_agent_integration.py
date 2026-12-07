"""
Integration tests for agent workflow API endpoints.

Tests the full flow: API router → WorkflowRunner → state management,
with mocked LLM and Neo4j but real FastAPI + runner wiring.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from agentic_kg.agents.schemas import WorkflowStatus, WorkflowSummary
from agentic_kg_api.main import app
from agentic_kg_api.routers import agents
from fastapi.testclient import TestClient


@pytest.fixture
def mock_runner():
    """Create a mock WorkflowRunner."""
    runner = AsyncMock()
    # The API uses the asynchronous entry points: create + dispatch, and
    # persist decision + dispatch. A mock that only implements the old
    # synchronous names would hide a router that still blocks.
    runner.start_workflow_async = AsyncMock(return_value=("test-run-001", False))
    runner.submit_checkpoint = AsyncMock(
        return_value=(
            {
                "run_id": "test-run-001",
                "status": "running",
                "current_step": "continuation",
                "ranked_problems": [{"problem_id": "p1", "score": 0.9}],
                "selected_problem_id": "p1",
                "proposal": None,
                "evaluation_result": None,
                "synthesis_report": None,
                "messages": [],
                "errors": [],
            },
            False,
        )
    )
    runner.expire_stale_leases = AsyncMock(return_value=[])
    runner.get_run_metadata = MagicMock(
        return_value={
            "run_id": "test-run-001",
            "created_at": "2025-01-01T00:00:00Z",
            "updated_at": "2025-01-01T00:00:01Z",
            "step_started_at": "2025-01-01T00:00:01Z",
        }
    )
    runner.get_status = AsyncMock(
        return_value=WorkflowSummary(
            run_id="test-run-001",
            status=WorkflowStatus.RUNNING,
            current_step="ranking",
            created_at="2025-01-01T00:00:00Z",
            updated_at="2025-01-01T00:00:01Z",
        )
    )
    runner.get_last_error = MagicMock(return_value="")
    _list_row = {
        "run_id": "test-run-001",
        "status": "running",
        "current_step": "ranking",
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:01Z",
    }
    runner.list_workflows = MagicMock(return_value=[_list_row])
    runner.sweep_and_list_workflows = AsyncMock(return_value=[_list_row])
    runner.get_state = AsyncMock(
        return_value={
            "run_id": "test-run-001",
            "status": "awaiting_checkpoint",
            "current_step": "select_problem",
            "ranked_problems": [
                {"problem_id": "p1", "score": 0.9, "rationale": "High impact"}
            ],
            "selected_problem_id": None,
            "proposal": None,
            "evaluation_result": None,
            "synthesis_report": None,
            "messages": [],
            "errors": [],
        }
    )
    runner.get_workflow_snapshot = AsyncMock(
        return_value=(
            runner.get_state.return_value,
            {
                "run_id": "test-run-001",
                "created_at": "2025-01-01T00:00:00Z",
                "updated_at": "2025-01-01T00:00:01Z",
                "step_started_at": "2025-01-01T00:00:01Z",
                "error": "",
            },
        )
    )
    runner.resume_workflow = AsyncMock(
        return_value={
            "run_id": "test-run-001",
            "status": "running",
            "current_step": "continuation",
            "ranked_problems": [{"problem_id": "p1", "score": 0.9}],
            "selected_problem_id": "p1",
            "proposal": None,
            "evaluation_result": None,
            "synthesis_report": None,
            "messages": [],
            "errors": [],
        }
    )
    runner.cancel_workflow = AsyncMock()
    return runner


@pytest.fixture
def client_with_runner(mock_runner):
    """Create a test client with a mock runner wired in."""
    agents.set_workflow_runner(mock_runner)
    yield TestClient(app)
    agents.set_workflow_runner(None)


class TestStartWorkflow:
    def test_start_workflow_success(self, client_with_runner, mock_runner):
        resp = client_with_runner.post(
            "/api/agents/workflows",
            json={"topic_filter": "topic-uuid-nlp"},
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["run_id"] == "test-run-001"
        assert data["status"] == "running"
        assert "websocket_url" in data
        mock_runner.start_workflow_async.assert_awaited_once()

    def test_start_workflow_default_params(self, client_with_runner, mock_runner):
        resp = client_with_runner.post("/api/agents/workflows", json={})
        assert resp.status_code == 202
        mock_runner.start_workflow_async.assert_awaited_once_with(
            topic_filter=None,
            status_filter=None,
            max_problems=20,
            min_confidence=0.3,
            tag=None,
        )

    def test_start_workflow_reports_a_failed_run(self, client_with_runner, mock_runner):
        """A run that fails before the first gate must not be reported running."""
        mock_runner.get_status.return_value = WorkflowSummary(
            run_id="test-run-001",
            status=WorkflowStatus.FAILED,
            current_step="ranking",
            created_at="2025-01-01T00:00:00Z",
            updated_at="2025-01-01T00:00:01Z",
        )
        resp = client_with_runner.post("/api/agents/workflows", json={})
        assert resp.status_code == 202
        assert resp.json()["status"] == "failed"

    def test_start_workflow_runner_unavailable(self):
        agents.set_workflow_runner(None)
        client = TestClient(app)
        resp = client.post("/api/agents/workflows", json={})
        assert resp.status_code == 503


class TestListWorkflows:
    def test_list_workflows(self, client_with_runner, mock_runner):
        resp = client_with_runner.get("/api/agents/workflows")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["run_id"] == "test-run-001"
        assert data[0]["status"] == "running"


class TestGetWorkflow:
    def test_get_workflow_state(self, client_with_runner, mock_runner):
        resp = client_with_runner.get("/api/agents/workflows/test-run-001")
        assert resp.status_code == 200
        data = resp.json()
        assert data["run_id"] == "test-run-001"
        assert data["current_step"] == "select_problem"
        assert len(data["ranked_problems"]) == 1

    def test_get_workflow_includes_metadata_failure_message(
        self, client_with_runner, mock_runner
    ):
        state, metadata = mock_runner.get_workflow_snapshot.return_value
        mock_runner.get_workflow_snapshot.return_value = (
            state,
            {
                **metadata,
                "error": "OpenAI extraction failed: model not found",
            },
        )
        resp = client_with_runner.get("/api/agents/workflows/test-run-001")
        assert resp.status_code == 200
        assert resp.json()["errors"] == [
            "OpenAI extraction failed: model not found"
        ]

    def test_get_workflow_not_found(self, client_with_runner, mock_runner):
        mock_runner.get_workflow_snapshot.side_effect = KeyError("not found")
        resp = client_with_runner.get("/api/agents/workflows/nonexistent")
        assert resp.status_code == 404

    def test_get_workflow_internal_error_is_500(self, client_with_runner, mock_runner):
        """A non-KeyError failure is a genuine server fault, not a missing
        workflow — it must not be masked as 404 (issue #76)."""
        mock_runner.get_workflow_snapshot.side_effect = RuntimeError("boom")
        resp = client_with_runner.get("/api/agents/workflows/test-run-001")
        assert resp.status_code == 500


class TestSubmitCheckpoint:
    def test_approve_checkpoint(self, client_with_runner, mock_runner):
        resp = client_with_runner.post(
            "/api/agents/workflows/test-run-001/checkpoints/select_problem",
            json={
                "decision": "approve",
                "feedback": "Looks good",
                "edited_data": {"problem_id": "p1"},
            },
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["selected_problem_id"] == "p1"
        mock_runner.submit_checkpoint.assert_awaited_once()

    def test_reject_checkpoint(self, client_with_runner, mock_runner):
        resp = client_with_runner.post(
            "/api/agents/workflows/test-run-001/checkpoints/approve_proposal",
            json={"decision": "reject", "feedback": "Not feasible"},
        )
        assert resp.status_code == 202

    def test_submit_checkpoint_to_nonexistent_workflow(
        self, client_with_runner, mock_runner
    ):
        """Issue #76: a checkpoint against an unknown id must 404, not be
        accepted against a phantom workflow."""
        mock_runner.submit_checkpoint.side_effect = KeyError("not found")
        resp = client_with_runner.post(
            "/api/agents/workflows/nonexistent-run/checkpoints/select_problem",
            json={"decision": "approve", "feedback": "Test feedback"},
        )
        assert resp.status_code == 404


class TestCancelWorkflow:
    def test_cancel_workflow(self, client_with_runner, mock_runner):
        resp = client_with_runner.delete("/api/agents/workflows/test-run-001")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "cancelled"
        mock_runner.cancel_workflow.assert_awaited_once_with("test-run-001")

    def test_cancel_workflow_not_found(self, client_with_runner, mock_runner):
        mock_runner.cancel_workflow.side_effect = KeyError("not found")
        resp = client_with_runner.delete("/api/agents/workflows/nonexistent")
        assert resp.status_code == 404
