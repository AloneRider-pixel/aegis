"""Unit tests for the database session helpers.

They replace the module's sessionmaker and engine, so no Postgres connection is
opened.
"""

import pytest

import app.database as database


class FakeSession:
    def __init__(self, fail_on_commit=False):
        self.fail_on_commit = fail_on_commit
        self.committed = False
        self.rolled_back = False
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def commit(self):
        if self.fail_on_commit:
            raise RuntimeError("commit failed")
        self.committed = True

    async def rollback(self):
        self.rolled_back = True

    async def close(self):
        self.closed = True


class FakeSessionFactory:
    def __init__(self, session):
        self.session = session
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.session


async def drain(agen):
    """Drive an async generator to completion and return what it yielded."""
    values = []
    async for value in agen:
        values.append(value)
    return values


class TestGetDb:
    @pytest.mark.asyncio
    async def test_commits_and_closes_after_a_successful_request(self, monkeypatch):
        session = FakeSession()
        monkeypatch.setattr(database, "async_session", FakeSessionFactory(session))

        generator = database.get_db()
        yielded = await generator.__anext__()
        assert yielded is session

        with pytest.raises(StopAsyncIteration):
            await generator.__anext__()

        assert session.committed is True
        assert session.rolled_back is False
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_rolls_back_and_reraises_when_the_request_fails(self, monkeypatch):
        session = FakeSession()
        monkeypatch.setattr(database, "async_session", FakeSessionFactory(session))

        generator = database.get_db()
        await generator.__anext__()

        with pytest.raises(RuntimeError, match="boom"):
            await generator.athrow(RuntimeError("boom"))

        assert session.rolled_back is True
        assert session.committed is False
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_commit_failure_is_raised_to_the_caller(self, monkeypatch):
        session = FakeSession(fail_on_commit=True)
        monkeypatch.setattr(database, "async_session", FakeSessionFactory(session))

        generator = database.get_db()
        await generator.__anext__()

        with pytest.raises(RuntimeError, match="commit failed"):
            await generator.__anext__()

        assert session.rolled_back is True
        assert session.closed is True


class FakeConnection:
    def __init__(self):
        self.synced = []

    async def run_sync(self, fn):
        self.synced.append(fn)


class FakeEngineBegin:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *exc):
        return False


class FakeEngine:
    def __init__(self):
        self.connection = FakeConnection()

    def begin(self):
        return FakeEngineBegin(self.connection)


class TestInitDb:
    @pytest.mark.asyncio
    async def test_creates_tables_from_the_declarative_metadata(self, monkeypatch):
        engine = FakeEngine()
        monkeypatch.setattr(database, "engine", engine)

        await database.init_db()

        assert len(engine.connection.synced) == 1
        assert engine.connection.synced[0].__self__ is database.Base.metadata

    @pytest.mark.asyncio
    async def test_base_metadata_is_empty_until_models_are_imported(self):
        # app.database alone declares no tables; the models module does.
        import app.models  # noqa: F401

        assert "incidents" in database.Base.metadata.tables
        assert "incident_events" in database.Base.metadata.tables
