"""The durable broker ledger (ADR-0014 amendment).

The real atomic behaviour is exercised against Neo4j by
``tests/integration/test_experiment_ledger_neo4j.py`` (testcontainers). These
unit tests pin the properties that make it atomic without a database: the
reserve is one Cypher statement that tests every cap and increments in the same
transaction, and the Python cap predicate agrees with the broker's.
"""

from __future__ import annotations

import re

from agentic_kg.agents.experiment_broker import (
    BrokerCaps,
    Reservation,
    Usage,
    cap_violation,
)
from agentic_kg.agents.experiment_ledger import (
    _GET,
    _RELEASE,
    _RESERVE,
    _SETTLE,
    LABEL_EXPERIMENT_LEDGER,
    Neo4jLedger,
)

CAPS = BrokerCaps(
    max_requests=2,
    max_input_tokens=100,
    max_output_tokens=100,
    max_usd=1.0,
    wall_clock_seconds=600,
)


def test_reserve_is_a_single_check_and_increment():
    # The cap check and the increment are in one transaction; a read followed
    # by a separate write would let two broker instances both pass.
    assert "FOREACH" in _RESERVE
    assert "SET l.revision = coalesce(l.revision, 0) + 1" in _RESERVE
    for reason in (
        "cap_already_exceeded",
        "cap_requests",
        "cap_input_tokens",
        "cap_output_tokens",
        "cap_usd",
    ):
        assert reason in _RESERVE
    # It counts settled + already-reserved spend.
    assert "coalesce(l.reserved_requests, 0)" in _RESERVE
    assert "coalesce(l.requests, 0)" in _RESERVE


def test_settle_reconciles_the_reservation():
    assert "reserved_requests" in _SETTLE
    assert "coalesce(l.requests, 0) + $actual_req" in _SETTLE
    assert "l.over_cap" in _SETTLE
    assert "reserved_requests" in _RELEASE
    assert "LIMIT 1" in _GET


def test_settle_and_release_do_not_use_two_argument_cypher_max():
    # Neo4j's max() is an aggregating function taking one argument. A scalar
    # max(0, x) is a runtime Cypher error: the release path swallowed it, and
    # settle (reached only once a provider call succeeded) surfaced it as a
    # bare 500 on the broker chat route.
    for name, query in (("_SETTLE", _SETTLE), ("_RELEASE", _RELEASE)):
        assert not re.search(r"\bmax\s*\([^)]*,", query), (
            f"{name} calls max() with more than one argument"
        )
        assert "CASE WHEN" in query


def test_ledger_label_is_app_namespace():
    assert LABEL_EXPERIMENT_LEDGER == "Canon__ExperimentLedger"
    assert LABEL_EXPERIMENT_LEDGER.startswith("Canon__")


def test_reserve_uid_is_namespaced_per_run():
    ledger = Neo4jLedger(repository=object(), namespace="staging")
    assert ledger._uid("run-1") == "staging\x1frun-1"
    assert ledger._uid("run-1") != ledger._uid("run-2")


def test_shared_cap_predicate_counts_reserved_spend():
    usage = Usage(requests=1, reserved_requests=1)
    assert (
        cap_violation(
            usage, CAPS, Reservation(model="m", requests=1)
        )
        == "cap_requests"
    )
    usage = Usage(cost_usd=0.6, reserved_cost_usd=0.3)
    assert (
        cap_violation(
            usage, CAPS, Reservation(model="m", requests=1, cost_usd=0.2)
        )
        == "cap_usd"
    )
    assert (
        cap_violation(
            Usage(over_cap=True), CAPS, Reservation(model="m")
        )
        == "cap_already_exceeded"
    )
