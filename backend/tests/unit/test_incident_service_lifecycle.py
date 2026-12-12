"""DB-free unit tests for the incident lifecycle service.

These exercise `app.services.incident_service` against a fake AsyncSession so the
transition rules, timeline bookkeeping and audit events are covered without
Postgres.
"""

import uuid
from datetime import datetime

import pytest

from app.models import Incident, IncidentEvent, IncidentStatus, Severity
from app.services import incident_service
from app.services.incident_service import (
    VALID_TRANSITIONS,
    create_incident,
    get_incident,
    get_incident_events,
    list_incidents,
    search_similar_incidents,
    transition_incident,
    update_incident_investigation,
)


class FakeResult:
    def __init__(self, scalar=None, rows=None):
        self._scalar = scalar
        self._rows = rows or []

    def scalar_one_or_none(self):
        return self._scalar

    def scalar(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


class FakeSession:
    """Minimal stand-in for AsyncSession: records writes, replays queued reads."""

    def __init__(self, results=None):
        self.results = list(results or [])
        self.added = []
        self.flushed = 0
        self.refreshed = []
        self.queries = []

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed += 1

    async def refresh(self, obj):
        self.refreshed.append(obj)

    async def execute(self, query):
        self.queries.append(query)
        if not self.results:
            raise AssertionError("unexpected query: no fake result queued")
        return self.results.pop(0)


def make_incident(status=IncidentStatus.DETECTED, **kwargs):
    incident = Incident(
        id=uuid.uuid4(),
        title=kwargs.pop("title", "Checkout latency spike"),
        description="p99 above SLO",
        severity=kwargs.pop("severity", Severity.SEV2),
        status=status,
        symptoms=["slow checkout"],
        environment="production",
        source="manual",
    )
    for key, value in kwargs.items():
        setattr(incident, key, value)
    return incident


class TestCreateIncident:
    @pytest.mark.asyncio
    async def test_new_incident_starts_detected_with_audit_event(self):
        db = FakeSession()

        incident = await create_incident(db, "Checkout latency spike", "sev-2")

        assert incident.status == IncidentStatus.DETECTED
        assert incident.severity == Severity.SEV2
        assert incident.title == "Checkout latency spike"
        assert incident.source == "manual"
        assert incident.environment == "production"
        assert incident.detected_at is not None
        assert db.flushed == 1
        assert db.refreshed == [incident]

        events = [obj for obj in db.added if isinstance(obj, IncidentEvent)]
        assert len(events) == 1
        assert events[0].event_type == "status_change"
        assert events[0].new_status == IncidentStatus.DETECTED.value
        assert events[0].previous_status is None
        assert events[0].actor == "system"
        assert events[0].details == {"title": "Checkout latency spike", "severity": "sev-2"}
        assert events[0].incident_id == incident.id

    @pytest.mark.asyncio
    async def test_optional_fields_are_applied(self):
        db = FakeSession()
        service_id = str(uuid.uuid4())

        incident = await create_incident(
            db,
            "Disk full",
            "sev-1",
            service_id=service_id,
            description="volume at 100%",
            symptoms=["write failures"],
            source="simulator",
            environment="staging",
        )

        assert incident.service_id == uuid.UUID(service_id)
        assert incident.description == "volume at 100%"
        assert incident.symptoms == ["write failures"]
        assert incident.source == "simulator"
        assert incident.environment == "staging"

    @pytest.mark.asyncio
    async def test_empty_description_and_symptoms_get_defaults(self):
        db = FakeSession()

        incident = await create_incident(db, "No details", "sev-3")

        assert incident.description == ""
        assert incident.symptoms == []
        assert incident.service_id is None

    @pytest.mark.asyncio
    async def test_unknown_severity_is_rejected(self):
        db = FakeSession()

        with pytest.raises(ValueError):
            await create_incident(db, "Bad severity", "sev-9")

        assert db.added == []


class TestTransitionIncident:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "start,target,field",
        [
            (IncidentStatus.DETECTED, "acknowledged", "acknowledged_at"),
            (IncidentStatus.ACKNOWLEDGED, "investigating", "investigation_started_at"),
            (IncidentStatus.INVESTIGATING, "resolved", "resolved_at"),
        ],
    )
    async def test_allowed_transition_updates_status_and_timeline(self, start, target, field):
        incident = make_incident(status=start)
        db = FakeSession([FakeResult(scalar=incident)])

        before = datetime.utcnow()
        updated = await transition_incident(db, str(incident.id), target, actor="user:oncall")
        after = datetime.utcnow()

        assert updated.status == IncidentStatus(target)
        stamp = getattr(incident, field)
        assert stamp is not None
        assert before <= stamp <= after

    @pytest.mark.asyncio
    async def test_transition_records_previous_and_new_status(self):
        incident = make_incident(status=IncidentStatus.DETECTED)
        db = FakeSession([FakeResult(scalar=incident)])

        await transition_incident(
            db, str(incident.id), "acknowledged", actor="user:oncall", details={"note": "paged"}
        )

        events = [obj for obj in db.added if isinstance(obj, IncidentEvent)]
        assert len(events) == 1
        assert events[0].previous_status == IncidentStatus.DETECTED.value
        assert events[0].new_status == IncidentStatus.ACKNOWLEDGED.value
        assert events[0].actor == "user:oncall"
        assert events[0].details == {"note": "paged"}
        assert db.flushed == 1
        assert db.refreshed == [incident]

    @pytest.mark.asyncio
    async def test_transition_details_default_to_empty_dict(self):
        incident = make_incident(status=IncidentStatus.DETECTED)
        db = FakeSession([FakeResult(scalar=incident)])

        await transition_incident(db, str(incident.id), "investigating")

        events = [obj for obj in db.added if isinstance(obj, IncidentEvent)]
        assert events[0].details == {}
        assert events[0].actor == "system"

    @pytest.mark.asyncio
    async def test_invalid_transition_is_rejected_and_leaves_state_alone(self):
        incident = make_incident(status=IncidentStatus.DETECTED)
        db = FakeSession([FakeResult(scalar=incident)])

        with pytest.raises(ValueError, match="Invalid transition"):
            await transition_incident(db, str(incident.id), "resolved")

        assert incident.status == IncidentStatus.DETECTED
        assert db.added == []
        assert db.flushed == 0

    @pytest.mark.asyncio
    async def test_closed_incident_has_no_outgoing_transitions(self):
        assert VALID_TRANSITIONS[IncidentStatus.CLOSED] == []
        incident = make_incident(status=IncidentStatus.CLOSED)
        db = FakeSession([FakeResult(scalar=incident)])

        with pytest.raises(ValueError, match="Invalid transition"):
            await transition_incident(db, str(incident.id), "investigating")

    @pytest.mark.asyncio
    async def test_missing_incident_raises(self):
        db = FakeSession([FakeResult(scalar=None)])

        with pytest.raises(ValueError, match="Incident not found"):
            await transition_incident(db, str(uuid.uuid4()), "acknowledged")

        assert db.added == []

    @pytest.mark.asyncio
    async def test_unknown_target_status_raises(self):
        incident = make_incident(status=IncidentStatus.DETECTED)
        db = FakeSession([FakeResult(scalar=incident)])

        with pytest.raises(ValueError):
            await transition_incident(db, str(incident.id), "teleported")

    def test_every_status_is_a_transition_key(self):
        assert set(VALID_TRANSITIONS) == set(IncidentStatus)
        for targets in VALID_TRANSITIONS.values():
            assert all(isinstance(target, IncidentStatus) for target in targets)


