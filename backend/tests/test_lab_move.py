# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Lab move endpoint (#285): the JSON file and the LabMeta DB row move
together — collision fails with 409, DB failure rolls the file back, and
the source is access-checked and the destination is folder-scoped."""

import json
from types import SimpleNamespace

import pytest

from app.routers.labs import move_lab
from app.schemas.lab import LabMoveRequest
from app.services.audit_service import AuditEvent
from app.services.console_recording import ConsoleRecordingService, lab_recordings_dir
from app.services.lab_service import LabService


class _FakeDb:
    """Records commits; can be told to fail the first one."""

    def __init__(self, fail_commit=False):
        self.commits = 0
        self.fail_commit = fail_commit

    async def commit(self):
        self.commits += 1
        if self.fail_commit:
            raise RuntimeError("db boom")


class _FakeLabService(LabService):
    """Stub-DB style from test_ghost_labs.py: subclasses the real service
    so static helpers stay genuine, overrides the DB-touching parts."""

    instances = []
    row = None

    def __init__(self, db):
        self.db = db
        _FakeLabService.instances.append(self)

    async def get_lab_by_filename(self, filename):
        return self.row


def _lab_row(filename: str, owner: str = "alpha"):
    return SimpleNamespace(filename=filename, path=f"/{filename}", owner=owner)


def _scoped_user():
    return SimpleNamespace(role="user", folder="/lanes/alpha", username="alpha")


def _admin():
    return SimpleNamespace(role="admin", folder="", username="admin")


@pytest.fixture()
def labs_env(tmp_path, monkeypatch):
    labs_dir = tmp_path / "labs"
    (labs_dir / "lanes" / "alpha").mkdir(parents=True)
    monkeypatch.setattr(
        "app.services.lab_service.get_settings",
        lambda: SimpleNamespace(LABS_DIR=labs_dir),
    )
    monkeypatch.setattr(
        "app.routers.labs.get_settings",
        lambda: SimpleNamespace(LABS_DIR=labs_dir),
    )
    monkeypatch.setattr("app.routers.labs.LabService", _FakeLabService)
    _FakeLabService.instances = []
    _FakeLabService.row = None
    return labs_dir


async def _move(lab_path, target_folder, user, db):
    return await move_lab(
        lab_path,
        LabMoveRequest(target_folder=target_folder),
        current_user=user,
        db=db,
    )


@pytest.mark.asyncio
async def test_move_updates_file_location_and_db_row(labs_env):
    source = labs_env / "lanes" / "alpha" / "foo.json"
    source.write_text("{}")
    row = _lab_row("lanes/alpha/foo.json")
    _FakeLabService.row = row
    db = _FakeDb()

    payload = await _move("lanes/alpha/foo.json", "/Shared", _scoped_user(), db)

    assert payload["code"] == 200
    assert payload["status"] == "success"
    assert not source.exists()
    assert (labs_env / "Shared" / "foo.json").is_file()
    assert row.filename == "Shared/foo.json"
    assert row.path == "/Shared/foo.json"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_move_conflict_returns_409(labs_env):
    source = labs_env / "lanes" / "alpha" / "foo.json"
    source.write_text("{}")
    (labs_env / "Shared").mkdir()
    (labs_env / "Shared" / "foo.json").write_text("{}")
    _FakeLabService.row = _lab_row("lanes/alpha/foo.json")
    db = _FakeDb()

    payload = await _move("lanes/alpha/foo.json", "/Shared", _scoped_user(), db)

    assert payload["code"] == 409
    assert payload["status"] == "fail"
    assert source.is_file()
    assert db.commits == 0


@pytest.mark.asyncio
async def test_move_rolls_file_back_when_db_commit_fails(labs_env):
    source = labs_env / "lanes" / "alpha" / "foo.json"
    source.write_text("{}")
    row = _lab_row("lanes/alpha/foo.json")
    _FakeLabService.row = row
    db = _FakeDb(fail_commit=True)

    payload = await _move("lanes/alpha/foo.json", "/Shared", _scoped_user(), db)

    assert payload["code"] == 500
    assert payload["status"] == "fail"
    assert source.is_file()
    assert not (labs_env / "Shared" / "foo.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_commit, start_during_move", [(False, False), (True, False), (True, True)])
async def test_move_relocates_open_recording_and_rolls_it_back_on_commit_failure(
    labs_env, monkeypatch, fail_commit, start_during_move,
):
    source = labs_env / "lanes" / "alpha" / "foo.json"
    target = labs_env / "Shared" / "foo.json"
    source.write_text('{"schema": 2, "id": "lab-id"}')
    _FakeLabService.row = _lab_row("lanes/alpha/foo.json")
    service = ConsoleRecordingService()
    monkeypatch.setattr("app.routers.labs.get_console_recorder", lambda: service)
    session = await service.start_session(
        lab_id="lab-id", lab_file=source, lab_name="lab", node_id=1, node_name="R1",
        target_host="127.0.0.1", target_port=1, username="alpha", listen_host="127.0.0.1",
    )
    assert session is not None

    class MoveDb(_FakeDb):
        async def commit(self):
            if start_during_move:
                assert service.find(target, "lab-id", 1, "primary", "alpha") is session
                session.start_recording()
            await super().commit()

    try:
        if not start_during_move:
            session.start_recording()
            session._record("o", "first entry\n")

        payload = await _move("lanes/alpha/foo.json", "/Shared", _scoped_user(), MoveDb(fail_commit))
        recording_id = session.status()["recording_id"]

        active_lab, other_lab = (source, target) if fail_commit else (target, source)
        active_recordings = lab_recordings_dir(active_lab, "lab-id")
        other_recordings = lab_recordings_dir(other_lab, "lab-id")
        cast_path = active_recordings / "1" / recording_id.partition("--")[2]
        assert payload["code"] == (500 if fail_commit else 200)
        assert active_lab.is_file() and not other_lab.exists()
        assert service.find(active_lab, "lab-id", 1, "primary", "alpha") is session
        assert service.find(other_lab, "lab-id", 1, "primary", "alpha") is None
        assert service.is_active(cast_path)
        assert not other_recordings.exists()

        session._record("o", "second entry\n")
        session.stop_recording()
        header = json.loads(cast_path.read_text().splitlines()[0])
        assert header["nova"]["stopped_at"]
        assert "second entry" in cast_path.with_suffix(".log").read_text()
    finally:
        await service.close_all()


@pytest.mark.asyncio
async def test_move_denied_for_another_owners_private_lab(labs_env):
    (labs_env / "lanes" / "beta").mkdir()
    beta_lab = labs_env / "lanes" / "beta" / "foo.json"
    beta_lab.write_text("{}")
    _FakeLabService.row = _lab_row("lanes/beta/foo.json", owner="beta")
    db = _FakeDb()

    payload = await _move("lanes/beta/foo.json", "/lanes/alpha", _scoped_user(), db)

    assert payload["code"] == 403
    assert beta_lab.is_file()
    assert db.commits == 0


@pytest.mark.asyncio
async def test_move_denied_for_cross_scope_target(labs_env):
    source = labs_env / "lanes" / "alpha" / "foo.json"
    source.write_text("{}")
    (labs_env / "lanes" / "beta").mkdir()
    _FakeLabService.row = _lab_row("lanes/alpha/foo.json")
    db = _FakeDb()

    payload = await _move("lanes/alpha/foo.json", "/lanes/beta", _scoped_user(), db)

    assert payload["code"] == 403
    assert source.is_file()
    assert db.commits == 0


@pytest.mark.asyncio
async def test_scoped_user_moves_lab_from_shared_to_own_root(labs_env):
    (labs_env / "Shared").mkdir()
    shared_lab = labs_env / "Shared" / "foo.json"
    shared_lab.write_text("{}")
    row = _lab_row("Shared/foo.json")
    _FakeLabService.row = row
    db = _FakeDb()

    payload = await _move("Shared/foo.json", "/lanes/alpha", _scoped_user(), db)

    assert payload["code"] == 200
    assert (labs_env / "lanes" / "alpha" / "foo.json").is_file()
    assert row.filename == "lanes/alpha/foo.json"
    assert row.path == "/lanes/alpha/foo.json"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["beta", None], ids=["foreign-owned", "unregistered"])
@pytest.mark.parametrize(("destination", "code"), [("/lanes/alpha", 403), ("/Shared/Archive", 200)])
async def test_shared_lab_cannot_be_made_private_without_ownership(labs_env, owner, destination, code):
    shared_lab = labs_env / "Shared" / "foo.json"
    shared_lab.parent.mkdir()
    shared_lab.write_text("{}")
    _FakeLabService.row = _lab_row("Shared/foo.json", owner) if owner is not None else None

    payload = await _move("Shared/foo.json", destination, _scoped_user(), _FakeDb())

    assert payload["code"] == code
    assert shared_lab.is_file() == (code == 403)
    assert (labs_env / destination.lstrip("/") / shared_lab.name).is_file() == (code == 200)


@pytest.mark.asyncio
async def test_move_source_not_found_returns_404(labs_env):
    _FakeLabService.row = None
    db = _FakeDb()

    payload = await _move("lanes/alpha/missing.json", "/Shared", _scoped_user(), db)

    assert payload["code"] == 404
    assert payload["status"] == "fail"


@pytest.mark.asyncio
async def test_admin_can_move_anywhere(labs_env):
    (labs_env / "lanes" / "beta").mkdir()
    beta_lab = labs_env / "lanes" / "beta" / "foo.json"
    beta_lab.write_text("{}")
    row = _lab_row("lanes/beta/foo.json")
    _FakeLabService.row = row
    db = _FakeDb()

    payload = await _move("lanes/beta/foo.json", "/Shared", _admin(), db)

    assert payload["code"] == 200
    assert (labs_env / "Shared" / "foo.json").is_file()
    assert row.filename == "Shared/foo.json"
    assert row.path == "/Shared/foo.json"


# ---------------------------------------------------------------------------
# Activity trail (#297)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_move_is_audited_with_both_ends_of_the_move(labs_env, audit_events):
    (labs_env / "lanes" / "alpha" / "foo.json").write_text("{}")
    row = _lab_row("lanes/alpha/foo.json")
    row.name = "Foo Lab"
    _FakeLabService.row = row

    payload = await _move("lanes/alpha/foo.json", "/Shared", _scoped_user(), _FakeDb())

    assert payload["code"] == 200
    assert audit_events == [
        AuditEvent(
            event="lab.move",
            actor="alpha",
            target_type="lab",
            target_id="/Shared/foo.json",
            target_name="Foo Lab",
            lab_path="/Shared/foo.json",
            detail={"from": "/lanes/alpha/foo.json", "to": "/Shared/foo.json"},
        )
    ]


@pytest.mark.asyncio
async def test_a_refused_move_leaves_no_audit_row(labs_env, audit_events):
    (labs_env / "lanes" / "alpha" / "foo.json").write_text("{}")
    (labs_env / "Shared").mkdir()
    (labs_env / "Shared" / "foo.json").write_text("{}")  # target taken → 409

    payload = await _move("lanes/alpha/foo.json", "/Shared", _admin(), _FakeDb())

    assert payload["code"] == 409
    assert audit_events == []


@pytest.mark.asyncio
async def test_a_lab_without_a_database_row_is_named_by_its_file(labs_env, audit_events):
    (labs_env / "lanes" / "alpha" / "bar.json").write_text("{}")
    _FakeLabService.row = None

    payload = await _move("lanes/alpha/bar.json", "/Shared", _admin(), _FakeDb())

    assert payload["code"] == 200
    assert audit_events[0].target_name == "bar"
