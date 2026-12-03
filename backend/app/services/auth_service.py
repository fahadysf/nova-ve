# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import uuid
import time
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import inspect as sa_inspect, or_, select, update
from sqlalchemy.orm.attributes import set_committed_value
from app.models.user import User
from app.config import get_settings
from app.core.security import hash_password, verify_password

settings = get_settings()
MIN_SESSION_MAX_AGE = 14400
#: Renew ``session_expires`` at most once per interval, so a burst of
#: requests takes the ``users`` row lock and WAL fsync once per minute
#: instead of on every request.
SESSION_EXTEND_INTERVAL = 60


def _set_committed(obj, key: str, value) -> None:
    """Mirror a value the database already holds onto ``obj``.

    The session uses ``expire_on_commit=False``, so a plain assignment would
    mark the instance dirty and a later commit in the same request would
    flush a second, unguarded ``UPDATE``. ``set_committed_value`` records the
    value as already persisted. Non-mapped stand-ins (tests) get a plain
    assignment.
    """
    if sa_inspect(obj, raiseerr=False) is None:
        setattr(obj, key, value)
    else:
        set_committed_value(obj, key, value)


def session_max_age_seconds() -> int:
    return max(int(settings.SESSION_MAX_AGE), MIN_SESSION_MAX_AGE)


class AuthService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def authenticate(self, username: str, password: str) -> User | None:
        result = await self.db.execute(select(User).where(User.username == username))
        user = result.scalar_one_or_none()
        if not user or not user.password_hash:
            return None
        if verify_password(password, user.password_hash):
            return user
        return None

    async def create_user(
        self,
        username: str,
        password: str,
        email: str,
        name: str,
        role: str = "user",
        **kwargs,
    ) -> User:
        """Create a new user with an Argon2-hashed password."""
        user = User(
            username=username,
            password_hash=hash_password(password),
            email=email,
            name=name,
            role=role,
            **kwargs,
        )
        self.db.add(user)
        await self.db.commit()
        await self.db.refresh(user)
        return user

    async def create_session(self, user: User, *, ip: str | None = None) -> str:
        token = str(uuid.uuid4())
        now = int(time.time())
        user.session_token = token
        user.session_expires = now + session_max_age_seconds()
        user.online = True
        # #297: last-login tracking for the Users management view. Only this
        # sign-in path stamps it — validate_session runs on every request
        # and must not.
        user.last_login = now
        if ip:
            user.ip = ip
        await self.db.commit()
        return token

    async def validate_session(self, token: str, username: str) -> User | None:
        now = int(time.time())
        result = await self.db.execute(
            select(User).where(
                User.username == username,
                User.session_token == token,
                User.session_expires > now,
            )
        )
        user = result.scalar_one_or_none()
        if user:
            new_expires = now + session_max_age_seconds()
            extend_threshold = new_expires - SESSION_EXTEND_INTERVAL
            needs_extend = user.session_expires <= extend_threshold
            needs_online = not user.online
            if needs_extend or needs_online:
                # Guard the UPDATE on session_token and the same staleness
                # predicate so concurrent callers or a concurrent logout cannot
                # overwrite a newer token or stamp stale expiry values.
                await self.db.execute(
                    update(User)
                    .where(
                        User.username == username,
                        User.session_token == token,
                        or_(
                            User.session_expires <= extend_threshold,
                            User.online.is_(False),
                        ),
                    )
                    .values(session_expires=new_expires, online=True)
                    .execution_options(synchronize_session=False)
                )
                await self.db.commit()
                _set_committed(user, "session_expires", new_expires)
                if needs_online:
                    _set_committed(user, "online", True)
        return user

    async def destroy_session(self, user: User) -> None:
        user.session_token = None
        user.session_expires = None
        user.online = False
        await self.db.commit()


async def reconcile_stale_online_sessions(db: AsyncSession) -> int:
    """Mark users offline whose session ended without a logout (#475).

    ``online`` used to be cleared only by ``destroy_session``, which the
    logout endpoint guards behind a session re-validation — so any session
    that ended by timeout (or a lost browser) left ``online = True`` in the
    Users view forever, surviving backend restarts since the flag lives in
    Postgres. One UPDATE flips every user whose session is gone or expired;
    a concurrent ``validate_session`` extension re-checks the predicate
    against the committed row (READ COMMITTED), so a live session is never
    racing-flipped offline. Returns the number of users flipped.
    """
    now = int(time.time())
    result = await db.execute(
        update(User)
        .where(
            User.online.is_(True),
            or_(
                User.session_token.is_(None),
                User.session_expires.is_(None),
                User.session_expires <= now,
            ),
        )
        .values(online=False)
    )
    await db.commit()
    return max(result.rowcount or 0, 0)
