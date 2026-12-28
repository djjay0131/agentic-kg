"""A durable, atomic per-run ledger for the experiment broker (ADR-0014).

The broker used to keep its ledger in process memory, so the cap was only
authoritative while exactly one API instance was serving. The API is a
multi-instance Cloud Run service: two instances could each spend the full cap
for one run, and a restart forgot the spend entirely.

This ledger stores one ``:Canon__ExperimentLedger`` node per run in the same
application namespace as ``:Canon__AgentRun`` (never canonical graph content,
ADR-0004/0005). Each :meth:`Neo4jLedger.reserve` is a single Cypher
check-and-increment: it takes the node lock, tests every cap against both
settled and already-reserved spend, and only then increments the reservation.
Two broker instances racing the same run therefore cannot both pass a cap.

The node is keyed by ``uid = "<namespace>\\x1f<run_id>"``. The label lives under
the ``Canon__`` prefix because it is app-namespace workflow state, matching the
checkpoint and run-meta nodes beside it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from agentic_kg.agents.experiment_broker import (
    BrokerCaps,
    Reservation,
    Usage,
    cap_error,
    cap_violation,
)
from agentic_kg.knowledge_graph.repository import Neo4jRepository

LABEL_EXPERIMENT_LEDGER = "Canon__ExperimentLedger"

#: One constraint per database so a concurrent first call for a run cannot
#: create two ledger nodes. Created best-effort; a database whose user cannot
#: run DDL still gets the conditional check-and-increment.
_CONSTRAINT = (
    "CREATE CONSTRAINT experiment_ledger_uid_unique IF NOT EXISTS "
    "FOR (l:Canon__ExperimentLedger) REQUIRE l.uid IS UNIQUE"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _node_value(node: Any, key: str, default: Any) -> Any:
    try:
        value = node.get(key)
    except AttributeError:
        value = dict(node).get(key)
    return default if value is None else value


def _usage_from_node(node: Any) -> Usage:
    return Usage(
        requests=int(_node_value(node, "requests", 0) or 0),
        input_tokens=int(_node_value(node, "input_tokens", 0) or 0),
        output_tokens=int(_node_value(node, "output_tokens", 0) or 0),
        embeddings=int(_node_value(node, "embeddings", 0) or 0),
        cost_usd=float(_node_value(node, "cost_usd", 0.0) or 0.0),
        models=[str(m) for m in (_node_value(node, "models", []) or [])],
        over_cap=bool(_node_value(node, "over_cap", False)),
        started_at=float(_node_value(node, "started_at", 0.0) or 0.0),
        last_call_at=float(_node_value(node, "last_call_at", 0.0) or 0.0),
        reserved_requests=int(_node_value(node, "reserved_requests", 0) or 0),
        reserved_input_tokens=int(
            _node_value(node, "reserved_input_tokens", 0) or 0
        ),
        reserved_output_tokens=int(
            _node_value(node, "reserved_output_tokens", 0) or 0
        ),
        reserved_cost_usd=float(
            _node_value(node, "reserved_cost_usd", 0.0) or 0.0
        ),
    )


_RESERVE = f"""
MERGE (l:{LABEL_EXPERIMENT_LEDGER} {{uid: $uid}})
ON CREATE SET l.ns = $ns,
  l.run_id = $run_id,
  l.requests = 0,
  l.input_tokens = 0,
  l.output_tokens = 0,
  l.embeddings = 0,
  l.cost_usd = 0.0,
  l.reserved_requests = 0,
  l.reserved_input_tokens = 0,
  l.reserved_output_tokens = 0,
  l.reserved_cost_usd = 0.0,
  l.models = [],
  l.over_cap = false,
  l.started_at = 0.0,
  l.last_call_at = 0.0,
  l.created_at = $now_iso
SET l.revision = coalesce(l.revision, 0) + 1
WITH l,
  CASE
    WHEN coalesce(l.over_cap, false) THEN 'cap_already_exceeded'
    WHEN coalesce(l.requests, 0) + coalesce(l.reserved_requests, 0) + $req
      > $max_requests THEN 'cap_requests'
    WHEN coalesce(l.input_tokens, 0) + coalesce(l.reserved_input_tokens, 0) + $tok_in
      > $max_input_tokens THEN 'cap_input_tokens'
    WHEN coalesce(l.output_tokens, 0) + coalesce(l.reserved_output_tokens, 0) + $tok_out
      > $max_output_tokens THEN 'cap_output_tokens'
    WHEN coalesce(l.cost_usd, 0.0) + coalesce(l.reserved_cost_usd, 0.0) + $cost
      > $max_usd + 0.000000001 THEN 'cap_usd'
    ELSE 'ok'
  END AS reason