class TestListIncidents:
    @pytest.mark.asyncio
    async def test_short_first_page_skips_the_count_query(self):
        rows = [make_incident(), make_incident()]
        db = FakeSession([FakeResult(rows=rows)])

        incidents, total = await list_incidents(db)

        assert incidents == rows
        assert total == 2
        assert len(db.queries) == 1

    @pytest.mark.asyncio
    async def test_full_page_runs_the_count_query(self):
        rows = [make_incident() for _ in range(2)]
        db = FakeSession([FakeResult(rows=rows), FakeResult(scalar=57)])

        incidents, total = await list_incidents(db, limit=2)

        assert incidents == rows
        assert total == 57
        assert len(db.queries) == 2

    @pytest.mark.asyncio
    async def test_offset_always_runs_the_count_query(self):
        rows = [make_incident()]
        db = FakeSession([FakeResult(rows=rows), FakeResult(scalar=9)])

        _, total = await list_incidents(db, offset=5, limit=50)

        assert total == 9
        assert len(db.queries) == 2

    @pytest.mark.asyncio
    async def test_filters_apply_to_rows_and_count(self):
        db = FakeSession([FakeResult(rows=[]), FakeResult(scalar=0)])

        incidents, total = await list_incidents(db, status="investigating", severity="sev-1", limit=10, offset=10)

        assert incidents == []
        assert total == 0
        row_sql = str(db.queries[0])
        count_sql = str(db.queries[1])
        assert "status" in row_sql and "severity" in row_sql
        assert "status" in count_sql and "severity" in count_sql
        assert "count" in count_sql.lower()

    @pytest.mark.asyncio
    async def test_null_count_falls_back_to_zero(self):
        db = FakeSession([FakeResult(rows=[make_incident()]), FakeResult(scalar=None)])

        _, total = await list_incidents(db, limit=1)

        assert total == 0


