"""Broker auth, cap enforcement and cost accounting (ADR-0014).

These exercise the REAL broker service around a fake provider. No network, no
Google auth, no FastAPI: token signing, the ledger and the caps are the code
that runs in production.
"""

from __future__ import annotations

import json

import pytest
from agentic_kg.agents.experiment_broker import (
    BrokerAuthError,
    BrokerCapExceeded,
    BrokerModelNotAllowed,
    BrokerService,
    BrokerUnavailable,
    FakeProvider,
    InMemoryLedger,
    RunTokenClaims,
    mint_run_token,
    sign_run_token,
    verify_run_token,
)

SECRET = "test-signing-secret"
MODEL = "gpt-6.2-sol"
EMBED = "text-embedding-3-small"
CALLER = "agentic-kg-experiment-staging@example.test"

PRICES = {
    MODEL: {"input": 10.0, "output": 20.0},
    EMBED: {"input": 1.0, "output": 0.0},
}


def _service(**kwargs) -> BrokerService:
    kwargs.setdefault("provider", FakeProvider(input_tokens=10, output_tokens=5))
    kwargs.setdefault("prices", PRICES)
    kwargs.setdefault("ledger", InMemoryLedger())
    kwargs.setdefault("caller_allowlist", {CALLER})
    kwargs.setdefault("clock", lambda: 1_000.0)
    return BrokerService(secret=SECRET, **kwargs)


def _token(*, models=None, caps=None, run_id="run-1", ttl=600, now=1_000):
    return mint_run_token(
        run_id=run_id,
        experiment_id="exp-1",
        tier=1,
        models=models or [MODEL, EMBED],
        datasets=[],
        caps=caps
        or {
            "max_requests": 10,
            "max_input_tokens": 10_000,
            "max_output_tokens": 10_000,
            "max_usd": 1.0,
            "wall_clock_seconds": 600,
        },
        secret=SECRET,
        now=now,
        ttl_seconds=ttl,
    )


class TestRunToken:
    def test_round_trip(self):
        token = _token()
        claims = verify_run_token(token, SECRET, now=1_000)
        assert claims.run_id == "run-1"
        assert claims.experiment_id == "exp-1"
        assert claims.tier == 1
        assert claims.caps.max_requests == 10

    def test_tampered_payload_is_rejected(self):
        token = _token()
        head, payload, signature = token.split(".")
        # Flip a character in the payload without re-signing.
        flipped = payload[:-1] + ("A" if payload[-1] != "A" else "B")
        with pytest.raises(BrokerAuthError) as exc:
            verify_run_token(f"{head}.{flipped}.{signature}", SECRET, now=1_000)
        assert exc.value.code == "token_bad_signature"

    def test_wrong_secret_is_rejected(self):
        with pytest.raises(BrokerAuthError):
            verify_run_token(_token(), "another-secret", now=1_000)

    def test_expired_token_is_rejected(self):
        token = _token(ttl=10, now=1_000)
        with pytest.raises(BrokerAuthError) as exc:
            verify_run_token(token, SECRET, now=1_011)
        assert exc.value.code == "token_expired"

    def test_malformed_token_is_rejected(self):
        with pytest.raises(BrokerAuthError):
            verify_run_token("not-a-token", SECRET, now=1_000)

    def test_missing_secret_is_unavailable(self):
        with pytest.raises(BrokerUnavailable):
            sign_run_token(
                RunTokenClaims(run_id="r", experiment_id="e", tier=1), ""
            )


class TestBrokerAuth:
    def test_wrong_caller_is_refused(self):
        service = _service()
        with pytest.raises(BrokerAuthError) as exc:
            service.chat(
                _token(),
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                caller="someone-else@example.test",
            )
        assert exc.value.code == "caller_not_allowed"

    def test_model_not_on_allow_list_is_refused(self):
        service = _service()
        token = _token(models=[EMBED])
        with pytest.raises(BrokerModelNotAllowed):
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                caller=CALLER,
            )

    def test_unpriced_model_is_refused(self):
        service = _service()
        token = _token(models=["mystery-model"])
        with pytest.raises(BrokerModelNotAllowed) as exc:
            service.chat(
                token,
                model="mystery-model",
                messages=[{"role": "user", "content": "hi"}],
                caller=CALLER,
            )
        assert exc.value.code == "model_not_priced"


