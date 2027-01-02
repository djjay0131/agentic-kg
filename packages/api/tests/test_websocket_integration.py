"""
Integration tests for WebSocket infrastructure.

Tests connection management, message broadcast, and disconnect handling.
"""

from unittest.mock import AsyncMock

import pytest
from agentic_kg.app_users import InMemoryUserStore
from agentic_kg_api import iap
from agentic_kg_api.authorisation import set_user_store
from agentic_kg_api.config import reset_api_config
from agentic_kg_api.websocket import ConnectionManager, ws_manager
from starlette.websockets import WebSocketDisconnect

from .iap_test_support import AUDIENCE, KID, make_signer, make_token

PUBLIC_PEM, SIGNER = make_signer()
WS_URL = "/api/agents/ws/workflows/test-reconnect"


@pytest.fixture
def manager():
    return ConnectionManager()


@pytest.fixture
def mock_ws():
    ws = AsyncMock()
    ws.send_json = AsyncMock()
    return ws


class TestConnectionManager:
    @pytest.mark.asyncio
    async def test_connect_and_disconnect(self, manager, mock_ws):
        await manager.connect(mock_ws, "run-1")
        assert manager.has_connections("run-1")
        manager.disconnect(mock_ws, "run-1")
        assert not manager.has_connections("run-1")

    @pytest.mark.asyncio
    async def test_broadcast(self, manager, mock_ws):
        await manager.connect(mock_ws, "run-1")
        await manager.broadcast("run-1", {"type": "test"})
        mock_ws.send_json.assert_awaited_once_with({"type": "test"})

    @pytest.mark.asyncio
    async def test_broadcast_no_connections(self, manager):
        # Should not raise
        await manager.broadcast("no-such-run", {"type": "test"})

    @pytest.mark.asyncio
    async def test_broadcast_cleans_broken_connections(self, manager):
        ws_good = AsyncMock()
        ws_bad = AsyncMock()
        ws_bad.send_json.side_effect = Exception("closed")

        await manager.connect(ws_good, "run-1")
        await manager.connect(ws_bad, "run-1")
        await manager.broadcast("run-1", {"type": "test"})

        # ws_bad should be removed
        assert manager.has_connections("run-1")
        # Only ws_good should remain
        assert len(manager._connections["run-1"]) == 1

    @pytest.mark.asyncio
    async def test_multiple_runs(self, manager):
        ws1 = AsyncMock()
        ws2 = AsyncMock()
        await manager.connect(ws1, "run-1")
        await manager.connect(ws2, "run-2")

        await manager.broadcast("run-1", {"msg": "a"})
        ws1.send_json.assert_awaited_once_with({"msg": "a"})
        ws2.send_json.assert_not_awaited()


class TestSendHelpers:
    @pytest.mark.asyncio
    async def test_send_step_update(self, manager, mock_ws):
        await manager.connect(mock_ws, "run-1")
        await manager.send_step_update("run-1", step="ranking", status="completed")
        mock_ws.send_json.assert_awaited_once()
        msg = mock_ws.send_json.call_args[0][0]
        assert msg["type"] == "step_update"
        assert msg["step"] == "ranking"

    @pytest.mark.asyncio
    async def test_send_checkpoint(self, manager, mock_ws):
        await manager.connect(mock_ws, "run-1")
        await manager.send_checkpoint("run-1", "select_problem", {"problems": []})
        msg = mock_ws.send_json.call_args[0][0]
        assert msg["type"] == "checkpoint"
        assert msg["checkpoint_type"] == "select_problem"

    @pytest.mark.asyncio
    async def test_send_error(self, manager, mock_ws):
        await manager.connect(mock_ws, "run-1")
        await manager.send_error("run-1", "something failed")
        msg = mock_ws.send_json.call_args[0][0]
        assert msg["type"] == "error"
        assert msg["error"] == "something failed"

    @pytest.mark.asyncio
    async def test_send_complete(self, manager, mock_ws):
        await manager.connect(mock_ws, "run-1")
        await manager.send_complete("run-1", {"total_steps": 7})
        msg = mock_ws.send_json.call_args[0][0]
        assert msg["type"] == "complete"


