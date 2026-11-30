# SPDX-License-Identifier: Apache-2.0

"""Shared stand-ins for the personal access token tests (#438).

The suite runs without a database server (#297). Token authentication,
however, is mostly SQL — a digest lookup, a count under a row lock, a
throttled update — so these tests run the real ORM statements over the
standard library's SQLite driver through :class:`AsyncFacade`, the
``AsyncSession`` stand-in the cluster tests already use.
"""

import json
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.models.api_token import ApiToken
from app.models.lab import LabMeta
from app.models.user import User
from app.routers import api_tokens
from app.schemas.user import UserRead

from tests.cluster_fakes import AsyncFacade as AsyncFacade

#: A fixed "now" the tests move deliberately: expiry, retention and the
#: issue window all read the clock through ``time.time``.
BASE_TIME = 1_800_000_000


def user_row(username="alice", role="user", **overrides) -> User:
    base = {"email": f"{username}@example.test", "name": username.title(), "folder": "/"}
    base.update(overrides)
    return User(username=username, role=role, **base)


def account(username="alice", role="user", folder="/") -> UserRead:
    """A ``UserRead`` for session overrides and direct service calls."""
    return UserRead(username=username, email=f"{username}@example.test", name=username.title(), role=role, folder=folder)


def session_cookies(username="root") -> dict:
    """The cookies of a valid browser session for an account seeded by
    :func:`user_row` with ``session_token="sess-<username>"``."""
    return {"nova_session": f"sess-{username}", "nova_user": username}


def with_session(username="root", role="admin", **overrides) -> User:
    """An account row that also holds a live browser session."""
    return user_row(
        username, role, session_token=f"sess-{username}", session_expires=BASE_TIME + 3600, online=True, **overrides
    )


def seed(engine, *rows) -> None:
    with Session(engine) as session:
        session.add_all(rows)
        session.commit()


def token_engine(path: Path):
    """SQLite with the tables token management touches, foreign keys on."""
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    for model in (User, ApiToken, LabMeta):
        model.__table__.create(engine)
    return engine


def rows(engine, model):
    """Every stored row of ``model``, read through its own session."""
    with Session(engine) as session:
        return list(session.scalars(select(model)))


def touch(engine, model, primary_key, **values) -> None:
    """Change a stored row directly, as time or an administrator would."""
    with Session(engine) as session:
        row = session.get(model, primary_key)
        for name, value in values.items():
            setattr(row, name, value)
        session.commit()


def delete_account(engine, username) -> None:
    with Session(engine) as session:
        session.delete(session.get(User, username))
        session.commit()


def token_app() -> FastAPI:
    """Just the token router, for the lead has not mounted it yet."""
    app = FastAPI()
    app.include_router(api_tokens.router)
    return app


def bearer(raw_token: str) -> dict:
    return {"Authorization": f"Bearer {raw_token}"}


def lab_document(name="Lab") -> dict:
    return {
        "schema": 2,
        "id": f"pat-{name.lower()}",
        "meta": {"name": name},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {"1": {"id": 1, "name": "n1", "type": "docker", "template": "docker", "status": 0, "interfaces": []}},
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }


def write_lab(labs_dir: Path, relative: str, name="Lab") -> Path:
    path = labs_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lab_document(name)))
    return path