class TestCaps:
    def test_request_cap_is_enforced(self):
        service = _service()
        token = _token(caps={"max_requests": 1})
        service.chat(
            token,
            model=MODEL,
            messages=[{"role": "user", "content": "one"}],
            caller=CALLER,
        )
        with pytest.raises(BrokerCapExceeded) as exc:
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "two"}],
                caller=CALLER,
            )
        assert exc.value.code == "cap_requests"

    def test_input_token_cap_is_enforced(self):
        service = _service(
            provider=FakeProvider(input_tokens=10_000, output_tokens=1)
        )
        token = _token(caps={"max_input_tokens": 100})
        with pytest.raises(BrokerCapExceeded) as exc:
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "a" * 2_000}],
                caller=CALLER,
            )
        assert exc.value.code in {"cap_input_tokens", "cap_usd"}

    def test_output_token_cap_is_enforced_after_a_crossing_call(self):
        # The pre-call projection is small, so the first call is allowed and
        # crosses the cap; the run is then refused.
        service = _service(
            provider=FakeProvider(input_tokens=1, output_tokens=10_000)
        )
        token = _token(caps={"max_output_tokens": 100, "max_usd": 100.0})
        service.chat(
            token,
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1,
            caller=CALLER,
        )
        with pytest.raises(BrokerCapExceeded) as exc:
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "again"}],
                max_tokens=1,
                caller=CALLER,
            )
        assert exc.value.code in {"cap_output_tokens", "cap_already_exceeded"}

    def test_usd_cap_is_enforced(self):
        service = _service(
            provider=FakeProvider(input_tokens=1_000_000, output_tokens=1_000_000)
        )
        token = _token(caps={"max_usd": 0.01})
        with pytest.raises(BrokerCapExceeded) as exc:
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "a" * 4_000}],
                max_tokens=64,
                caller=CALLER,
            )
        assert exc.value.code == "cap_usd"

    def test_wall_clock_cap_is_enforced(self):
        clock = {"now": 1_000.0}
        service = _service(clock=lambda: clock["now"])
        token = _token(caps={"wall_clock_seconds": 30})
        clock["now"] = 1_100.0
        with pytest.raises(BrokerCapExceeded) as exc:
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "late"}],
                caller=CALLER,
            )
        assert exc.value.code == "cap_wall_clock"

    def test_server_caps_narrow_the_token(self):
        service = _service(
            server_caps={
                "max_requests": 1,
                "max_input_tokens": 10_000,
                "max_output_tokens": 10_000,
                "max_usd": 10.0,
                "wall_clock_seconds": 600,
            }
        )
        token = _token(caps={"max_requests": 100})
        service.chat(
            token,
            model=MODEL,
            messages=[{"role": "user", "content": "one"}],
            caller=CALLER,
        )
        with pytest.raises(BrokerCapExceeded) as exc:
            service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "two"}],
                caller=CALLER,
            )
        assert exc.value.code == "cap_requests"


class TestAccounting:
    def test_chat_and_embed_usage_and_cost(self):
        service = _service(
            provider=FakeProvider(input_tokens=1_000, output_tokens=500)
        )
        token = _token()
        service.chat(
            token,
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            caller=CALLER,
        )
        service.embed(token, model=EMBED, input=["a", "b"], caller=CALLER)
        usage = service.usage(token, caller=CALLER)
        assert usage["requests"] == 2
        assert usage["input_tokens"] == 2_000
        assert usage["output_tokens"] == 500
        assert usage["embeddings"] == 2
        expected = (
            (1_000 * 10.0 + 500 * 20.0) / 1_000_000.0  # chat at MODEL prices
            + (1_000 * 1.0) / 1_000_000.0  # embedding at EMBED prices
        )
        assert usage["cost_usd"] == pytest.approx(expected)
        assert set(usage["models"]) == {MODEL, EMBED}

    def test_usage_is_per_run(self):
        service = _service()
        service.chat(
            _token(run_id="a"),
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            caller=CALLER,
        )
        assert service.usage(_token(run_id="a"), caller=CALLER)["requests"] == 1
        assert service.usage(_token(run_id="b"), caller=CALLER)["requests"] == 0

    def test_cost_uses_the_configured_price_table(self):
        service = _service(
            provider=FakeProvider(input_tokens=1_000_000, output_tokens=0)
        )
        usage = service.chat(
            _token(),
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            caller=CALLER,
        )["usage"]
        assert usage["cost_usd"] == pytest.approx(10.0)

    def test_logging_does_not_include_prompt_content(self, caplog):
        service = _service()
        secret_prompt = "MY-SECRET-PROMPT-CONTENT"
        with caplog.at_level("INFO", logger="agentic_kg.agents.experiment_broker"):
            service.chat(
                _token(),
                model=MODEL,
                messages=[{"role": "user", "content": secret_prompt}],
                caller=CALLER,
            )
        assert secret_prompt not in caplog.text
        assert "broker call" in caplog.text
        # The log line still names the run, model and cost.
        payload = json.dumps([record.getMessage() for record in caplog.records])
        assert "run-1" in payload and MODEL in payload
