"""The broker ledger against a real Neo4j (testcontainers).

These run only where Docker is available (the integration-tests workflow), not
in the unit suite. They prove the property the in-memory ledger can only model:
two ledger handles over one database cannot both pass a cap for the same run.
"""

from __future__ import annotations

import threading

import pytest
from agentic_kg.agents.experiment_broker import (
    BrokerCapExceeded,
    BrokerCaps,
    Reservation,
)
from agentic_kg.agents.experiment_ledger import Neo4jLedger

CAPS = BrokerCaps(
    max_requests=5,
    max_input_tokens=1_000,
    max_output_tokens=1_000,
    max_usd=1.0,
    wall_clock_seconds=600,
)

pytestmark = pytest.mark.integration


def test_concurrent_reservations_cannot_both_pass(neo4j_repository):
    ledgers = [
        Neo4jLedger(neo4j_repository, namespace="test-broker-ledger"),
        Neo4jLedger(neo4j_repository, namespace="test-broker-ledger"),
    ]
    workers = 8
    barrier = threading.Barrier(workers)
    outcomes: list[str] = []
    lock = threading.Lock()

    def attempt(index: int) -> None:
        ledger = ledgers[index % 2]
        barrier.wait(timeout=10)
        try:
            ledger.reserve(
                "TEST_ledger_race",
                caps=CAPS,
                reservation=Reservation(model="m"),
                now=1_000.0,
            )
            outcome = "ok"
        except BrokerCapExceeded as exc:
            outcome = exc.code
        with lock:
            outcomes.append(outcome)

    threads = [
        threading.Thread(target=attempt, args=(i,)) for i in range(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert outcomes.count("ok") == CAPS.max_requests
    assert all(code == "cap_requests" for code in outcomes if code != "ok")


def test_settle_reconciles_and_persists(neo4j_repository):
    ledger = Neo4jLedger(neo4j_repository, namespace="test-broker-ledger")
    reservation = Reservation(
        model="m", input_tokens=10, output_tokens=10, cost_usd=0.02
    )
    ledger.reserve(
        "TEST_ledger_settle", caps=CAPS, reservation=reservation, now=1_000.0
    )
    usage = ledger.settle(
        "TEST_ledger_settle",
        caps=CAPS,
        reservation=reservation,
        actual=Reservation(
            model="m", input_tokens=8, output_tokens=4, cost_usd=0.01
        ),
        now=1_001.0,
    )
    assert usage.requests == 1
    assert usage.input_tokens == 8
    assert usage.output_tokens == 4
    assert usage.reserved_requests == 0
    # A second handle reads the same settled usage.
    other = Neo4jLedger(neo4j_repository, namespace="test-broker-ledger")
    assert other.get("TEST_ledger_settle").requests == 1
