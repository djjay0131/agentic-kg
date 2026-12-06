"""A broker-only Cloud Run service (ADR-0014 amendment).

The experiment broker used to be a router on the user-facing API. It is now
its own tiny Cloud Run service, same image, running only this app. Two reasons:

* the credential surface: the broker service account holds the provider key
  and the signing secret, and nothing else the user-facing API needs;
* the network path: the experiment VPC reaches exactly this service through
  Private Google Access, with an internal-only ingress and a run.invoker grant
  scoped to the experiment service account.

The router, token verification, ledger and caps are unchanged; this module only
chooses what is mounted. Start it with
``uvicorn agentic_kg_api.broker_app:app``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from agentic_kg_api.routers import experiment_broker


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # The broker service is built lazily on the first request, so a missing
    # ledger fails a call (503) instead of crashing the service at boot.
    experiment_broker.reset_broker_service()
    yield
    experiment_broker.reset_broker_service()


app = FastAPI(
    title="Agentic KG Experiment Broker",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(experiment_broker.router)


@app.get("/health")
@app.get("/healthz")
def health() -> dict[str, bool]:
    """Liveness only; whether the broker is configured is read on a call."""
    return {"ok": True}
