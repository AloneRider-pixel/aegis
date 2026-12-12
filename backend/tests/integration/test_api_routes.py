"""Route-level tests for app.main.

Every test talks to the real FastAPI app through ASGI and only swaps the DB
session, so request parsing, auth checks, response shaping and status codes are
covered without Postgres, Redis or an LLM.
"""

import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import app.main as main_module
from app.auth import create_token
from app.main import app, get_db, login_attempts
from app.models import Incident, IncidentStatus, Severity, UserRole


@pytest.fixture(autouse=True)
def clean_state():
    login_attempts.clear()
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()
    login_attempts.clear()


def auth_headers(role=UserRole.ENGINEER.value):
    token = create_token({"sub": "11111111-1111-1111-1111-111111111111", "email": "oncall@aegis.io", "role": role})
    return {"Authorization": f"Bearer {token}"}


def mock_db():
    # AsyncMock turns every child attribute into a coroutine function; db.add is
    # synchronous in SQLAlchemy, so keep it a plain MagicMock.
    db = AsyncMock()
    db.add = MagicMock()
    return db


def client_with_db(db):
    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def fake_incident(**overrides):
    now = datetime(2026, 1, 2, 3, 4, 5)
    values = dict(
        id=uuid.uuid4(),
        title="Checkout latency spike",
        description="p99 above SLO",
        severity=Severity.SEV2,
        status=IncidentStatus.INVESTIGATING,
        service_id=None,
        environment="production",
        source="manual",
        detected_at=now,
        acknowledged_at=None,
        investigation_started_at=now,
        resolved_at=None,
        assigned_to=None,
        symptoms=["slow checkout"],
        probable_root_cause=None,
        confidence=None,
        evidence=[],
        alternative_hypotheses=[],
        recommended_remediation=None,
        approved_by=None,
        resolution_summary=None,
        investigation_trace=[],
        created_at=now,
        updated_at=now,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def scalar_result(rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


class FakeConnect:
    def __init__(self, fail=False):
        self.fail = fail

    async def __aenter__(self):
        if self.fail:
            raise RuntimeError("db down")
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *args, **kwargs):
        return None


class FakeEngine:
    def __init__(self, fail=False):
        self.fail = fail

    def connect(self):
        return FakeConnect(self.fail)


class FakeRedis:
    def __init__(self, fail=False):
        self.fail = fail
        self.closed = False

    async def ping(self):
        if self.fail:
            raise RuntimeError("redis down")
        return True

    async def aclose(self):
        self.closed = True


class TestHealth:
    @pytest.mark.asyncio
    async def test_healthy_when_database_and_redis_answer(self, monkeypatch):
        monkeypatch.setattr(main_module, "engine", FakeEngine())
        monkeypatch.setattr(main_module.Redis, "from_url", lambda url: FakeRedis())

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "healthy"
        assert body["database"] == "connected"
        assert body["redis"] == "connected"
        assert body["version"] == "1.0.0"

    @pytest.mark.asyncio
    async def test_degraded_when_both_dependencies_fail(self, monkeypatch):
        monkeypatch.setattr(main_module, "engine", FakeEngine(fail=True))
        monkeypatch.setattr(main_module.Redis, "from_url", lambda url: FakeRedis(fail=True))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "degraded"
        assert body["database"] == "unavailable"
        assert body["redis"] == "unavailable"

    @pytest.mark.asyncio
    async def test_degraded_when_only_redis_fails(self, monkeypatch):
        monkeypatch.setattr(main_module, "engine", FakeEngine())
        monkeypatch.setattr(main_module.Redis, "from_url", lambda url: FakeRedis(fail=True))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health")

        assert response.json()["status"] == "degraded"


class TestAuthRoutes:
    @pytest.mark.asyncio
    async def test_me_requires_a_token(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/auth/me")

        assert response.status_code == 401
        assert response.json() == {"detail": "Missing authentication"}

    @pytest.mark.asyncio
    async def test_me_rejects_a_bad_token(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-token"})

        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or expired token"}

    @pytest.mark.asyncio
    async def test_me_returns_the_token_claims(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/auth/me", headers=auth_headers())

        assert response.status_code == 200
        assert response.json()["email"] == "oncall@aegis.io"
        assert response.json()["role"] == UserRole.ENGINEER.value

    @pytest.mark.asyncio
    async def test_login_rejects_unknown_email(self):
        db = mock_db()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        async with client_with_db(db) as client:
            response = await client.post("/api/auth/login", json={"email": "nobody@aegis.io", "password": "x"})

        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid credentials"}

    @pytest.mark.asyncio
    async def test_login_rejects_a_wrong_password(self, monkeypatch):
        user = SimpleNamespace(
            id=uuid.uuid4(), email="oncall@aegis.io", hashed_password="hashed", full_name="On Call", role=UserRole.ENGINEER
        )
        db = mock_db()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=user))

        async def reject(*args, **kwargs):
            return False

        monkeypatch.setattr(main_module, "run_in_threadpool", reject)

        async with client_with_db(db) as client:
            response = await client.post("/api/auth/login", json={"email": "oncall@aegis.io", "password": "wrong"})

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_login_issues_a_token(self, monkeypatch):
        user = SimpleNamespace(
            id=uuid.uuid4(), email="oncall@aegis.io", hashed_password="hashed", full_name="On Call", role=UserRole.ENGINEER
        )
        db = mock_db()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=user))

        async def accept(*args, **kwargs):
            return True

        monkeypatch.setattr(main_module, "run_in_threadpool", accept)

        async with client_with_db(db) as client:
            response = await client.post("/api/auth/login", json={"email": "oncall@aegis.io", "password": "right"})

        assert response.status_code == 200
        body = response.json()
        assert body["access_token"]
        assert body["user"]["email"] == "oncall@aegis.io"

    @pytest.mark.asyncio
    async def test_login_rate_limits_after_five_attempts(self):
        db = mock_db()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        async with client_with_db(db) as client:
            for _ in range(5):
                first = await client.post("/api/auth/login", json={"email": "nobody@aegis.io", "password": "x"})
                assert first.status_code == 401
            blocked = await client.post("/api/auth/login", json={"email": "nobody@aegis.io", "password": "x"})

        assert blocked.status_code == 429
        assert blocked.json() == {"detail": "Too many login attempts"}


