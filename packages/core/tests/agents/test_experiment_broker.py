"""Broker auth, cap enforcement and cost accounting (ADR-0014).

These exercise the REAL broker service around a fake provider. No network, no
Google auth, no FastAPI: token signing, the ledger and the caps are the code
that runs in production.
"""

from __future__ import annotations

import json
import threading

import httpx
import pytest
from agentic_kg.agents.experiment_broker import (
    TOKEN_SECRET_PLACEHOLDER,
    AnthropicProvider,
    BrokerAuthError,
    BrokerCapExceeded,
    BrokerModelNotAllowed,
    BrokerProviderError,
    BrokerService,
    BrokerUnavailable,
    FakeProvider,
    InMemoryLedger,
    OpenAICompatibleProvider,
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
        assert service.provider.calls == []

    def test_unknown_model_is_rejected_by_the_default_price_table(self):
        provider = FakeProvider(input_tokens=1, output_tokens=1)
        service = BrokerService(
            secret=SECRET,
            provider=provider,
            ledger=InMemoryLedger(),
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        token = _token(models=["not-in-the-price-table"])
        with pytest.raises(BrokerModelNotAllowed) as exc:
            service.chat(
                token,
                model="not-in-the-price-table",
                messages=[{"role": "user", "content": "hi"}],
                caller=CALLER,
            )
        assert exc.value.code == "model_not_priced"
        assert provider.calls == []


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


class TestSigningKeyRotation:
    def test_placeholder_seed_is_never_a_signing_key(self):
        claims = RunTokenClaims(run_id="r", experiment_id="e", tier=1)
        with pytest.raises(BrokerUnavailable):
            sign_run_token(claims, TOKEN_SECRET_PLACEHOLDER)
        # A token signed with a real key cannot be verified with the seed.
        with pytest.raises(BrokerUnavailable):
            verify_run_token(_token(), TOKEN_SECRET_PLACEHOLDER, now=1_000)

    def test_broker_refuses_the_placeholder(self):
        service = BrokerService(
            secret=TOKEN_SECRET_PLACEHOLDER,
            provider=FakeProvider(),
            prices=PRICES,
            ledger=InMemoryLedger(),
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        with pytest.raises(BrokerUnavailable) as exc:
            service.chat(
                _token(),
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                caller=CALLER,
            )
        assert exc.value.code == "no_signing_secret"

    def test_previous_key_still_verifies_during_rotation(self):
        old, new = "old-signing-secret", "new-signing-secret"
        token = mint_run_token(
            run_id="run-1",
            experiment_id="exp-1",
            tier=1,
            models=[MODEL],
            datasets=[],
            caps={"max_requests": 2, "max_usd": 1.0},
            secret=old,
            now=1_000,
            ttl_seconds=600,
        )
        rotated = BrokerService(
            secret=new,
            previous_secrets=[old],
            provider=FakeProvider(input_tokens=10, output_tokens=5),
            prices=PRICES,
            ledger=InMemoryLedger(),
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        result = rotated.chat(
            token,
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            caller=CALLER,
        )
        assert result["content"] == "ok"

        # After the previous version is retired the same token is refused, so a
        # token never outlives the current-or-previous window.
        current_only = BrokerService(
            secret=new,
            provider=FakeProvider(),
            prices=PRICES,
            ledger=InMemoryLedger(),
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        with pytest.raises(BrokerAuthError) as exc:
            current_only.verify(token, caller=CALLER)
        assert exc.value.code == "token_bad_signature"


class TestDurableLedgerConcurrency:
    def test_two_broker_instances_share_one_ledger_and_cannot_both_pass(self):
        ledger = InMemoryLedger()  # stands in for the shared Neo4j store
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def broker(reply: str) -> BrokerService:
            return BrokerService(
                secret=SECRET,
                provider=FakeProvider(reply=reply, input_tokens=10, output_tokens=5),
                prices=PRICES,
                ledger=ledger,
                caller_allowlist={CALLER},
                clock=lambda: 1_000.0,
            )

        first, second = broker("first"), broker("second")

        def call(service: BrokerService) -> None:
            barrier.wait(timeout=5)
            try:
                service.chat(
                    _token(caps={"max_requests": 1, "max_usd": 1.0}),
                    model=MODEL,
                    messages=[{"role": "user", "content": "race"}],
                    caller=CALLER,
                )
                outcome = "ok"
            except BrokerCapExceeded as exc:
                outcome = exc.code
            with lock:
                outcomes.append(outcome)

        threads = [
            threading.Thread(target=call, args=(first,)),
            threading.Thread(target=call, args=(second,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert sorted(outcomes) == ["cap_requests", "ok"]

    def test_usage_is_read_from_the_shared_store(self):
        ledger = InMemoryLedger()
        one = BrokerService(
            secret=SECRET,
            provider=FakeProvider(input_tokens=10, output_tokens=5),
            prices=PRICES,
            ledger=ledger,
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        two = BrokerService(
            secret=SECRET,
            provider=FakeProvider(input_tokens=10, output_tokens=5),
            prices=PRICES,
            ledger=ledger,
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        token = _token()
        one.chat(
            token,
            model=MODEL,
            messages=[{"role": "user", "content": "hi"}],
            caller=CALLER,
        )
        # The second instance did not make the call but sees the spend: the
        # store, not the process, is the source of truth for remaining budget.
        assert two.usage(token, caller=CALLER)["requests"] == 1

    def test_out_of_cap_reservation_does_not_leave_reserved_spend(self):
        # A provider failure releases the reservation, so a later call is not
        # blocked by spend that never happened.
        ledger = InMemoryLedger()
        failing = BrokerService(
            secret=SECRET,
            provider=FakeProvider(fail=True),
            prices=PRICES,
            ledger=ledger,
            caller_allowlist={CALLER},
            clock=lambda: 1_000.0,
        )
        token = _token(caps={"max_requests": 1, "max_usd": 1.0})
        with pytest.raises(Exception):
            failing.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                caller=CALLER,
            )
        usage = ledger.get("run-1")
        assert usage.reserved_requests == 0
        assert usage.requests == 0


class TestTokenIsNotEvidence:
    def test_run_token_is_not_logged_or_returned(self, caplog):
        service = _service()
        token = _token()
        with caplog.at_level("INFO", logger="agentic_kg.agents.experiment_broker"):
            response = service.chat(
                token,
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                caller=CALLER,
            )
        assert token not in caplog.text
        assert token not in json.dumps(response)

    def test_usage_does_not_echo_the_token(self):
        service = _service()
        token = _token()
        usage = service.usage(token, caller=CALLER)
        assert token not in json.dumps(usage)


class TestOpenAIProviderRequestShape:
    def test_reasoning_model_uses_max_completion_tokens_and_omits_temperature(
        self, monkeypatch
    ):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            captured["auth"] = request.headers.get("authorization")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {
                        "prompt_tokens": 7,
                        "completion_tokens": 25,
                        "completion_tokens_details": {"reasoning_tokens": 20},
                    },
                },
            )

        monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            result = provider.chat(
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=256,
                temperature=0.0,
                timeout=5.0,
            )

        body = captured["body"]
        assert body["model"] == MODEL
        assert body["max_completion_tokens"] == 256
        assert "max_tokens" not in body
        assert "temperature" not in body
        assert body["reasoning_effort"] == "medium"
        assert captured["auth"] == "Bearer sk-test-key"
        assert result.content == "ok"
        assert result.input_tokens == 7
        # Reasoning tokens are reported inside completion_tokens, so they are
        # charged as output tokens.
        assert result.output_tokens == 25

    def test_reasoning_response_with_null_content_and_details(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": None}, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 5,
                        "completion_tokens": 40,
                        "completion_tokens_details": {"reasoning_tokens": 35},
                    },
                },
            )

        monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            result = provider.chat(
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=256,
                temperature=0.0,
                timeout=5.0,
            )

        assert result.content == ""
        assert result.input_tokens == 5
        # Reasoning tokens are inside completion_tokens, so the total is charged.
        assert result.output_tokens == 40

    def test_reasoning_usage_without_completion_total_charges_details(
        self, monkeypatch
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {
                        "prompt_tokens": 5,
                        "completion_tokens_details": {"reasoning_tokens": 12},
                    },
                },
            )

        monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            result = provider.chat(
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=256,
                temperature=0.0,
                timeout=5.0,
            )

        assert result.output_tokens == 12

    def test_list_content_parts_are_flattened(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": [
                                    {"type": "text", "text": "o"},
                                    {"type": "output_text", "text": "k"},
                                ]
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

        monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            result = provider.chat(
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=16,
                temperature=0.0,
                timeout=5.0,
            )

        assert result.content == "ok"

    def test_invalid_reasoning_effort_is_a_provider_error(self, monkeypatch):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={})

        monkeypatch.setenv("LLM_REASONING_EFFORT", "extreme")
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            with pytest.raises(BrokerProviderError) as exc:
                provider.chat(
                    model=MODEL,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=16,
                    temperature=0.0,
                    timeout=5.0,
                )

        assert exc.value.code == "provider_config_error"
        assert "reasoning effort" in str(exc.value)
        assert calls == []

    def test_non_reasoning_effort_keeps_temperature(self, monkeypatch):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

        monkeypatch.setenv("LLM_REASONING_EFFORT", "none")
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            provider.chat(
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=16,
                temperature=0.2,
                timeout=5.0,
            )

        body = captured["body"]
        assert body["reasoning_effort"] == "none"
        assert body["temperature"] == 0.2
        assert body["max_completion_tokens"] == 16
        assert "max_tokens" not in body

    def test_chat_error_excerpt_is_truncated_and_sanitised(self, monkeypatch):
        secret = "sk-live-super-secret-value"
        long_message = (
            "Unsupported parameter: max_tokens. " + ("x" * 600) + f" key={secret}"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": long_message,
                        "code": "unsupported_parameter",
                    }
                },
            )

        monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(api_key=secret, http_client=http)
            with pytest.raises(BrokerProviderError) as exc:
                provider.chat(
                    model=MODEL,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=256,
                    temperature=0.0,
                    timeout=5.0,
                )

        message = str(exc.value)
        excerpt = message.split(": ", 1)[1]
        assert exc.value.code == "provider_http_error"
        assert "provider chat failed (400)" in message
        assert "code=unsupported_parameter" in excerpt
        assert "Unsupported parameter: max_tokens" in excerpt
        assert excerpt.endswith("...")
        assert len(excerpt) <= 300
        assert secret not in message
        assert "Authorization" not in message
        assert "Bearer" not in message

    def test_embeddings_error_includes_excerpt(self):
        secret = "sk-embed-secret-value"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={
                    "error": {
                        "message": "Incorrect API key provided",
                        "code": "invalid_api_key",
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(api_key=secret, http_client=http)
            with pytest.raises(BrokerProviderError) as exc:
                provider.embed(model=EMBED, texts=["a"], timeout=5.0)

        message = str(exc.value)
        assert "provider embeddings failed (401)" in message
        assert "code=invalid_api_key" in message
        assert "Incorrect API key provided" in message
        assert secret not in message

    def test_broker_charges_reasoning_completion_tokens(self, monkeypatch):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {
                        "prompt_tokens": 7,
                        "completion_tokens": 120,
                        "completion_tokens_details": {"reasoning_tokens": 100},
                    },
                },
            )

        monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = OpenAICompatibleProvider(
                api_key="sk-test-key", http_client=http
            )
            service = BrokerService(
                secret=SECRET,
                provider=provider,
                prices=PRICES,
                ledger=InMemoryLedger(),
                caller_allowlist={CALLER},
                clock=lambda: 1_000.0,
            )
            result = service.chat(
                _token(),
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=256,
                caller=CALLER,
            )

        assert captured["body"]["max_completion_tokens"] == 256
        assert result["usage"]["output_tokens"] == 120
        expected = (7 * 10.0 + 120 * 20.0) / 1_000_000.0
        assert result["usage"]["cost_usd"] == pytest.approx(expected)


class TestAnthropicProviderErrors:
    def test_error_excerpt_is_included_and_sanitised(self):
        secret = "sk-ant-secret-value"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "max_tokens: must be positive",
                    },
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            provider = AnthropicProvider(api_key=secret, http_client=http)
            with pytest.raises(BrokerProviderError) as exc:
                provider.chat(
                    model="claude-sonnet-5-5",
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=64,
                    temperature=0.0,
                    timeout=5.0,
                )

        message = str(exc.value)
        assert "provider chat failed (400)" in message
        assert "code=invalid_request_error" in message
        assert "max_tokens: must be positive" in message
        assert secret not in message
