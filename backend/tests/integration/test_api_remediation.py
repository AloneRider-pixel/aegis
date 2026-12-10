"""Route tests for AI investigation and the remediation approval/execute flow.

The LangGraph investigation is replaced with a stub, so these run without an
LLM, Postgres or Redis and only exercise the route logic and its state
transitions.
"""

import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import app.ai.agent.graph as agent_graph
from app.auth import create_token
from app.main import app, get_db
from app.models import IncidentStatus, Severity, UserRole


@pytest.fixture(autouse=True)
def clean_overrides():
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()


def auth_headers(role):
    token = create_token({"sub": "11111111-1111-1111-1111-111111111111", "email": "oncall@aegis.io", "role": role})
    return {"Authorization": f"Bearer {token}"}


def incident_in(status, **overrides):
    now = datetime(2026, 1, 2, 3, 4, 5)
    values = dict(
        id=uuid.uuid4(),
        title="Checkout latency spike",
        description="p99 above SLO",
        severity=Severity.SEV2,
        status=status,
        service_id=None,
        symptoms=["slow checkout"],
        environment="production",
        source="manual",
        detected_at=now,
        acknowledged_at=None,
        investigation_started_at=None,
        resolved_at=None,
        probable_root_cause=None,
        confidence=None,
        evidence=[],
        alternative_hypotheses=[],
        investigation_trace=[],
        recommended_remediation=None,
        remediation_result=None,
        resolution_summary=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def db_returning(incident):
    """A session whose every read returns the same incident row."""
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=incident))
    return db


def client_for(db):
    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


class StubGraph:
    def __init__(self, final_state):
        self.final_state = final_state
        self.calls = []

    async def ainvoke(self, state):
        self.calls.append(state)
        return self.final_state


def final_state(**overrides):
    state = {
        "root_cause": "Connection pool exhaustion",
        "confidence": 0.86,
        "current_phase": "complete",
        "metrics_data": {"cpu": 0.9},
        "logs_data": [{"line": "timeout"}],
        "deployment_data": [{"sha": "abc123"}],
        "hypotheses": [{"cause": "pool"}, {"cause": "dns"}, {"cause": "cache"}, {"cause": "other"}],
        "evidence_chain": [{"step": 1}],
        "investigation_trace": [{"phase": "understand"}],
        "recommended_remediation": {"action": "restart", "description": "raise pool size", "requires_approval": True},
    }
    state.update(overrides)
    return state


class TestInvestigate:
    @pytest.mark.asyncio
    async def test_missing_incident_returns_404(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        async with client_for(db) as client:
            response = await client.post(f"/api/incidents/{uuid.uuid4()}/investigate", headers=auth_headers(UserRole.ENGINEER.value))

        assert response.status_code == 404
        assert response.json() == {"detail": "Incident not found"}

    @pytest.mark.asyncio
    async def test_confident_root_cause_moves_incident_to_awaiting_approval(self, monkeypatch):
        incident = incident_in(IncidentStatus.DETECTED)
        graph = StubGraph(final_state())
        monkeypatch.setattr(agent_graph, "investigation_graph", graph)
        db = db_returning(incident)

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/investigate", headers=auth_headers(UserRole.ENGINEER.value)
            )

        assert response.status_code == 200
        body = response.json()
        assert body["root_cause"] == "Connection pool exhaustion"
        assert body["confidence"] == 0.86
        assert body["recommended_remediation"]["action"] == "restart"
        assert incident.status == IncidentStatus.AWAITING_APPROVAL
        assert incident.probable_root_cause == "Connection pool exhaustion"
        assert incident.confidence == 0.86
        assert len(incident.alternative_hypotheses) == 3
        assert len(graph.calls) == 1
        assert graph.calls[0]["incident_title"] == "Checkout latency spike"
        assert graph.calls[0]["service_name"] == "unknown-service"

    @pytest.mark.asyncio
    async def test_remediation_that_needs_no_approval_stops_at_root_cause(self, monkeypatch):
        incident = incident_in(IncidentStatus.DETECTED)
        state = final_state(recommended_remediation={"action": "restart", "requires_approval": False})
        monkeypatch.setattr(agent_graph, "investigation_graph", StubGraph(state))
        db = db_returning(incident)

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/investigate", headers=auth_headers(UserRole.ENGINEER.value)
            )

        assert response.status_code == 200
        assert incident.status == IncidentStatus.ROOT_CAUSE_IDENTIFIED

    @pytest.mark.asyncio
    async def test_low_confidence_keeps_incident_investigating(self, monkeypatch):
        incident = incident_in(IncidentStatus.DETECTED)
        monkeypatch.setattr(agent_graph, "investigation_graph", StubGraph(final_state(confidence=0.3)))
        db = db_returning(incident)

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/investigate", headers=auth_headers(UserRole.ENGINEER.value)
            )

        assert response.status_code == 200
        assert incident.status == IncidentStatus.INVESTIGATING
        assert incident.probable_root_cause == "Connection pool exhaustion"

    @pytest.mark.asyncio
    async def test_no_root_cause_keeps_incident_investigating(self, monkeypatch):
        incident = incident_in(IncidentStatus.DETECTED)
        monkeypatch.setattr(
            agent_graph, "investigation_graph", StubGraph(final_state(root_cause=None, confidence=0.0))
        )
        db = db_returning(incident)

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/investigate", headers=auth_headers(UserRole.ENGINEER.value)
            )

        assert response.status_code == 200
        assert incident.status == IncidentStatus.INVESTIGATING

    @pytest.mark.asyncio
    async def test_attached_service_name_reaches_the_agent(self, monkeypatch):
        incident = incident_in(IncidentStatus.DETECTED, service_id=uuid.uuid4())
        graph = StubGraph(final_state())
        monkeypatch.setattr(agent_graph, "investigation_graph", graph)
        db = db_returning(incident)
        db.get.return_value = SimpleNamespace(name="checkout-api")

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/investigate", headers=auth_headers(UserRole.ENGINEER.value)
            )

        assert response.status_code == 200
        assert graph.calls[0]["service_name"] == "checkout-api"
        db.get.assert_awaited()

    @pytest.mark.asyncio
    async def test_investigate_requires_auth(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/incidents/{uuid.uuid4()}/investigate")

        assert response.status_code == 401


class TestApproveRemediation:
    @pytest.mark.asyncio
    async def test_engineer_cannot_approve(self):
        incident = incident_in(IncidentStatus.AWAITING_APPROVAL)

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/approve-remediation",
                json={"incident_id": str(incident.id), "approved": True},
                headers=auth_headers(UserRole.ENGINEER.value),
            )

        assert response.status_code == 403
        assert response.json() == {"detail": "Insufficient permissions to approve remediation"}

    @pytest.mark.asyncio
    async def test_missing_incident_returns_404(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{uuid.uuid4()}/approve-remediation",
                json={"incident_id": str(uuid.uuid4()), "approved": True},
                headers=auth_headers(UserRole.INCIDENT_MANAGER.value),
            )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_manager_approval_moves_to_remediating(self):
        incident = incident_in(IncidentStatus.AWAITING_APPROVAL)

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/approve-remediation",
                json={"incident_id": str(incident.id), "approved": True},
                headers=auth_headers(UserRole.INCIDENT_MANAGER.value),
            )

        assert response.status_code == 200
        assert response.json()["status"] == "approved"
        assert incident.status == IncidentStatus.REMEDIATING

    @pytest.mark.asyncio
    async def test_rejection_sends_the_incident_back_to_investigation(self):
        incident = incident_in(IncidentStatus.AWAITING_APPROVAL)

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/approve-remediation",
                json={"incident_id": str(incident.id), "approved": False},
                headers=auth_headers(UserRole.ADMIN.value),
            )

        assert response.status_code == 200
        assert response.json()["status"] == "rejected"
        assert incident.status == IncidentStatus.INVESTIGATING