FOREACH (_ IN CASE WHEN reason = 'ok' THEN [1] ELSE [] END |
  SET l.reserved_requests = coalesce(l.reserved_requests, 0) + $req,
      l.reserved_input_tokens = coalesce(l.reserved_input_tokens, 0) + $tok_in,
      l.reserved_output_tokens = coalesce(l.reserved_output_tokens, 0) + $tok_out,
      l.reserved_cost_usd = coalesce(l.reserved_cost_usd, 0.0) + $cost,
      l.started_at = CASE WHEN coalesce(l.started_at, 0.0) = 0.0
                          THEN $now ELSE l.started_at END,
      l.last_call_at = $now
)
RETURN reason, l
"""

_SETTLE = f"""
MATCH (l:{LABEL_EXPERIMENT_LEDGER} {{uid: $uid}})
WITH l
SET l.reserved_requests = CASE WHEN coalesce(l.reserved_requests, 0) - $req > 0
        THEN coalesce(l.reserved_requests, 0) - $req ELSE 0 END,
    l.reserved_input_tokens = CASE WHEN coalesce(l.reserved_input_tokens, 0) - $tok_in > 0
        THEN coalesce(l.reserved_input_tokens, 0) - $tok_in ELSE 0 END,
    l.reserved_output_tokens = CASE WHEN coalesce(l.reserved_output_tokens, 0) - $tok_out > 0
        THEN coalesce(l.reserved_output_tokens, 0) - $tok_out ELSE 0 END,
    l.reserved_cost_usd = CASE WHEN coalesce(l.reserved_cost_usd, 0.0) - $cost > 0.0
        THEN coalesce(l.reserved_cost_usd, 0.0) - $cost ELSE 0.0 END,
    l.requests = coalesce(l.requests, 0) + $actual_req,
    l.input_tokens = coalesce(l.input_tokens, 0) + $actual_in,
    l.output_tokens = coalesce(l.output_tokens, 0) + $actual_out,
    l.embeddings = coalesce(l.embeddings, 0) + $embeddings,
    l.cost_usd = round(coalesce(l.cost_usd, 0.0) + $actual_cost, 8),
    l.models = CASE
        WHEN $model = '' OR $model IN coalesce(l.models, [])
          THEN coalesce(l.models, [])
        ELSE coalesce(l.models, []) + [$model]
      END,
    l.started_at = CASE WHEN coalesce(l.started_at, 0.0) = 0.0
                        THEN $now ELSE l.started_at END,
    l.last_call_at = $now,
    l.over_cap = CASE
        WHEN coalesce(l.requests, 0) + $actual_req > $max_requests
          OR coalesce(l.input_tokens, 0) + $actual_in > $max_input_tokens
          OR coalesce(l.output_tokens, 0) + $actual_out > $max_output_tokens
          OR coalesce(l.cost_usd, 0.0) + $actual_cost > $max_usd + 0.000000001
          THEN true
        ELSE coalesce(l.over_cap, false)
      END,
    l.revision = coalesce(l.revision, 0) + 1
RETURN l
"""

_RELEASE = f"""
MATCH (l:{LABEL_EXPERIMENT_LEDGER} {{uid: $uid}})
SET l.reserved_requests = CASE WHEN coalesce(l.reserved_requests, 0) - $req > 0
        THEN coalesce(l.reserved_requests, 0) - $req ELSE 0 END,
    l.reserved_input_tokens = CASE WHEN coalesce(l.reserved_input_tokens, 0) - $tok_in > 0
        THEN coalesce(l.reserved_input_tokens, 0) - $tok_in ELSE 0 END,
    l.reserved_output_tokens = CASE WHEN coalesce(l.reserved_output_tokens, 0) - $tok_out > 0
        THEN coalesce(l.reserved_output_tokens, 0) - $tok_out ELSE 0 END,
    l.reserved_cost_usd = CASE WHEN coalesce(l.reserved_cost_usd, 0.0) - $cost > 0.0
        THEN coalesce(l.reserved_cost_usd, 0.0) - $cost ELSE 0.0 END,
    l.revision = coalesce(l.revision, 0) + 1