class TestEventBus:
    @pytest.mark.asyncio
    async def test_event_bus_emit(self):
        from agentic_kg.agents.events import (
            WorkflowEvent,
            WorkflowEventBus,
            WorkflowEventType,
        )

        bus = WorkflowEventBus()
        received = []

        async def handler(event):
            received.append(event)

        bus.subscribe(handler)
        event = WorkflowEvent(
            event_type=WorkflowEventType.STEP_COMPLETED,
            run_id="run-1",
            step="ranking",
        )
        await bus.emit(event)
        assert len(received) == 1
        assert received[0].step == "ranking"

    @pytest.mark.asyncio
    async def test_event_bus_handler_error_doesnt_propagate(self):
        from agentic_kg.agents.events import (
            WorkflowEvent,
            WorkflowEventBus,
            WorkflowEventType,
        )

        bus = WorkflowEventBus()

        async def bad_handler(event):
            raise RuntimeError("oops")

        bus.subscribe(bad_handler)
        event = WorkflowEvent(
            event_type=WorkflowEventType.STEP_COMPLETED,
            run_id="run-1",
            step="ranking",
        )
        # Should not raise
        await bus.emit(event)

    @pytest.mark.asyncio
    async def test_event_bus_unsubscribe(self):
        from agentic_kg.agents.events import (
            WorkflowEvent,
            WorkflowEventBus,
            WorkflowEventType,
        )

        bus = WorkflowEventBus()
        received = []

        async def handler(event):
            received.append(event)

        bus.subscribe(handler)
        bus.unsubscribe(handler)
        await bus.emit(
            WorkflowEvent(
                event_type=WorkflowEventType.STEP_COMPLETED,
                run_id="x",
                step="y",
            )
        )
        assert len(received) == 0


@pytest.fixture
def iap_mode(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "iap")
    monkeypatch.setenv("IAP_AUDIENCE", AUDIENCE)
    reset_api_config()
    iap.reset_iap_key_cache()
    monkeypatch.setattr(iap, "_fetch_iap_keys", lambda: {KID: PUBLIC_PEM})
    yield
    reset_api_config()
    iap.reset_iap_key_cache()


def _seed_users() -> InMemoryUserStore:
    store = InMemoryUserStore()
    store.add_user("viewer@vt.edu", "viewer", actor="bootstrap")
    disabled = store.add_user("disabled@vt.edu", "viewer", actor="bootstrap")
    store.update_user(disabled.email, actor="admin@vt.edu", status="disabled")
    set_user_store(store)
    return store


def _auth(email: str) -> dict[str, str]:
    return {"x-goog-iap-jwt-assertion": make_token(SIGNER, email=email)}


class TestWebSocketEndpointAuthorisation:
    def test_connect_disconnect_and_reconnect(self, client):
        for _ in range(2):
            with client.websocket_connect(WS_URL) as ws:
                ws.send_text("ping")
                assert ws.receive_json() == {"type": "pong"}
        assert not ws_manager.has_connections("test-reconnect")

    def test_refused_connect_without_identity_closes_1008(self, client, iap_mode):
        _seed_users()
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(WS_URL):
                pass
        assert exc_info.value.code == 1008

    def test_refused_connect_for_unauthorised_user_closes_1008(self, client, iap_mode):
        _seed_users()
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(WS_URL, headers=_auth("stranger@example.com")):
                pass
        assert exc_info.value.code == 1008
        assert "not_authorised" in exc_info.value.reason

    def test_disabled_user_is_refused_on_websocket(self, client, iap_mode):
        _seed_users()
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(WS_URL, headers=_auth("disabled@vt.edu")):
                pass
        assert exc_info.value.code == 1008

    def test_authorised_viewer_can_connect_and_reconnect(self, client, iap_mode):
        _seed_users()
        headers = _auth("viewer@vt.edu")
        for _ in range(2):
            with client.websocket_connect(WS_URL, headers=headers) as ws:
                ws.send_text("ping")
                assert ws.receive_json() == {"type": "pong"}

    def test_machine_caller_may_read_the_websocket(self, client, iap_mode):
        _seed_users()
        headers = {"Authorization": "Bearer staging-id-token"}
        with client.websocket_connect(WS_URL, headers=headers) as ws:
            ws.send_text("ping")
            assert ws.receive_json() == {"type": "pong"}
