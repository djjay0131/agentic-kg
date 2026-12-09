---
title: Architecture Decision Records
nav_exclude: true
---

# Architecture Decision Records — agentic-kg

ADRs for durable decisions. Lifecycle: Proposed → Accepted →
Superseded/Deprecated. Use `0000-template.md`.

ADR-0001 back-fills the decision to adopt agentic-governance v0.2 under
the no-orphan-decisions rule. The pre-governance architecture decisions
that predate this ADR trail (three-layer architecture, problems-as-first-
class-entities, confidence-based matching, GCP Cloud Run deployment, Cloud
Build CI/CD — currently recorded informally in `llm/sprints/*.md`
and `llm/memory_bank/systemPatterns.md`) are noted as a retroactive
cataloging follow-up in ADR-0001's Consequences; they are not yet
individually numbered here.

## Index

| ADR | Title | Status |
|---|---|---|
| [0001](0001-adopt-agentic-governance-v0.2.md) | Adopt agentic-governance v0.2 and declare interim design authority | Accepted |
| [0002](0002-migrate-to-llm-control-plane.md) | Migrate governance content to the `llm/` control plane | Accepted | 2026-08-31 |
| [0003](0003-kgis-kgcs-ontology-mapping.md) | KGIS/KGCS ontology mapping and the canonical/projection split | Accepted |
| [0004](0004-kgis-kgcs-adoption-opt-in-seam.md) | Adopt KGIS/KGCS behind an opt-in, commit-pinned migration seam | Accepted |
| [0005](0005-kgis-kgcs-staging-isolation.md) | Isolate the KGIS ledger and KGCS canonical graph inside the staging Neo4j | Accepted |
| [0006](0006-staging-neo4j-private.md) | Staging Neo4j is private (VPC-only) with a repeatable password rotation | Proposed |
| [0007](0007-machine-only-secrets.md) | Secrets are machine-generated, machine-stored and never seen | Accepted |
| [0008](0008-nightly-ingestion-pipeline.md) | Nightly ingestion pipeline on Cloud Scheduler + Workflows | Proposed |
| [0009](0009-cloud-run-job-execution-backend.md) | Cloud Run Job execution backend for evaluation agents | Proposed |
| [0010](0010-research-agents-canonical-graph.md) | Research agents over the canonical graph | Proposed |
| [0011](0011-autonomy-policy-research-loop.md) | Autonomy policy for the research loop | Proposed |
| [0012](0012-staging-google-sign-in-iap.md) | Staging sign-in is Google IAP; human decisions carry a verified email | Proposed |
| [0013](0013-gate-agreement-evidence.md) | Gate agreement evidence and evidence-based autonomy criteria | Proposed |
| [0014](0014-real-experiment-tiers.md) | Real experiment tiers: brokered model access and curated datasets | Proposed |
| [0015](0015-split-staging-deploy-approvals.md) | Gate infrastructure and key rotation, not routine staging deploys | Proposed |
| [0016](0016-in-app-user-management.md) | In-app user management replaces the hand-kept staging IAP allowlist | Proposed |