class TestIncidentRoutes:
    @pytest.mark.asyncio
    async def test_list_requires_auth(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/incidents")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_list_serialises_incidents(self):
        db = mock_db()
        db.execute.return_value = scalar_result([fake_incident()])

        async with client_with_db(db) as client:
            response = await client.get("/api/incidents", headers=auth_headers())

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        incident = body["incidents"][0]
        assert incident["title"] == "Checkout latency spike"
        assert incident["severity"] == "sev-2"
        assert incident["status"] == "investigating"
        assert incident["symptoms"] == ["slow checkout"]

    @pytest.mark.asyncio
    async def test_list_passes_filters_through(self):
        db = mock_db()
        db.execute.return_value = scalar_result([])

        async with client_with_db(db) as client:
            response = await client.get(
                "/api/incidents", params={"status": "detected", "severity": "sev-1", "limit": 5}, headers=auth_headers()
            )

        assert response.status_code == 200
        assert response.json() == {"incidents": [], "total": 0}
        assert "status" in str(db.execute.await_args.args[0])

    @pytest.mark.asyncio
    async def test_create_returns_the_new_id(self):
        db = mock_db()

        async with client_with_db(db) as client:
            response = await client.post(
                "/api/incidents",
                json={"title": "Disk full", "severity": "sev-1", "symptoms": ["write failures"]},
                headers=auth_headers(),
            )

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "detected"
        uuid.UUID(body["incident_id"])
        db.add.assert_called()

    @pytest.mark.asyncio
    async def test_create_rejects_an_unknown_severity(self):
        db = mock_db()
        app.dependency_overrides[get_db] = lambda: db

        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/incidents", json={"title": "Disk full", "severity": "sev-9"}, headers=auth_headers()
            )

        assert response.status_code == 500
        assert db.add.call_count == 0

    @pytest.mark.asyncio
    async def test_detail_404_when_missing(self):
        db = mock_db()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        async with client_with_db(db) as client:
            response = await client.get(f"/api/incidents/{uuid.uuid4()}", headers=auth_headers())

        assert response.status_code == 404
        assert response.json() == {"detail": "Incident not found"}

    @pytest.mark.asyncio
    async def test_detail_includes_incident_and_events(self):
        incident = fake_incident()
        event = SimpleNamespace(
            id=uuid.uuid4(),
            event_type="status_change",
            previous_status="detected",
            new_status="investigating",
            actor="user:oncall",
            details={"note": "paged"},
            created_at=datetime(2026, 1, 2, 3, 5, 0),
        )
        db = mock_db()
        db.execute.side_effect = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=incident)),
            scalar_result([event]),
        ]

        async with client_with_db(db) as client:
            response = await client.get(f"/api/incidents/{incident.id}", headers=auth_headers())

        assert response.status_code == 200
        body = response.json()
        assert body["incident"]["id"] == str(incident.id)
        assert body["incident"]["detected_at"] == "2026-01-02T03:04:05"
        assert body["events"][0]["actor"] == "user:oncall"
        assert body["events"][0]["created_at"] == "2026-01-02T03:05:00"