RETURN l
"""

_GET = f"""
MATCH (l:{LABEL_EXPERIMENT_LEDGER} {{uid: $uid}})
RETURN l
LIMIT 1
"""


class Neo4jLedger:
    """A per-run ledger stored beside ``:Canon__AgentRun`` in Neo4j."""

    def __init__(
        self,
        repository: Neo4jRepository,
        *,
        namespace: str = "canon",
    ) -> None:
        self._repo = repository
        self.namespace = namespace
        self._constraint_ready = False

    def _uid(self, run_id: str) -> str:
        return f"{self.namespace}\x1f{run_id}"

    def _params(self, run_id: str) -> dict[str, Any]:
        return {
            "uid": self._uid(run_id),
            "ns": self.namespace,
            "run_id": run_id,
            "now_iso": _now_iso(),
        }

    def _ensure_constraint(self) -> None:
        if self._constraint_ready:
            return
        self._constraint_ready = True
        try:
            with self._repo.session() as session:
                session.run(_CONSTRAINT).consume()
        except Exception:  # noqa: BLE001 - DDL may be denied; MERGE still locks
            pass

    # -- Ledger protocol ---------------------------------------------------
    def get(self, run_id: str) -> Usage:
        def _read(tx: Any) -> Any:
            return tx.run(_GET, **self._params(run_id)).single()

        with self._repo.session() as session:
            record = session.execute_read(_read)
        if not record:
            return Usage()
        return _usage_from_node(record["l"])

    def save(self, run_id: str, usage: Usage) -> None:
        """Whole-row write, kept for the legacy ``Ledger`` surface.

        The broker's metered path uses :meth:`reserve`/:meth:`settle`; this is
        only for administrative rewrites.
        """

        props = {
            "requests": int(usage.requests),
            "input_tokens": int(usage.input_tokens),
            "output_tokens": int(usage.output_tokens),
            "embeddings": int(usage.embeddings),
            "cost_usd": float(usage.cost_usd),
            "models": list(usage.models),
            "over_cap": bool(usage.over_cap),
            "started_at": float(usage.started_at),
            "last_call_at": float(usage.last_call_at),
            "reserved_requests": int(usage.reserved_requests),
            "reserved_input_tokens": int(usage.reserved_input_tokens),
            "reserved_output_tokens": int(usage.reserved_output_tokens),
            "reserved_cost_usd": float(usage.reserved_cost_usd),
        }

        def _write(tx: Any) -> None:
            tx.run(
                f"MERGE (l:{LABEL_EXPERIMENT_LEDGER} {{uid: $uid}}) "
                "SET l += $props, l.ns = $ns, l.run_id = $run_id, "
                "l.updated_at = $now_iso",
                **self._params(run_id),
                props=props,
            ).consume()

        with self._repo.session() as session:
            session.execute_write(_write)

    def reserve(
        self,
        run_id: str,
        *,
        caps: BrokerCaps,
        reservation: Reservation,
        now: float,
    ) -> Usage:
        self._ensure_constraint()
        params = {
            **self._params(run_id),
            "req": max(0, reservation.requests),
            "tok_in": max(0, reservation.input_tokens),
            "tok_out": max(0, reservation.output_tokens),
            "cost": max(0.0, reservation.cost_usd),
            "max_requests": int(caps.max_requests),
            "max_input_tokens": int(caps.max_input_tokens),
            "max_output_tokens": int(caps.max_output_tokens),
            "max_usd": float(caps.max_usd),
            "now": float(now),
        }

        def _reserve(tx: Any) -> Any:
            return tx.run(_RESERVE, **params).single()

        with self._repo.session() as session:
            record = session.execute_write(_reserve)
        if not record:
            # The node vanished between MERGE and RETURN; treat as unavailable.
            raise cap_error("cap_already_exceeded", caps, Usage(), reservation)
        reason = str(record["reason"])
        usage = _usage_from_node(record["l"])
        if reason != "ok":
            raise cap_error(reason, caps, usage, reservation)
        return usage

    def settle(
        self,
        run_id: str,
        *,
        caps: BrokerCaps,
        reservation: Reservation,
        actual: Reservation,
        now: float,
        embeddings: int = 0,
    ) -> Usage:
        params = {
            **self._params(run_id),
            "req": max(0, reservation.requests),
            "tok_in": max(0, reservation.input_tokens),
            "tok_out": max(0, reservation.output_tokens),
            "cost": max(0.0, reservation.cost_usd),
            "actual_req": max(0, actual.requests),
            "actual_in": max(0, actual.input_tokens),
            "actual_out": max(0, actual.output_tokens),
            "actual_cost": max(0.0, actual.cost_usd),
            "embeddings": max(0, embeddings),
            "model": actual.model,
            "max_requests": int(caps.max_requests),
            "max_input_tokens": int(caps.max_input_tokens),
            "max_output_tokens": int(caps.max_output_tokens),
            "max_usd": float(caps.max_usd),
            "now": float(now),
        }

        def _settle(tx: Any) -> Any:
            return tx.run(_SETTLE, **params).single()

        with self._repo.session() as session:
            record = session.execute_write(_settle)
        if not record:
            return self.get(run_id)
        return _usage_from_node(record["l"])

    def release(self, run_id: str, *, reservation: Reservation) -> Usage:
        params = {
            **self._params(run_id),
            "req": max(0, reservation.requests),
            "tok_in": max(0, reservation.input_tokens),
            "tok_out": max(0, reservation.output_tokens),
            "cost": max(0.0, reservation.cost_usd),
        }

        def _release(tx: Any) -> Any:
            return tx.run(_RELEASE, **params).single()

        with self._repo.session() as session:
            record = session.execute_write(_release)
        if not record:
            return self.get(run_id)
        return _usage_from_node(record["l"])


def reserve_violation(
    usage: Usage, caps: BrokerCaps, reservation: Reservation
) -> str | None:
    """Expose the shared cap predicate for callers that pre-check locally."""
    return cap_violation(usage, caps, reservation)


__all__ = [
    "LABEL_EXPERIMENT_LEDGER",
    "Neo4jLedger",
    "reserve_violation",
]
