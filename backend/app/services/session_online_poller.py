# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Background ``users.online`` reconciliation (#475).

The online badge used to be a login-time latch: only an explicit logout
could clear it, so any session that ended by timeout (or a lost browser)
left the user "online" in the Users view forever — including across
backend restarts, since the flag lives in Postgres. One asyncio task now
sweeps on a fixed cadence (and once at startup, via the sweep-first loop
shape) flipping every user whose DB session is gone or expired.
"""

import asyncio
import logging

from app.config import Settings

_logger = logging.getLogger(__name__)


async def run_session_online_reconcile(settings: Settings) -> None:
    """Sweep stale ``online`` flags every ``SESSION_ONLINE_SWEEP_SECONDS`` (#475).

    The first sweep runs immediately so a restart reconciles the flag even
    at long cadences; failures are logged and retried, never fatal.
    """
    from app.database import async_session_maker
    from app.services.auth_service import reconcile_stale_online_sessions

    _logger.info(
        "Session online reconciler starting (%ss cadence)", settings.SESSION_ONLINE_SWEEP_SECONDS
    )
    while True:
        try:
            async with async_session_maker() as session:
                flipped = await reconcile_stale_online_sessions(session)
                if flipped:
                    _logger.info(
                        "online reconcile: marked %d stale user(s) offline", flipped
                    )
        except Exception:
            _logger.exception("Session online reconcile cycle failed")
        await asyncio.sleep(settings.SESSION_ONLINE_SWEEP_SECONDS)
