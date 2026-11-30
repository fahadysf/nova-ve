# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""One throttle for refused bearer credentials, shared by every door (#438).

REST, the event WebSocket and ``/mcp`` all accept personal access tokens, and
each refusal costs a database lookup and an audit row. They count refusals
here, per client address, so that guessing cannot move to another door.

* Only a credential that was checked and refused counts. A successful check
  never does, and neither does a check that failed to complete.
* Once an address reaches the limit, an unfamiliar credential is refused
  *before* it is checked: no lookup, no audit row.
* A credential this address has already authenticated with is still checked,
  so someone else's bad tokens behind the same proxy or NAT do not stop a
  working client. The moment it is refused it loses that standing.
* Refusals while the door is closed do not extend it. It reopens when the
  oldest counted failure leaves the window.

State is process-local and bounded: a fixed number of addresses with a fixed
number of timestamps each, and a fixed number of familiar credentials, kept
only as digests. It is touched between awaits on the event loop, so it needs
no lock.
"""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.request_context import client_ip

WINDOW_SECONDS = 60
FAILURE_LIMIT = 30
MAX_PEERS = 4096
MAX_FAMILIAR = 4096

#: The wording and machine-readable cause every door answers with.
THROTTLED_MESSAGE = "Too many invalid credentials. Retry later."
THROTTLED_REASON = "authentication_throttled"

_Principal = TypeVar("_Principal")


class AuthThrottled(Exception):
    """The credential was not checked; try again in ``retry_after`` seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(THROTTLED_MESSAGE)
        self.retry_after = retry_after


class AuthFailureThrottle:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        #: Failure times per address, least recently active address first.
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()
        #: Checks under way per address. Empty whenever nothing is running.
        self._pending: dict[str, int] = {}
        #: (address, credential digest) pairs that have authenticated.
        self._familiar: OrderedDict[tuple[str, bytes], None] = OrderedDict()

    async def guard(
        self,
        credential: str,
        verify: Callable[[], Awaitable[_Principal | None]],
        *,
        peer: str | None = None,
    ) -> _Principal | None:
        """Run ``verify`` for ``credential`` if the client may still try one.

        Returns what ``verify`` returns; ``None`` means refused and is
        counted. Raises :class:`AuthThrottled`, without calling ``verify``,
        when the address has used up its failures. An exception from
        ``verify`` passes through uncounted.

        ``peer`` defaults to the current request's client address.

        Checks under way count against the allowance too, so a simultaneous
        burst of guesses cannot all slip in before the first one is refused.
        """
        peer = peer or client_ip() or "unknown"
        key = (peer, hashlib.sha256(credential.encode("utf-8", "surrogatepass")).digest())
        familiar = key in self._familiar
        if not familiar:
            self._reserve(peer)
        try:
            principal = await verify()
            if principal is None:
                self._familiar.pop(key, None)
                self._record(peer)
            else:
                self._remember(key)
            return principal
        finally:
            if not familiar:
                self._release(peer)

    def reset(self) -> None:
        self._failures.clear()
        self._pending.clear()
        self._familiar.clear()

    def _reserve(self, peer: str) -> None:
        now = self._clock()
        failures = self._failures.get(peer)
        if failures is not None:
            while failures and now - failures[0] >= WINDOW_SECONDS:
                failures.popleft()
            if not failures:
                del self._failures[peer]
        count = len(failures) if failures else 0
        if count >= FAILURE_LIMIT:
            # An address that keeps knocking is the last one to forget.
            self._failures.move_to_end(peer)
            raise AuthThrottled(max(1, int(WINDOW_SECONDS - (now - failures[0])) + 1))
        pending = self._pending.get(peer, 0)
        if count + pending >= FAILURE_LIMIT:
            # Waiting on checks already running; those settle in moments.
            raise AuthThrottled(1)
        self._pending[peer] = pending + 1

    def _release(self, peer: str) -> None:
        remaining = self._pending.get(peer, 0) - 1
        if remaining > 0:
            self._pending[peer] = remaining
        else:
            self._pending.pop(peer, None)

    def _record(self, peer: str) -> None:
        failures = self._failures.get(peer)
        if failures is None:
            if len(self._failures) >= MAX_PEERS:
                self._failures.popitem(last=False)
            failures = self._failures[peer] = deque(maxlen=FAILURE_LIMIT)
        failures.append(self._clock())
        self._failures.move_to_end(peer)

    def _remember(self, key: tuple[str, bytes]) -> None:
        self._familiar[key] = None
        self._familiar.move_to_end(key)
        if len(self._familiar) > MAX_FAMILIAR:
            self._familiar.popitem(last=False)


#: The process-wide instance every door shares.
auth_throttle = AuthFailureThrottle()
