"""Crash and commit-failure coverage for full lab publication (#439)."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.lab import LabBuildReceipt, LabMeta
from app.models.user import User
from app.services import lab_build_store as store
from app.services.lab_service import _empty_lab_json

pytestmark = pytest.mark.asyncio
TARGET = "team/lab.json"


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "LABS_DIR", tmp_path / "labs")
    monkeypatch.setattr(get_settings(), "BASE_DATA_DIR", tmp_path)
    engine = create_engine(f"sqlite:///{tmp_path / 'build.db'}")

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    for model in (User, LabMeta, LabBuildReceipt):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(username="alice", name="Alice", email="alice@example.test"))
        db.commit()

    @contextmanager
    def open_session():
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            methods = {name: AsyncMock(wraps=getattr(session, name))
                       for name in ("execute", "flush", "get", "delete", "rollback", "commit")}
            yield SimpleNamespace(add=session.add, **methods)

    yield open_session
    engine.dispose()


async def build(db, assemble=None):
    def default_assemble():
        return _empty_lab_json(str(uuid4()), {"name": "lab"}), {"refs": {}}

    return await store.persist_lab_build(
        db, owner="alice", filename=TARGET, request_digest="a" * 64,
        idempotency_key="retry-me", assemble=assemble or default_assemble,
    )


@pytest.mark.parametrize("file_published", [False, True])
async def test_restart_recovers_exact_published_state(monkeypatch, sessions, file_published):
    class ProcessDied(BaseException):
        pass

    original = store._publish

    def interrupted(filename, data):
        if file_published:
            original(filename, data)
        raise ProcessDied

    with monkeypatch.context() as patch:
        patch.setattr(store, "_publish", interrupted)
        with sessions() as db, pytest.raises(ProcessDied):
            await build(db)

    with sessions() as db:
        await store.recover_pending_builds(db)
        labs = (await db.execute(select(LabMeta))).scalars().all()
        receipts = (await db.execute(select(LabBuildReceipt))).scalars().all()
        assert len(labs) == len(receipts) == int(file_published)
        if file_published:
            assert receipts[0].registration is None
            assert labs[0].owner == "alice"
            _, replayed = await build(db, lambda: pytest.fail("replay re-evaluated design"))
            assert replayed
        else:
            _, replayed = await build(db)
            assert not replayed


@pytest.mark.parametrize("commit_ack_lost", [False, True])
async def test_failed_registration_commit_uses_actual_database_outcome(sessions, commit_ack_lost):
    with sessions() as db:
        commit = db.commit

        async def fail_second_commit():
            if commit.await_count == 1:
                db.commit = commit
                if commit_ack_lost:
                    await commit()
                raise OSError("injected commit failure")
            await commit()

        db.commit = fail_second_commit
        if commit_ack_lost:
            _, replayed = await build(db)
            assert not replayed
        else:
            with pytest.raises(OSError, match="injected"):
                await build(db)

    with sessions() as db:
        saved = (await db.execute(select(LabMeta))).scalars().all()
        receipts = (await db.execute(select(LabBuildReceipt))).scalars().all()
        assert len(saved) == len(receipts) == int(commit_ack_lost)
        assert (get_settings().LABS_DIR / TARGET).exists() == commit_ack_lost
        if saved:
            await db.delete(saved[0])
            await db.commit()
            assert not (await db.execute(select(LabBuildReceipt))).scalars().all()



async def test_retry_after_move_does_not_recreate_original_lab(sessions):
    with sessions() as db:
        await build(db)
        lab = (await db.execute(select(LabMeta))).scalar_one()
        destination = "team/moved.json"
        root = get_settings().LABS_DIR
        (root / TARGET).rename(root / destination)
        lab.filename = destination
        lab.path = "/" + destination
        await db.commit()
        with pytest.raises(FileExistsError):
            await build(db, lambda: pytest.fail("a moved lab should not be rebuilt"))
        assert not (root / TARGET).exists()
        assert list((await db.execute(select(LabMeta.filename))).scalars()) == [destination]
