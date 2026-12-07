---
title: Operations
nav_order: 6
has_children: true
permalink: /operations/
---

# Operations

Operator runbooks for running and tuning the agentic-kg pipeline in staging and
production — the concrete steps to take when a run misbehaves, and the knobs
that change its behavior.

- [Extraction throughput (OpenAI rate limits)](extraction-throughput-runbook.html)
- [Embedding backfill (semantic search recovery)](embedding-backfill.html)
- [Structured re-sync (`@snapshot=` locators)](structured-resync-runbook.html)
- [Neo4j hardening (private staging + password rotation)](neo4j-hardening-runbook.html)
- [Semantic Scholar API key (staging ingest Job)](semantic-scholar-key-runbook.html)
- [API key rotation (staging gated endpoints)](api-key-rotation-runbook.html)
- [Reviewing the nightly queue](review-queue-runbook.html)
- [Research-progression cycle (gated loop)](research-cycle-runbook.html)
- [Experiment execution (EvaluationAgent)](experiment-execution-runbook.html)
- [Enable real experiments on staging](enable-real-experiments-runbook.html)
- [Research agents on the canonical graph](agents-canonical-runbook.html)
- [Deploy paths (automatic vs manual)](deploy-runbook.html)
- [API latency & health dashboard](observability.html)
- [Deploy approvals (who approves what)](deploy-approvals.html)
- [Nightly pipeline notifications](nightly-runbook.html)
- [Adding a tester (staging Google sign-in)](adding-a-tester.html)