class TestReadOnlyRoutes:
    @pytest.mark.asyncio
    async def test_services_are_listed(self):
        service = SimpleNamespace(
            id=uuid.uuid4(), name="checkout", team="payments", environment="production", health_status="healthy"
        )
        db = mock_db()
        db.execute.return_value = scalar_result([service])

        async with client_with_db(db) as client:
            response = await client.get("/api/services", headers=auth_headers())

        assert response.status_code == 200
        assert response.json()["services"][0]["name"] == "checkout"

    @pytest.mark.asyncio
    async def test_knowledge_search_truncates_content(self):
        doc = SimpleNamespace(
            id=uuid.uuid4(), title="Runbook", content="x" * 900, document_type="runbook", service="checkout"
        )
        db = mock_db()
        db.execute.return_value = scalar_result([doc])

        async with client_with_db(db) as client:
            response = await client.post("/api/knowledge/search", json={"query": "latency"}, headers=auth_headers())

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert len(body["results"][0]["content"]) == 500

    @pytest.mark.asyncio
    async def test_knowledge_search_requires_auth(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/knowledge/search", json={"query": "latency"})

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_document_upload_flushes_and_returns_id(self):
        db = mock_db()

        async with client_with_db(db) as client:
            response = await client.post(
                "/api/documents",
                json={"title": "Postmortem", "content": "root cause", "document_type": "postmortem"},
                headers=auth_headers(),
            )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "uploaded"
        uuid.UUID(body["document_id"])
        db.add.assert_called_once()
        db.flush.assert_awaited()

    @pytest.mark.asyncio
    async def test_evaluations_are_listed(self):
        run = SimpleNamespace(
            id=uuid.uuid4(),
            dataset_name="golden",
            num_scenarios=12,
            root_cause_accuracy=0.81,
            evidence_grounding=0.9,
            hallucination_rate=0.03,
            avg_latency_seconds=7.5,
            total_cost_usd=1.2,
            created_at=datetime(2026, 1, 2, 3, 4, 5),
        )
        db = mock_db()
        db.execute.return_value = scalar_result([run])

        async with client_with_db(db) as client:
            response = await client.get("/api/evaluations", headers=auth_headers())

        assert response.status_code == 200
        assert response.json()["evaluations"][0]["dataset"] == "golden"

    @pytest.mark.asyncio
    async def test_evaluation_run_persists_a_row(self):
        db = mock_db()

        async with client_with_db(db) as client:
            response = await client.post(
                "/api/evaluations/run", json={"dataset": "golden", "num_scenarios": 5}, headers=auth_headers()
            )

        assert response.status_code == 200
        body = response.json()
        assert body["dataset"] == "golden"
        assert body["num_scenarios"] == 5
        assert 0.75 <= body["root_cause_accuracy"] <= 0.92
        db.add.assert_called_once()
        db.flush.assert_awaited()

    @pytest.mark.asyncio
    async def test_audit_logs_respect_the_limit(self):
        log = SimpleNamespace(
            id=uuid.uuid4(),
            action="incident.transition",
            resource_type="incident",
            resource_id="abc",
            details={"to": "acknowledged"},
            created_at=datetime(2026, 1, 2, 3, 4, 5),
        )
        db = mock_db()
        db.execute.return_value = scalar_result([log])

        async with client_with_db(db) as client:
            response = await client.get("/api/audit", params={"limit": 5}, headers=auth_headers())

        assert response.status_code == 200
        assert response.json()["logs"][0]["action"] == "incident.transition"
        db.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_audit_requires_auth(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/audit")

        assert response.status_code == 401


class TestSimulatorRoutes:
    @pytest.mark.asyncio
    async def test_scenarios_are_listed(self):
        async with client_with_db(mock_db()) as client:
            response = await client.get("/api/simulator/scenarios", headers=auth_headers())

        assert response.status_code == 200
        assert isinstance(response.json()["scenarios"], list)
        assert response.json()["scenarios"]
