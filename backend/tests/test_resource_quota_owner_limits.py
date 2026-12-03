# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""``ResourceQuotaService.owner_limits`` against a real database (#578).

The service runs on an async session, where reading an expired ORM attribute
lazy-loads outside the async context and raises ``MissingGreenlet``. The shim
below runs the statements on a synchronous SQLite session and closes it on
rollback, so any read of ORM state after the rollback fails here too.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.lab import LabMeta
from app.models.user import User
from app.services.resource_quota import ResourceQuotaError, ResourceQuotaService

pytestmark = pytest.mark.asyncio

#: The real method: conftest replaces it for every test, because the suite has no database.
OWNER_LIMITS = ResourceQuotaService.owner_limits


@pytest.fixture(autouse=True)
def _real_owner_limits(monkeypatch):
    monkeypatch.setattr(ResourceQuotaService, "owner_limits", OWNER_LIMITS)


class _ClosingSession:
    """The async session calls ``owner_limits`` makes; nothing can load after a rollback."""

    def __init__(self, engine) -> None:
        self._session = Session(engine)

    async def execute(self, statement):
        return self._session.execute(statement)

    async def rollback(self):
        self._session.rollback()
        self._session.close()


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'quota.db'}")
    for model in (User, LabMeta):
        model.__table__.create(engine)
    with Session(engine) as seed:
        for name, cpu, ram in (("limited", 2, 2048), ("unlimited", -1, -1)):
            seed.add(User(username=name, email=f"{name}@example.test", name=name, role="user",
                          folder=f"/{name}", cpu=cpu, ram=ram))
        for filename, owner in (("limited/lab.json", "limited"), ("unlimited/lab.json", "unlimited"),
                                ("orphan/lab.json", ""), ("gone/lab.json", "nobody")):
            seed.add(LabMeta(filename=filename, name=filename, path=f"/{filename}", owner=owner))
        seed.commit()
    yield engine
    engine.dispose()


@pytest.mark.parametrize("filename,expected", [
    ("limited/lab.json", (2, 2048)),
    ("/limited/lab.json", (2, 2048)),
    ("unlimited/lab.json", (-1, -1)),
    ("unregistered/lab.json", None),
])
async def test_the_owners_limits_are_read_before_the_session_is_released(engine, filename, expected):
    assert await ResourceQuotaService().owner_limits(_ClosingSession(engine), filename) == expected


@pytest.mark.parametrize("filename", ["orphan/lab.json", "gone/lab.json"])
async def test_an_owner_that_cannot_be_resolved_is_an_error(engine, filename):
    with pytest.raises(ResourceQuotaError, match="could not be resolved"):
        await ResourceQuotaService().owner_limits(_ClosingSession(engine), filename)
