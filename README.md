# Aegis — AI Production Reliability & Incident Response

[![CI](https://github.com/AloneRider-pixel/aegis/actions/workflows/ci.yml/badge.svg)](https://github.com/AloneRider-pixel/aegis/actions/workflows/ci.yml)
[![CodeQL](https://github.com/AloneRider-pixel/aegis/actions/workflows/codeql.yml/badge.svg)](https://github.com/AloneRider-pixel/aegis/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Code:** [github.com/AloneRider-pixel/aegis](https://github.com/AloneRider-pixel/aegis) (reference platform; no public deployment)

An incident-response reference prototype: a rule-based LangGraph investigation (fixed graph logic, no LLM call) over synthetic telemetry; before a simulator scenario has populated telemetry, metric queries fall back to random values, so records can differ between runs and runbooks, with human approval required before simulated remediation. The LLM provider setting is not wired into the investigation yet.
> **Demo data:** all evaluation fixtures and demo scenarios in this repository are synthetic and deterministic. They validate engineering behavior - state transitions, approval gating, offline retrieval contracts - and are not production model benchmarks.



## Why Aegis

Incident response systems have two failure modes: they can be too manual to scale, or too autonomous to trust. Aegis separates investigation from execution so AI can collect and reason over evidence without silently turning model output into an operational side effect.

## Operating model

```text
Telemetry
   ↓
Incident
   ↓
Evidence-backed investigation
   ↓
Remediation recommendation
   ↓
Human approval
   ↓
Execution + audit trail
```

## Engineering capabilities

- A fixed LangGraph investigation chain (rule-based, no LLM call) over synthetic telemetry.
- Metrics, logs, traces, deployment, runbook, and incident-history context.
- Knowledge search uses a SQL ILIKE substring baseline with a fixed, uncalibrated relevance score, shared by the HTTP endpoint and the agent's runbook tool (`app/services/knowledge_service.py`). The agent path queries through the sync database URL and degrades to an empty, logged result when no database is reachable rather than crashing the investigation. pgvector semantic retrieval remains intended architecture, not a working search path in this revision.
- Explicit incident state transitions and audit logging.
- Reproducible failure simulation.
- JWT/RBAC, rate limiting, CodeQL, dependency review, and Scorecard.
- React/Vite operations dashboard with explicit loading and error states.

## Architecture

```mermaid
graph TB
    UI[Operations Dashboard] --> API[FastAPI]
    API --> INC[Incident Service]
    INC --> AGENT[LangGraph Agent]
    AGENT --> TOOLS[Telemetry / Deployment / Runbook Tools]
    AGENT --> RAG[RAG]
    RAG --> PG[(PostgreSQL; pgvector intended)]
    INC --> REDIS[(Redis)]
    SIM[Failure Simulator] --> TEL[Telemetry]
```

## Stack

| Layer | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, SQLAlchemy, Alembic |
| AI | LangGraph (rule-based investigation chain, random metric fallback without simulator data; LLM provider setting not wired) |
| Retrieval | SQL ILIKE baseline; pgvector and sentence-transformers are intended, not wired into the current search endpoint |
| Data | PostgreSQL 16, Redis 7 |
| Frontend | React, Vite, Tailwind CSS |
| Observability | OpenTelemetry, structured logging |
| Testing | Pytest |
| Delivery | Docker, GitHub Actions |

## Quick start

Prerequisites: Docker Compose.

```bash
git clone https://github.com/AloneRider-pixel/aegis.git
cd aegis
cp .env.example .env
docker compose up -d
docker compose exec backend alembic upgrade head
```

Local endpoints:

- API: `http://localhost:8000`
- Frontend: `http://localhost:3000`

## Verification

```bash
docker compose exec backend pytest
docker compose exec backend pytest tests/unit/
docker compose exec backend pytest tests/integration/
cd frontend
pnpm install --frozen-lockfile
pnpm build
```

CI also validates CodeQL, dependency review, Scorecard, and the repository's Docker build path.

## Verified results

Measured at commit `54ee9a0` (Python 3.12; synthetic deterministic fixtures, no external services required).

**Test suite**
- 126 passed, 0 failed, from three non-overlapping invocations:
  - `cd backend && APP_ENV=test python -m pytest tests -q --cov=app --cov-report=term` - 114 passed, no Postgres or Redis needed (backend Settings require four test-only values: `secret_key`, `postgres_password`, `jwt_secret_key`, `default_admin_password`, supplied via a local untracked `backend/.env`).
  - `APP_ENV=test PYTHONPATH=backend python -m pytest tests/test_portfolio_execution_policy.py -q` - 4 passed.
  - `cd backend && python -m pytest ../evaluation/rag/test_rag_eval.py -q` - 8 passed.
- Line coverage of `app/` in that run: 89% (865 statements, 96 missed) over every module except `app/ai/agent` and the `app/ai/tools` adapters, or 79% overall (1067 statements, 221 missed). The agent package is only imported by the investigation route and is exercised there with a stubbed graph, so its own bodies stay uncovered and are excluded from the headline figure.

**Coverage by module** (`app/`, same run as above): `services/incident_service.py` 100%, `config.py` 100%, `models` 100%, `schemas` 100%, `services/knowledge_service.py` 100%, `database.py` 100%, `main.py` 88%, `ai/tools/runbooks.py` 76%, `simulator/scenarios.py` 67%, `simulator/telemetry.py` 64%, `ai/agent/graph.py` 24%.
- Fixtures validate engineering behavior (state transitions, approval gating, offline retrieval contracts); they are not production model benchmarks (see [Evaluation integrity](#evaluation-integrity)).

## Security model

Treat incident telemetry, logs, runbooks, retrieved text, user input, and model output as untrusted. Investigation is allowed to inspect these inputs; impactful remediation remains separately authorized, observable, and auditable.

Do not place credentials in the repository or expose server-side secrets through the frontend.

## Evaluation integrity

The repository contains deterministic and synthetic fixtures for engineering validation. Those fixtures are not production model benchmarks. Any public quality, reliability, latency, or accuracy claim should identify its dataset/workload, methodology, environment, sample count, and producing commit.

## Limitations

- Prototype evaluated with synthetic demo data; it is not connected to production observability systems.
- Metrics, logs, traces and deployment data come from simulated fixtures, not live integrations.
- Impactful remediation is gated behind explicit human approval; the agent makes no automated production changes.

## Documentation

- [Architecture](docs/architecture.md)
- [System architecture](docs/architecture/system.md)
- [Security](SECURITY.md)

## Contribution standard

Keep changes small and reviewable, preserve fail-closed validation, add regression coverage for behavioral fixes, and keep documentation aligned with the implemented control flow.

## Roadmap

Versioned evaluation datasets, asynchronous investigations, broader telemetry adapters, cost telemetry, and stronger adversarial regression coverage.

## License

MIT