class TestExecuteRemediation:
    @pytest.mark.asyncio
    async def test_engineer_cannot_execute(self):
        incident = incident_in(IncidentStatus.REMEDIATING)

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/execute-remediation",
                json={"incident_id": str(incident.id)},
                headers=auth_headers(UserRole.ENGINEER.value),
            )

        assert response.status_code == 403
        assert response.json() == {"detail": "Insufficient permissions to execute remediation"}

    @pytest.mark.asyncio
    async def test_missing_incident_returns_404(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        async with client_for(db) as client:
            response = await client.post(
                f"/api/incidents/{uuid.uuid4()}/execute-remediation",
                json={"incident_id": str(uuid.uuid4())},
                headers=auth_headers(UserRole.ADMIN.value),
            )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_execution_requires_prior_approval(self):
        incident = incident_in(IncidentStatus.AWAITING_APPROVAL, recommended_remediation={"action": "restart"})

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/execute-remediation",
                json={"incident_id": str(incident.id)},
                headers=auth_headers(UserRole.ADMIN.value),
            )

        assert response.status_code == 409
        assert response.json() == {"detail": "Remediation must be approved before execution"}

    @pytest.mark.asyncio
    async def test_missing_recommendation_returns_400(self):
        incident = incident_in(IncidentStatus.REMEDIATING, recommended_remediation=None)

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/execute-remediation",
                json={"incident_id": str(incident.id)},
                headers=auth_headers(UserRole.ADMIN.value),
            )

        assert response.status_code == 400
        assert response.json() == {"detail": "No remediation recommended"}

    @pytest.mark.asyncio
    async def test_dry_run_describes_without_transitioning(self):
        incident = incident_in(
            IncidentStatus.REMEDIATING,
            recommended_remediation={
                "action": "restart",
                "description": "raise pool size",
                "risk": "low",
                "rollback_strategy": "restore previous config",
            },
        )

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/execute-remediation",
                json={"incident_id": str(incident.id), "dry_run": True},
                headers=auth_headers(UserRole.ADMIN.value),
            )

        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "dry_run"
        assert body["risk"] == "low"
        assert body["rollback"] == "restore previous config"
        assert "DRY RUN" in body["result"]
        assert incident.status == IncidentStatus.REMEDIATING

    @pytest.mark.asyncio
    async def test_execution_records_the_result_and_moves_to_verifying(self):
        incident = incident_in(
            IncidentStatus.REMEDIATING,
            recommended_remediation={"action": "restart", "description": "raise pool size"},
        )

        async with client_for(db_returning(incident)) as client:
            response = await client.post(
                f"/api/incidents/{incident.id}/execute-remediation",
                json={"incident_id": str(incident.id), "dry_run": False},
                headers=auth_headers(UserRole.ADMIN.value),
            )

        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "executed"
        assert body["success"] is True
        assert incident.remediation_result["mode"] == "executed"
        assert incident.status == IncidentStatus.VERIFYING