class TestReadAndInvestigationHelpers:
    @pytest.mark.asyncio
    async def test_get_incident_returns_row(self):
        incident = make_incident()
        db = FakeSession([FakeResult(scalar=incident)])

        assert await get_incident(db, str(incident.id)) is incident

    @pytest.mark.asyncio
    async def test_get_incident_returns_none_when_missing(self):
        db = FakeSession([FakeResult(scalar=None)])

        assert await get_incident(db, str(uuid.uuid4())) is None

    @pytest.mark.asyncio
    async def test_get_incident_events_returns_list(self):
        events = [IncidentEvent(id=uuid.uuid4(), incident_id=uuid.uuid4(), event_type="status_change")]
        db = FakeSession([FakeResult(rows=events)])

        assert await get_incident_events(db, str(uuid.uuid4())) == events

    @pytest.mark.asyncio
    async def test_investigation_results_are_written(self):
        incident = make_incident()
        db = FakeSession([FakeResult(scalar=incident)])

        updated = await update_incident_investigation(
            db,
            str(incident.id),
            root_cause="Connection pool exhaustion",
            confidence=0.82,
            evidence=[{"source": "logs"}],
            alternative_hypotheses=[{"cause": "DNS"}],
            recommended_remediation={"action": "raise pool size"},
            investigation_trace=[{"step": 1}],
        )

        assert updated.probable_root_cause == "Connection pool exhaustion"
        assert updated.confidence == 0.82
        assert updated.evidence == [{"source": "logs"}]
        assert updated.alternative_hypotheses == [{"cause": "DNS"}]
        assert updated.recommended_remediation == {"action": "raise pool size"}
        assert updated.investigation_trace == [{"step": 1}]
        assert db.flushed == 1

    @pytest.mark.asyncio
    async def test_partial_investigation_update_leaves_other_fields_untouched(self):
        incident = make_incident()
        incident.probable_root_cause = "old cause"
        incident.confidence = 0.1
        incident.evidence = []
        db = FakeSession([FakeResult(scalar=incident)])

        await update_incident_investigation(db, str(incident.id), confidence=0.9)

        assert incident.probable_root_cause == "old cause"
        assert incident.confidence == 0.9
        assert incident.evidence == []

    @pytest.mark.asyncio
    async def test_investigation_update_on_missing_incident_raises(self):
        db = FakeSession([FakeResult(scalar=None)])

        with pytest.raises(ValueError, match="Incident not found"):
            await update_incident_investigation(db, str(uuid.uuid4()), confidence=0.5)

        assert db.flushed == 0

    def test_similar_incident_search_is_not_implemented_yet(self):
        # Documented placeholder: keyword search returns no rows until pgvector lands.
        assert search_similar_incidents("checkout latency", severity="sev-2", top_k=3) == []
        assert incident_service.search_similar_incidents("anything") == []
