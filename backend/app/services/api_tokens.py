# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Personal access tokens (#438): issuance, verification and REST policy.

A token is how a non-browser client — an MCP client, a script — acts as an
account. Its secret is shown once, at creation; the database keeps a
SHA-256 digest, the public prefix, the owner, the granted scopes, an
optional folder/lab restriction, expiry, last use and revocation state.

Three rules shape everything here.

* **A token never exceeds its account.** The scopes a token effectively
  holds are its grants intersected with what the account may do today:
  ``admin`` counts only while the account is an administrator, and an
  expired, not-yet-started or deleted account has no usable tokens.
* **A token never exceeds its grant.** Every REST route a token may call
  is listed in :data:`REST_PAT_ROUTES` with the scope it needs, and
  anything unlisted is refused. A restricted token must also stay inside
  its ``lab_prefix``.
* **The secret never persists or leaks.** Only its digest is stored, the
  raw value exists in the creation response, and the audit trail names a
  token by its public prefix.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.api_token import ApiToken
from app.models.user import User
from app.request_context import CREDENTIAL_SCOPE_KEY as CREDENTIAL_SCOPE_KEY
from app.request_context import current_credential as current_credential
from app.schemas.api_token import (
    MAX_EXPIRES_IN_DAYS,
    MIN_EXPIRES_IN_DAYS,
    ApiTokenRead,
    canonical_scopes,
)
from app.schemas.user import UserRead
from app.services import audit_service

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Token format
# ---------------------------------------------------------------------------

#: Every personal access token starts with this, so a bearer credential can
#: be told apart from a login JWT before anything is looked up.
PAT_PREFIX = "nova_pat_"
# 32 bytes of ``secrets`` entropy render as 43 url-safe base64 characters.
_SECRET_BYTES = 32
_SECRET_CHARS = 43
_TOKEN_RE = re.compile(re.escape(PAT_PREFIX) + rf"[A-Za-z0-9_-]{{{_SECRET_CHARS}}}")
# Leading random characters shown in listings: enough to tell tokens apart,
# with 185 bits of the secret still unknown to anyone who sees them.
_PUBLIC_PREFIX_CHARS = 12


def generate_token() -> tuple[str, str, str]:
    """A fresh secret with its public prefix and its digest."""
    raw = PAT_PREFIX + secrets.token_urlsafe(_SECRET_BYTES)
    return raw, public_prefix(raw), digest_token(raw)


def public_prefix(raw_token: str) -> str:
    """The non-secret part of a token, as listings and audit rows show it."""
    return raw_token[: len(PAT_PREFIX) + _PUBLIC_PREFIX_CHARS]


def digest_token(raw_token: str) -> str:
    """What the database stores instead of the secret."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def is_pat(raw_token: Any) -> bool:
    """Whether ``raw_token`` has the exact shape of a token this server issued."""
    return isinstance(raw_token, str) and _TOKEN_RE.fullmatch(raw_token) is not None


def is_pat_attempt(raw_token: Any) -> bool:
    """Whether the caller *claims* to present a token, well-formed or not.

    The claim is what makes a credential authoritative: once a bearer value
    starts with :data:`PAT_PREFIX`, only the token decides the request, so a
    malformed one is refused instead of falling back to a browser session
    that happens to be present.
    """
    return isinstance(raw_token, str) and raw_token.startswith(PAT_PREFIX)


def pat_from_authorization(value: str | None) -> str | None:
    """The raw token an ``Authorization`` header presents, or ``None``.

    For transports without the HTTP bearer dependency (a WebSocket
    handshake, an MCP session). ``None`` means the header is absent, uses
    another scheme, or is not a token claim.
    """
    if not value:
        return None
    scheme, _, credential = value.strip().partition(" ")
    credential = credential.strip()
    if scheme.lower() != "bearer" or not is_pat_attempt(credential):
        return None
    return credential


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------

SCOPE_LABS_READ = "labs:read"
SCOPE_LABS_WRITE = "labs:write"
SCOPE_NODES_RUN = "nodes:run"
SCOPE_CONSOLE_CONFIG = "console:config"
SCOPE_ADMIN = "admin"

#: Every scope a token can be granted, in the order responses list them.
SCOPES: tuple[str, ...] = (
    SCOPE_LABS_READ,
    SCOPE_LABS_WRITE,
    SCOPE_NODES_RUN,
    SCOPE_CONSOLE_CONFIG,
    SCOPE_ADMIN,
)

#: What each scope lets its holder do, in the words the settings page shows.
SCOPE_DESCRIPTIONS: dict[str, str] = {
    SCOPE_LABS_READ: (
        "List folders and labs; read topologies, nodes, interfaces, links, "
        "networks, runtime state and the placeable template catalog."
    ),
    SCOPE_LABS_WRITE: (
        "Read access, full-lab creation, and supported edits within the token's grant."
    ),
    SCOPE_NODES_RUN: (
        "Read access, starting and stopping nodes, and wipes approved by your signed-in account."
    ),
    SCOPE_CONSOLE_CONFIG: (
        "Everything in labs:read, plus console output, console snippets, "
        "startup and running configurations, recordings and packet capture."
    ),
    SCOPE_ADMIN: (
        "Read controller capacity and selected administrative data while the account is an administrator; "
        "with Edit topology, transfer other users' labs and folders."
    ),
}

#: The short names the settings page shows next to each scope's checkbox.
SCOPE_LABELS: dict[str, str] = {
    SCOPE_LABS_READ: "Read labs",
    SCOPE_LABS_WRITE: "Edit topology",
    SCOPE_NODES_RUN: "Operate nodes",
    SCOPE_CONSOLE_CONFIG: "Console and config",
    SCOPE_ADMIN: "Administer",
}

#: What holding a scope implies. Acting on a lab means finding it first, so
#: every acting scope carries the read scope. ``admin`` stands alone: an
#: administrator who wants lab access grants it explicitly.
IMPLIED_SCOPES: dict[str, tuple[str, ...]] = {
    SCOPE_LABS_READ: (),
    SCOPE_LABS_WRITE: (SCOPE_LABS_READ,),
    SCOPE_NODES_RUN: (SCOPE_LABS_READ,),
    SCOPE_CONSOLE_CONFIG: (SCOPE_LABS_READ,),
    SCOPE_ADMIN: (),
}

# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

#: Active tokens one account may hold at once.
MAX_ACTIVE_TOKENS_PER_USER = 20
#: Tokens one account may create per :data:`ISSUE_WINDOW_SECONDS`.
MAX_ISSUES_PER_WINDOW = 10
ISSUE_WINDOW_SECONDS = 3600
DEFAULT_EXPIRES_IN_DAYS = 30
#: ``last_used_at`` is written at most this often, so a busy client does not
#: turn every request into a database write.
LAST_USED_WRITE_INTERVAL = 60
#: A revoked or expired token stays listed this long after it ended.
ENDED_TOKEN_RETENTION_SECONDS = 30 * 86400


class ApiTokenError(Exception):
    """A refused token-management request, ready to become an HTTP error."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        reason: str,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        # A stable machine-readable cause, for clients that act on it.
        self.reason = reason
        self.headers = headers


def effective_scopes(granted: Iterable[str], role: str | None) -> frozenset[str]:
    """The scopes a token holds *right now*: its grants that still count,
    each expanded with what it implies.

    The account's current role is the intersection: ``admin`` is dropped the
    moment the account stops being an administrator.
    """
    held = {scope for scope in granted if scope in SCOPES}
    if role != "admin":
        held.discard(SCOPE_ADMIN)
    expanded = set(held)
    for scope in held:
        expanded.update(IMPLIED_SCOPES[scope])
    return frozenset(expanded)


def scope_catalog(role: str | None) -> list[dict[str, Any]]:
    """Every scope with its label, description, implications and availability
    to ``role`` — the catalog the settings page renders instead of a copy of
    its own, so the names can never drift from what the server accepts."""
    return [
        {
            "name": scope,
            "label": SCOPE_LABELS[scope],
            "description": SCOPE_DESCRIPTIONS[scope],
            "implies": list(IMPLIED_SCOPES[scope]),
            "available": scope != SCOPE_ADMIN or role == "admin",
        }
        for scope in SCOPES
    ]


def token_policy() -> dict[str, int]:
    """The limits the settings page shows next to the creation form."""
    return {
        "max_active_tokens": MAX_ACTIVE_TOKENS_PER_USER,
        "max_creations_per_window": MAX_ISSUES_PER_WINDOW,
        "window_seconds": ISSUE_WINDOW_SECONDS,
        "min_expiry_days": MIN_EXPIRES_IN_DAYS,
        "max_expiry_days": MAX_EXPIRES_IN_DAYS,
    }


# ---------------------------------------------------------------------------
# Principal
# ---------------------------------------------------------------------------


def _comparable_lab_path(value: Any) -> str | None:
    """A lab path reduced to the form prefixes compare against, or ``None``
    when it names nothing comparable (empty, or containing ``..``)."""
    text = str(value or "").strip().replace("\\", "/")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


@dataclass(frozen=True)
class PatPrincipal:
    """What an authenticated token establishes about a request.

    ``user`` is the account, re-read at authentication so that the routes
    apply its current access and role checks.
    """

    user: UserRead
    id: uuid.UUID
    #: The scopes in force right now, already expanded — membership here is
    #: the one check callers make.
    scopes: frozenset[str]
    #: Canonical LABS_DIR-relative folder or lab file, or ``None``.
    lab_prefix: str | None = None
    name: str = ""
    prefix: str = ""
    #: Epoch seconds the token expires at; ``None`` only for a principal
    #: built by hand (every issued token expires).
    expires_at: int | None = None
    #: The scopes as granted at creation, before the account's role is applied.
    granted_scopes: frozenset[str] = frozenset()

    @property
    def credential_id(self) -> str:
        """How audit rows name this token: its public prefix."""
        return self.prefix

    def permits_lab(self, canonical_filename: Any) -> bool:
        """Whether the token may touch the lab named by a canonical filename.

        Callers pass the LABS_DIR-relative path after their own
        normalization (``lanes/alpha/lab.json``). A ``lab_prefix`` ending in
        ``.json`` names one lab; otherwise it is a folder and covers its
        whole subtree. An unrestricted token permits every lab.
        """
        if not self.lab_prefix:
            return True
        path = _comparable_lab_path(canonical_filename)
        if path is None:
            return False
        if self.lab_prefix.endswith(".json"):
            return path == self.lab_prefix
        return path == self.lab_prefix or path.startswith(f"{self.lab_prefix}/")


def _account_allows_tokens(user: Any, now: int) -> bool:
    """The account lifecycle as it applies to tokens.

    ``expiration`` and ``datestart`` are epoch seconds with ``-1`` for "no
    bound", the convention of the ``users`` table.
    """
    expiration = getattr(user, "expiration", -1)
    if expiration is not None and expiration > 0 and now >= expiration:
        return False
    datestart = getattr(user, "datestart", -1)
    if datestart is not None and datestart > 0 and now < datestart:
        return False
    return True


def _principal_from_row(row: ApiToken, user: User) -> PatPrincipal:
    granted = frozenset(scope for scope in (row.scopes or []) if scope in SCOPES)
    return PatPrincipal(
        user=UserRead.model_validate(user),
        id=row.id,
        scopes=effective_scopes(granted, user.role),
        lab_prefix=row.lab_prefix or None,
        name=row.name,
        prefix=row.prefix,
        expires_at=row.expires_at,
        granted_scopes=granted,
    )


async def _record_last_use(db: AsyncSession, row: ApiToken, now: int) -> None:
    """Stamp ``last_used_at`` at most once per interval; never fail a token."""
    if row.last_used_at is not None and now - row.last_used_at < LAST_USED_WRITE_INTERVAL:
        return
    row.last_used_at = now
    try:
        await db.commit()
    except SQLAlchemyError:
        _logger.warning("api token %s: could not record last use", row.prefix, exc_info=True)
        try:
            await db.rollback()
        except SQLAlchemyError:
            _logger.warning("api token %s: rollback after last-use failure", row.prefix, exc_info=True)


def _failure_hint(raw_token: str) -> str:
    """A safe fragment of an unknown credential: its leading token characters."""
    return "".join(
        ch for ch in raw_token[: len(PAT_PREFIX) + _PUBLIC_PREFIX_CHARS] if ch.isalnum() or ch in "_-"
    )


async def _record_failure(raw_token: Any, reason: str, row: ApiToken | _Grant | None) -> None:
    """A token that was presented and refused: the brute-force, and the
    used-after-revoke, signal.

    Only a deliberate token claim is recorded, and only public characters
    ever reach the row — the prefix a known token was issued with, or the
    leading characters of whatever an unknown one presented.
    """
    if not is_pat_attempt(raw_token):
        return
    if row is not None:
        target_id, owner = row.prefix, row.user_username
    else:
        target_id, owner = _failure_hint(raw_token), None
    await audit_service.record(
        "auth.token_failed",
        outcome="failure",
        target_type="api_token",
        target_id=target_id,
        detail={"reason": reason, "owner": owner},
    )


async def _lookup(
    db: AsyncSession, *, token_id: uuid.UUID | None = None, digest: str | None = None
) -> tuple[PatPrincipal | None, str, ApiToken | _Grant | None]:
    """Resolve a token by id or digest to ``(principal, refusal reason, row)``.

    The row comes back even on refusal when it exists, so the audit entry
    can name it. An assistant grant is consulted first and comes back as
    its registry record instead of a row.
    """
    now = int(time.time())
    grant = _find_grant(token_id=token_id, digest=digest)
    if grant is not None:
        return await _grant_principal(db, grant, now)
    if token_id is not None:
        condition = ApiToken.id == token_id
    elif digest is not None:
        condition = ApiToken.token_digest == digest
    else:
        return None, "malformed", None
    row = (await db.execute(select(ApiToken).where(condition))).scalars().first()
    if row is None:
        return None, "unknown", None
    if row.revoked_at is not None:
        return None, "revoked", row
    if row.expires_at is not None and row.expires_at <= now:
        return None, "expired", row
    user = (await db.execute(select(User).where(User.username == row.user_username))).scalars().first()
    if user is None or not _account_allows_tokens(user, now):
        return None, "account", row
    return _principal_from_row(row, user), "", row


async def authenticate_pat(db: AsyncSession, raw_token: Any) -> PatPrincipal | None:
    """The principal a presented token authenticates, or ``None``.

    ``None`` covers every way a token is not usable — unknown, malformed,
    revoked, expired, or its account gone or outside its lifecycle — and is
    audited. On success ``last_used_at`` is stamped (throttled).
    """
    principal, reason, row = await _lookup(db, digest=digest_token(raw_token) if is_pat(raw_token) else None)
    if principal is None:
        await _record_failure(raw_token, reason, row)
        return None
    # An assistant grant has no row: nothing is stamped.
    if isinstance(row, ApiToken):
        await _record_last_use(db, row, int(time.time()))
    return principal


async def lookup_pat(db: AsyncSession, token_id: uuid.UUID) -> PatPrincipal | None:
    """Re-read a principal for a long-lived connection (an event stream, a
    pending run) without the secret.

    ``None`` once the token is revoked or expired or its account is gone;
    otherwise ``scopes`` reflect the account's role right now. Does not
    stamp ``last_used_at``.
    """
    principal, _reason, _row = await _lookup(db, token_id=token_id)
    return principal


# ---------------------------------------------------------------------------
# Assistant grants: short-lived, in-memory credentials for the lab assistant
# ---------------------------------------------------------------------------
#
# The lab assistant acts as the signed-in user through the MCP operations,
# which reach the REST API with a bearer token. A grant is that token: shaped
# like a personal access token so every token check applies to it unchanged,
# but held only in this process, never stored, never listed with the
# account's tokens and never counted against their limits. It ends when it
# is revoked, when it expires, or when the process restarts.

#: Grants one process remembers at most, live and recently ended together.
MAX_ASSISTANT_GRANTS = 256
MIN_ASSISTANT_GRANT_TTL = 10
MAX_ASSISTANT_GRANT_TTL = 1800
#: How audit rows and listings of approvals name a grant: this, then
#: :data:`_GRANT_PREFIX_HEX` hex digits (64 bits, so prefixes do not collide).
ASSISTANT_GRANT_PREFIX = "assistant-"
_GRANT_PREFIX_HEX = 16
# An ended grant is remembered this long, so a late presentation is refused
# as revoked or expired under its prefix, not as an unknown token.
_ENDED_GRANT_RETENTION = MAX_ASSISTANT_GRANT_TTL


@dataclass
class _Grant:
    """One issued grant. ``prefix`` and ``user_username`` mirror the
    :class:`ApiToken` columns the failure audit reads."""

    id: uuid.UUID
    digest: str
    prefix: str
    user_username: str
    name: str
    granted_scopes: frozenset[str]
    lab_prefix: str | None
    expires_at: int
    revoked_at: int | None = None

    def ended_at(self, now: int) -> int | None:
        if self.revoked_at is not None:
            return self.revoked_at
        return self.expires_at if self.expires_at <= now else None


_grants: dict[uuid.UUID, _Grant] = {}
_grant_ids_by_digest: dict[str, uuid.UUID] = {}


@dataclass(frozen=True)
class AssistantGrant:
    """An issued grant: the bearer secret and the principal it establishes."""

    #: Shaped like a personal access token (passes :func:`is_pat`). Never
    #: logged or returned to a client.
    raw: str = field(repr=False)
    #: ``prefix`` is ``assistant-<16 hex>``; ``name`` is the label.
    principal: PatPrincipal


def _forget_grant(grant: _Grant) -> None:
    _grants.pop(grant.id, None)
    _grant_ids_by_digest.pop(grant.digest, None)


def _purge_grants(now: int, *, make_room: bool = False) -> None:
    """Forget grants that ended past the retention window, or every ended
    grant when ``make_room``."""
    for grant in list(_grants.values()):
        ended = grant.ended_at(now)
        if ended is not None and (make_room or now - ended >= _ENDED_GRANT_RETENTION):
            _forget_grant(grant)


def _find_grant(*, token_id: Any = None, digest: str | None = None) -> _Grant | None:
    _purge_grants(int(time.time()))
    if token_id is not None:
        return _grants.get(token_id)
    if digest is not None:
        grant_id = _grant_ids_by_digest.get(digest)
        return _grants.get(grant_id) if grant_id is not None else None
    return None


async def _grant_principal(
    db: AsyncSession, grant: _Grant, now: int
) -> tuple[PatPrincipal | None, str, _Grant]:
    """A grant resolved like a token row: the account is re-read, so its
    lifecycle and current role decide, and nothing is written."""
    if grant.revoked_at is not None:
        return None, "revoked", grant
    if grant.expires_at <= now:
        return None, "expired", grant
    user = (await db.execute(select(User).where(User.username == grant.user_username))).scalars().first()
    if user is None or not _account_allows_tokens(user, now):
        return None, "account", grant
    # Revocation can land while the account is read.
    if grant.revoked_at is not None:
        return None, "revoked", grant
    return (
        PatPrincipal(
            user=UserRead.model_validate(user),
            id=grant.id,
            scopes=effective_scopes(grant.granted_scopes, user.role),
            lab_prefix=grant.lab_prefix,
            name=grant.name,
            prefix=grant.prefix,
            expires_at=grant.expires_at,
            granted_scopes=grant.granted_scopes,
        ),
        "",
        grant,
    )


def issue_assistant_grant(
    user: UserRead,
    *,
    scopes: Iterable[str],
    lab_prefix: str | None,
    ttl_seconds: int,
    label: str = "Lab assistant",
) -> AssistantGrant:
    """A short-lived credential that acts as ``user`` within ``scopes`` and
    ``lab_prefix``.

    ``admin`` is dropped unless ``user`` is an administrator; the rest must
    be known scopes. Raises :class:`ApiTokenError` for an invalid label,
    scope set, TTL (:data:`MIN_ASSISTANT_GRANT_TTL` to
    :data:`MAX_ASSISTANT_GRANT_TTL` seconds) or restriction, and with reason
    ``assistant_grants_exhausted`` when the process already holds
    :data:`MAX_ASSISTANT_GRANTS` live grants.
    """
    clean_label = str(label or "").strip()
    if not clean_label or len(clean_label) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_label):
        raise ApiTokenError(422, "A grant needs a label of 1 to 64 visible characters.", reason="invalid_name")
    try:
        requested = canonical_scopes(list(scopes), SCOPES)
    except ValueError as exc:
        raise ApiTokenError(422, f"Unknown scope: {exc}.", reason="unknown_scope") from exc
    granted = frozenset(scope for scope in requested if scope != SCOPE_ADMIN or user.role == "admin")
    if not granted:
        raise ApiTokenError(422, "A grant needs at least one scope the account holds.", reason="no_scope")
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not MIN_ASSISTANT_GRANT_TTL <= ttl_seconds <= MAX_ASSISTANT_GRANT_TTL
    ):
        raise ApiTokenError(
            422,
            f"A grant lasts {MIN_ASSISTANT_GRANT_TTL} to {MAX_ASSISTANT_GRANT_TTL} seconds.",
            reason="invalid_ttl",
        )
    restriction = normalize_lab_prefix(lab_prefix)

    now = int(time.time())
    _purge_grants(now)
    if len(_grants) >= MAX_ASSISTANT_GRANTS:
        _purge_grants(now, make_room=True)
    if len(_grants) >= MAX_ASSISTANT_GRANTS:
        raise ApiTokenError(
            503,
            "Too many lab assistant credentials are in use; try again shortly.",
            reason="assistant_grants_exhausted",
        )
    raw, _public, token_digest = generate_token()
    in_use = {grant.prefix for grant in _grants.values()}
    grant_id = uuid.uuid4()
    # The prefix names the grant in approvals and audit rows: keep it unique.
    while grant_id in _grants or ASSISTANT_GRANT_PREFIX + grant_id.hex[:_GRANT_PREFIX_HEX] in in_use:
        grant_id = uuid.uuid4()
    grant = _Grant(
        id=grant_id,
        digest=token_digest,
        prefix=ASSISTANT_GRANT_PREFIX + grant_id.hex[:_GRANT_PREFIX_HEX],
        user_username=user.username,
        name=clean_label,
        granted_scopes=granted,
        lab_prefix=restriction,
        expires_at=now + ttl_seconds,
    )
    _grants[grant.id] = grant
    _grant_ids_by_digest[grant.digest] = grant.id
    return AssistantGrant(
        raw=raw,
        principal=PatPrincipal(
            user=user,
            id=grant.id,
            scopes=effective_scopes(granted, user.role),
            lab_prefix=restriction,
            name=clean_label,
            prefix=grant.prefix,
            expires_at=grant.expires_at,
            granted_scopes=granted,
        ),
    )


def revoke_assistant_grant(grant_id: uuid.UUID) -> None:
    """End a grant now. Idempotent; an unknown id is ignored."""
    grant = _grants.get(grant_id)
    if grant is not None and grant.revoked_at is None:
        grant.revoked_at = int(time.time())


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


class _SlidingWindow:
    """Process-local: at most ``limit`` events per ``window`` seconds, per key."""

    _MAX_KEYS = 4096

    def __init__(self) -> None:
        self._events: dict[str, deque[int]] = {}

    def try_add(self, key: str, *, limit: int, window: int, now: int) -> int | None:
        """Record an event, or report how many seconds remain until the key
        has an allowance again.

        No ``await`` separates the check from the record, so concurrent
        requests on one event loop cannot overshoot.
        """
        events = self._events.get(key)
        if events is None:
            if len(self._events) >= self._MAX_KEYS:
                self._sweep(now, window)
            events = self._events.setdefault(key, deque())
        cutoff = now - window
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= limit:
            return max(1, events[0] + window - now)
        events.append(now)
        return None

    def _sweep(self, now: int, window: int) -> None:
        """Forget keys whose allowance has fully renewed. Only runs once the
        table is full, so it stays bounded on a very large user base."""
        stale = [key for key, events in self._events.items() if not events or events[-1] + window <= now]
        for key in stale:
            del self._events[key]

    def reset(self) -> None:
        self._events.clear()


_issuance_window = _SlidingWindow()


def normalize_lab_prefix(raw: str | None) -> str | None:
    """Normalize the optional restriction without granting access to its paths."""
    text = str(raw or "").strip().replace("\\", "/").strip("/")
    if not text:
        return None
    from app.services.lab_service import _normalize_relative_lab_path

    try:
        return _normalize_relative_lab_path(text)
    except ValueError as exc:
        raise ApiTokenError(
            422, f"Invalid folder or lab restriction: {exc}", reason="invalid_lab_prefix"
        ) from exc


async def active_token_count(db: AsyncSession, username: str, *, now: int | None = None) -> int:
    """Tokens of ``username`` that are neither revoked nor expired."""
    now = int(time.time()) if now is None else now
    result = await db.execute(
        select(func.count())
        .select_from(ApiToken)
        .where(
            ApiToken.user_username == username,
            ApiToken.revoked_at.is_(None),
            or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
        )
    )
    return int(result.scalar() or 0)


def _expiry_days(expires_in_days: Any) -> int:
    try:
        days = int(expires_in_days)
    except (TypeError, ValueError):
        days = 0
    if not MIN_EXPIRES_IN_DAYS <= days <= MAX_EXPIRES_IN_DAYS:
        raise ApiTokenError(
            422,
            f"A token expires in {MIN_EXPIRES_IN_DAYS} to {MAX_EXPIRES_IN_DAYS} days.",
            reason="invalid_expiry",
        )
    return days


async def issue_token(
    db: AsyncSession,
    user: UserRead,
    *,
    name: str,
    scopes: Sequence[str],
    expires_in_days: int,
    lab_prefix: str | None = None,
) -> tuple[ApiToken, str]:
    """Create a token for ``user`` and return ``(row, secret)``.

    The secret exists only in that return value. Everything that can be
    refused — the grant, the restriction, the expiry, the issuance limits —
    is refused before a secret is generated, and the account's row is locked
    from the count to the commit so the active-token cap is exact.
    """
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_name):
        raise ApiTokenError(422, "A token needs a name of 1 to 64 visible characters.", reason="invalid_name")
    try:
        granted = canonical_scopes(scopes, SCOPES)
    except ValueError as exc:
        raise ApiTokenError(422, f"Unknown scope: {exc}.", reason="unknown_scope") from exc
    if SCOPE_ADMIN in granted and user.role != "admin":
        raise ApiTokenError(
            403,
            "Only an administrator can create a token with the admin scope.",
            reason="admin_scope_requires_admin_role",
        )
    days = _expiry_days(expires_in_days)
    restriction = normalize_lab_prefix(lab_prefix)

    now = int(time.time())
    retry_after = _issuance_window.try_add(
        user.username, limit=MAX_ISSUES_PER_WINDOW, window=ISSUE_WINDOW_SECONDS, now=now
    )
    if retry_after is not None:
        raise ApiTokenError(
            429,
            f"Too many tokens created; try again in {retry_after} seconds.",
            reason="issue_rate_limit",
            headers={"Retry-After": str(retry_after)},
        )

    # On PostgreSQL this holds the account's row until the commit below, so
    # two concurrent creations count one after the other. SQLite has no row
    # locks and ignores the clause; the per-process limits above still hold.
    await db.execute(select(User.username).where(User.username == user.username).with_for_update())
    active = await active_token_count(db, user.username, now=now)
    if active >= MAX_ACTIVE_TOKENS_PER_USER:
        raise ApiTokenError(
            409,
            f"This account already holds {active} active tokens, the most allowed. Revoke one first.",
            reason="active_token_limit",
        )

    raw, public, token_digest = generate_token()
    row = ApiToken(
        id=uuid.uuid4(),
        user_username=user.username,
        name=clean_name,
        prefix=public,
        token_digest=token_digest,
        scopes=list(granted),
        lab_prefix=restriction,
        created_at=now,
        expires_at=now + days * 86400,
    )
    db.add(row)
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        _logger.error("api token: could not persist a new token for %s", user.username, exc_info=True)
        raise ApiTokenError(409, "The token could not be created; try again.", reason="issue_failed") from exc

    await audit_service.record(
        "auth.token_create",
        actor=user.username,
        target_type="api_token",
        target_id=str(row.id),
        target_name=row.name,
        # The public prefix identifies the token; the secret is nowhere here.
        detail={
            "scopes": row.scopes,
            "lab_prefix": row.lab_prefix,
            "token_prefix": row.prefix,
            "expires_in_days": days,
        },
    )
    return row, raw


async def list_tokens(db: AsyncSession, username: str) -> list[ApiToken]:
    """``username``'s tokens, newest first: every active one, plus those
    that ended within the retention window.

    A token ended when it was revoked (whatever its expiry) or, if it never
    was, when it expired. One that ended earlier is left out.
    """
    cutoff = int(time.time()) - ENDED_TOKEN_RETENTION_SECONDS
    result = await db.execute(
        select(ApiToken)
        .where(
            ApiToken.user_username == username,
            or_(
                and_(ApiToken.revoked_at.is_not(None), ApiToken.revoked_at > cutoff),
                and_(
                    ApiToken.revoked_at.is_(None),
                    or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > cutoff),
                ),
            ),
        )
        .order_by(ApiToken.created_at.desc(), ApiToken.id)
    )
    return list(result.scalars().all())


async def revoke_token(
    db: AsyncSession, username: str, token_id: uuid.UUID
) -> tuple[ApiToken | None, bool]:
    """Revoke one of ``username``'s tokens: ``(row, whether this call revoked it)``.

    Idempotent: an already-revoked token reports ``False`` so the caller does
    not audit it twice. Another account's token is ``None``, indistinguishable
    from one that never existed.
    """
    row = (
        await db.execute(
            select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_username == username)
        )
    ).scalars().first()
    if row is None or row.revoked_at is not None:
        return row, False
    row.revoked_at = int(time.time())
    await db.commit()
    return row, True


def entry(row: ApiToken) -> dict[str, Any]:
    """The JSON shape of one token, secret-free."""
    return ApiTokenRead.from_row(row).model_dump()


# ---------------------------------------------------------------------------
# REST policy: which routes a token may call, and with which scope
# ---------------------------------------------------------------------------

_LAB = "/api/labs/{lab_path:path}"
_NODE = f"{_LAB}/nodes/{{node_id}}"
_RUN = f"{_LAB}/snippets/runs/{{run_id}}"
_RECORDING = f"{_LAB}/recordings/{{recording_id}}"
_FOLDER = "/api/folders/{folder_path:path}"


def _routes(methods: str, paths: Iterable[str], scope: str | None) -> dict[tuple[str, str], str | None]:
    """``{("GET", "/api/x"): scope}`` for every method of every path."""
    return {(method, path): scope for path in paths for method in methods.split()}


#: ``(method, route template)`` -> the scope a token needs. ``None`` means any
#: valid token. The lookup is exact, so a route or method missing here is
#: refused to every token, whatever it holds.
REST_PAT_ROUTES: dict[tuple[str, str], str | None] = {
    # The identity and capabilities check behind "Test connection".
    ("GET", "/api/account/api-tokens/connection"): None,
    # ---- labs:read: inspect labs and the catalog --------------------------
    **_routes(
        "GET",
        (
            _LAB,
            f"{_LAB}/topology",
            f"{_LAB}/auto-layout",
            f"{_LAB}/annotations",
            f"{_LAB}/node-catalog",
            f"{_LAB}/network-runtime",
            f"{_LAB}/networks",
            f"{_LAB}/networks/{{network_id}}/info",
            f"{_LAB}/links",
            f"{_LAB}/operations",
            f"{_LAB}/operations/{{operation_id}}",
            f"{_LAB}/nodes",
            _NODE,
            f"{_NODE}/interfaces",
            f"{_NODE}/interfaces/v2",
            f"{_NODE}/interfaces/{{idx}}/live_mac",
            f"{_NODE}/disks",
            "/api/list/templates/{template_type}",
            "/api/list/images/{template_type}/{template_key}",
            "/api/list/icons/{filename}",
            "/api/docker/images",
            "/api/dynamips/images",
            "/api/system/qemu-versions",
            "/api/system/bridge-clouds",
            "/api/system/shared-networks",
            # Collections; a restricted token is refused them (see below).
            "/api/folders/",
            _FOLDER,
            "/api/manage/labs",
            f"{_LAB}/auto-layout",
            f"{_LAB}/annotations",
        ),
        SCOPE_LABS_READ,
    ),
    # ---- labs:write: author topologies ------------------------------------
    **_routes(
        "PUT",
        (
            f"{_LAB}/meta",
            f"{_LAB}/topology",
            f"{_LAB}/layout",
            _NODE,
            f"{_LAB}/networks/{{network_id}}",
            f"{_LAB}/networks/{{network_id}}/sharing",
            _FOLDER,
            # Handing over another account's lab or folder also needs ``admin``: the handlers check.
            "/api/labs/_/{lab_path:path}/owner",
            "/api/folders/_/{folder_path:path}/owner",
        ),
        SCOPE_LABS_WRITE,
    ),
    **_routes(
        "POST",
        (
            f"{_LAB}/nodes",
            f"{_LAB}/nodes/from-template",
            f"{_LAB}/nodes/from-paired-template",
            f"{_LAB}/nodes/batch",
            f"{_LAB}/networks",
            f"{_LAB}/networks/validate-config",
            f"{_LAB}/networks/validate-nat-cloud",
            f"{_LAB}/links",
            "/api/folders/",
            # Creating takes the destination from the body, where this layer
            # cannot see it: the handler checks the effective filename with
            # ``request.state.api_token.permits_lab``.
            "/api/labs/",
            "/api/labs/build",
            "/api/labs/clone",
            f"{_LAB}/edits",
            f"{_LAB}/delete-approvals",
            f"{_LAB}/delete",
            "/api/labs/_/{lab_path:path}/move",
            "/api/labs/_/{lab_path:path}/rename",
            "/api/folders/_/{folder_path:path}/delete-approvals",
            "/api/folders/_/{folder_path:path}/delete",
        ),
        SCOPE_LABS_WRITE,
    ),
    **_routes("GET", (
        f"{_LAB}/delete-approvals/{{approval_id}}",
        "/api/folders/_/{folder_path:path}/delete-approvals/{approval_id}",
    ), SCOPE_LABS_WRITE),
    **_routes(
        "PATCH",
        (
            f"{_NODE}/interfaces/{{interface_index}}",
            f"{_LAB}/networks/{{network_id}}",
            f"{_LAB}/links/{{link_id}}",
        ),
        SCOPE_LABS_WRITE,
    ),
    **_routes(
        "DELETE",
        (_NODE, f"{_LAB}/networks/{{network_id}}", f"{_LAB}/links/{{link_id}}", _FOLDER, "/api/labs/_/{lab_path:path}"),
        SCOPE_LABS_WRITE,
    ),
    **_routes("POST", ("/api/labs/import-bundle",), SCOPE_LABS_WRITE),
    **_routes(
        "POST",
        (
            f"{_NODE}/disks/migrate",
            f"{_NODE}/disks/move",
            f"{_NODE}/disks/swap",
            f"{_NODE}/disks/attach",
            f"{_NODE}/disks/{{disk_id}}/detach",
            f"{_NODE}/disks",
            f"{_NODE}/disks/{{disk_id}}/grow",
        ),
        SCOPE_LABS_WRITE,
    ),
    **_routes("DELETE", (f"{_NODE}/disks/{{disk_id}}",), SCOPE_LABS_WRITE),
    # ---- nodes:run: operate what is already authored ----------------------
    # The legacy lifecycle routes are GETs with side effects; the POST
    # aliases and the scoped bulk operations (#438) are their replacements.
    **_routes("GET", (f"{_NODE}/start", f"{_NODE}/stop", f"{_NODE}/wipe"), SCOPE_NODES_RUN),
    **_routes(
        "POST",
        (
            f"{_NODE}/start",
            f"{_NODE}/stop",
            f"{_NODE}/wipe",
            f"{_NODE}/config-backups/purge",
            f"{_LAB}/nodes/start",
            f"{_LAB}/nodes/stop",
            f"{_LAB}/nodes/wipe",
            f"{_LAB}/operations",
            f"{_LAB}/operations/{{operation_id}}/cancel",
            f"{_LAB}/runtime/reconcile",
            "/api/manage/labs/{lab_path:path}/stop",
            "/api/manage/labs/{lab_path:path}/wipe",
            "/api/dynamips/calibrate",
        ),
        SCOPE_NODES_RUN,
    ),
    **_routes("POST", (
        f"{_NODE}/start", f"{_NODE}/stop", f"{_LAB}/nodes/start", f"{_LAB}/nodes/stop",
    ), SCOPE_NODES_RUN),
    **_routes("POST", (
        f"{_LAB}/nodes/wipe/approvals", f"{_LAB}/nodes/wipe",
    ), SCOPE_NODES_RUN),
    **_routes("GET", (f"{_LAB}/nodes/wipe/approvals/{{approval_id}}",), SCOPE_NODES_RUN),
    **_routes("GET", (f"{_LAB}/links/{{link_id}}/runtime",), SCOPE_LABS_READ),
    **_routes("POST", (f"{_LAB}/links/{{link_id}}/runtime", f"{_LAB}/link-runtime"), SCOPE_NODES_RUN),
    **_routes("GET", (
        f"{_NODE}/console/headless", f"{_NODE}/console/headless/config/approvals/{{approval_id}}",
        f"{_NODE}/startup-config", f"{_NODE}/startup-config/reads/{{run_id}}",
        f"{_NODE}/startup-config/approvals/{{approval_id}}",
        # The assistant's console commands (#561). The screen and the profile
        # are reads; PUT and DELETE of ``console-login`` are session only.
        f"{_NODE}/console/screen", f"{_NODE}/console/profile", f"{_NODE}/console-login",
    ), SCOPE_CONSOLE_CONFIG),
    **_routes("POST", (
        f"{_NODE}/console/commands",
        f"{_NODE}/console/headless/export", f"{_NODE}/console/headless/snippets/{{snippet_id}}/runs",
        f"{_NODE}/console/headless/config/approvals", f"{_NODE}/console/headless/config",
        f"{_NODE}/startup-config/read", f"{_NODE}/startup-config/approvals", f"{_NODE}/startup-config/apply",
    ), SCOPE_CONSOLE_CONFIG),
    # ---- console:config: configure and observe ----------------------------
    **_routes(
        "GET",
        (
            f"{_NODE}/console",
            f"{_NODE}/external-console",
            f"{_NODE}/html5",
            f"{_NODE}/qemu-preview",
            f"{_NODE}/telnet",
            f"{_NODE}/rdp",
            f"{_NODE}/logs",
            f"{_NODE}/iol-snapshot",
            f"{_NODE}/config-snapshot",
            f"{_NODE}/nvram-recovery-points",
            f"{_NODE}/nvram-recovery-points/{{point_name}}",
            f"{_LAB}/bundle",
            f"{_NODE}/config-backups",
            f"{_NODE}/config-backups/{{backup_name}}",
            # #767 task 12: the token follows its restore approval like the
            # wipe one; only a person's session lists the queue or decides it.
            f"{_NODE}/config-backups/{{backup_name}}/restore/approvals/{{approval_id}}",
            f"{_NODE}/recording",
            f"{_NODE}/snippets",
            f"{_LAB}/snippet-catalog",
            f"{_LAB}/recordings",
            f"{_LAB}/snippets/runs",
            f"{_RECORDING}/cast",
            f"{_RECORDING}/log",
            f"{_RECORDING}/content",
            _RUN,
            f"{_RUN}/files/{{capture}}",
            f"{_RUN}/files/{{capture}}/content",
        ),
        SCOPE_CONSOLE_CONFIG,
    ),
    **_routes(
        "POST",
        (
            f"{_NODE}/console/close",
            f"{_NODE}/iol-snapshot",
            f"{_NODE}/config-snapshot",
            # #796: versioned NVRAM recovery points — capture, metadata diff,
            # digest-bound selection; the download above is a console:config
            # read. ``apply-restore`` is registered for task 12, which binds
            # the requesting token's approval to the execution.
            f"{_NODE}/nvram-recovery-points",
            f"{_NODE}/nvram-recovery-points/compare",
            f"{_NODE}/nvram-recovery-points/{{point_name}}/restore-review",
            f"{_NODE}/nvram-recovery-points/{{point_name}}/restore",
            f"{_NODE}/nvram-recovery-points/{{point_name}}/apply-restore",
            f"{_NODE}/config-backup",
            f"{_NODE}/config-backups/diff",
            f"{_NODE}/config-backups/{{backup_name}}/restore-review",
            f"{_NODE}/config-backups/{{backup_name}}/restore",
            # #767 task 12b: the token that requested the approval applies it
            # by opaque id, exactly like the wipe flow.
            f"{_NODE}/config-backups/{{backup_name}}/apply-restore",
            f"{_NODE}/interfaces/{{interface_index}}/capture",
            f"{_NODE}/recording",
            f"{_NODE}/snippets/{{snippet_id}}/preview",
            f"{_NODE}/snippets/{{snippet_id}}/runs",
            f"{_RUN}/cancel",
        ),
        SCOPE_CONSOLE_CONFIG,
    ),
    **_routes("DELETE", (
        _RECORDING, _RUN,
        # #796: only an inactive recovery point is deletable, exactly like a
        # session's DELETE; the active one moves through restore selection.
        f"{_NODE}/nvram-recovery-points/{{point_name}}",
    ), SCOPE_CONSOLE_CONFIG),
    # ---- admin: the account's administrative reach, for administrators ----
    **_routes(
        "GET",
        (
            "/api/status",
            "/api/poll",
            "/api/cluster/status",
            "/api/cluster/placement",
            "/api/cluster/hosts",
            "/api/cluster/hosts/{host_id}",
            "/api/library/icons",
            "/api/library/images",
            "/api/library/snippets",
            "/api/library/snippets/export",
            "/api/library/snippets/files/{filename}/export",
            "/api/library/snippets/{snippet_id}",
            "/api/library/snippets/{snippet_id}/export",
            "/api/library/templates",
            "/api/manage/nodes",
            "/api/system/clouds",
            "/api/system/logs",
            "/api/system/logs/activity",
            "/api/system/logs/tail",
            "/api/users/",
            "/api/users/{username}",
        ),
        SCOPE_ADMIN,
    ),
    **_routes(
        "POST",
        (
            "/api/cluster/hosts/{host_id}/check",
            "/api/cluster/hosts/{host_id}/drain",
            "/api/cluster/hosts/{host_id}/resume",
            "/api/cluster/enrollment",
            "/api/docker/images/mark",
            "/api/docker/images/unmark",
            "/api/docker/images/pull",
            "/api/library/icons",
            "/api/library/images/{image_type}",
            "/api/library/images/{image_type}/{image_name:path}/verify",
            "/api/library/snippets",
            "/api/library/snippets/import",
            "/api/library/templates",
            "/api/library/templates/upload",
            "/api/list/images/{template_type}/{template_key}",
            "/api/system/settings/lab-automation/test",
            "/api/users/",
        ),
        SCOPE_ADMIN,
    ),
    **_routes(
        "PUT",
        (
            "/api/library/snippets/{snippet_id}",
            "/api/system/settings",
            "/api/system/settings/lab-automation",
        ),
        SCOPE_ADMIN,
    ),
    **_routes("PATCH", ("/api/library/templates/{template_type}/{template_key}", "/api/users/{username}"), SCOPE_ADMIN),
    **_routes(
        "DELETE",
        (
            "/api/cluster/hosts/{host_id}",
            "/api/cluster/enrollment/{enrollment_id}",
            "/api/library/images/{image_type}/{image_name:path}",
            "/api/library/snippets/files/{filename}",
            "/api/library/snippets/{snippet_id}",
            "/api/library/templates/{template_type}/{template_key}",
            "/api/users/{username}",
        ),
        SCOPE_ADMIN,
    ),
}

#: Token-callable ``GET`` routes with side effects, kept as ``GET`` for API
#: compatibility. A caller that promises to only read (the assistant's
#: ``api_get``) must refuse every one of them:
#:
#: * ``start``, ``stop`` and ``wipe`` change a node's runtime (their POST
#:   aliases of #438 are the replacements);
#: * ``html5`` opens a console session, and may start a recording;
#: * ``telnet``, ``rdp`` and ``external-console`` open a console and record
#:   the opening in the activity trail.
STATE_CHANGING_GET_ROUTES: frozenset[tuple[str, str]] = frozenset(
    ("GET", f"{_NODE}/{action}")
    for action in ("start", "stop", "wipe", "html5", "telnet", "rdp", "external-console")
)

#: Authenticated routes no token may call, whatever its scopes. Each is a
#: place a token would become something more than itself: signing in and
#: session identity, the account's own license, host configuration — and,
#: deliberately, token management itself, so a leaked token can never mint a
#: stronger sibling, list its account's tokens, or revoke them.
REST_SESSION_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/auth"),
        ("GET", "/api/auth/me"),
        ("POST", "/api/auth/register"),
        ("GET", "/api/system/iourc"),
        ("POST", "/api/system/iourc"),
        ("GET", "/api/system/settings"),
        ("GET", "/api/account/api-tokens"),
        ("POST", "/api/account/api-tokens"),
        ("DELETE", "/api/account/api-tokens/{token_id}"),
        # The wipe-approval screen. A token may request a wipe and follow its
        # approval (``nodes:run``); only a person's session may list the queue
        # or decide one — a credential never attests to its own approval.
        ("GET", "/api/labs/_/wipe-approvals"),
        ("GET", "/api/labs/_/console-approvals"),
        ("GET", "/api/labs/_/delete-approvals"),
        ("GET", "/api/labs/_/startup-config-approvals"),
        ("POST", "/api/labs/_/delete-approvals/{approval_id}/decision"),
        ("POST", "/api/labs/_/startup-config-approvals/{approval_id}/decision"),
        ("POST", "/api/labs/_/console-approvals/{approval_id}/decision"),
        ("POST", "/api/labs/_/wipe-approvals/{approval_id}/decision"),
        ("GET", "/api/folders/_/delete-approvals"),
        ("POST", "/api/folders/_/delete-approvals/{approval_id}/decision"),
        # The config-restore approval screen (#767 task 12): a token requests
        # the restore and follows its approval (``console:config``); deciding
        # stays the signed-in user's.
        ("GET", "/api/labs/_/config-restore-approvals"),
        ("POST", "/api/labs/_/config-restore-approvals/{approval_id}/decision"),
        # A node's console sign-in is written by a person, never by a token.
        ("PUT", f"{_NODE}/console-login"),
        ("DELETE", f"{_NODE}/console-login"),
        # Stop on a console (#611) is a person's answer to the banner over their console, never a credential's.
        ("POST", f"{_NODE}/console/stop"),
        # Guided tasks (#564) are a student's own: progress is per person, a check types into the person's
        # consoles and a hint is theirs to ask for. A token neither checks, reads progress nor edits tasks.
        ("GET", f"{_LAB}/tasks"),
        ("PUT", f"{_LAB}/tasks"),
        ("GET", f"{_LAB}/tasks/progress"),
        ("POST", f"{_LAB}/tasks/progress/reset"),
        ("POST", f"{_LAB}/tasks/{{task_id}}/steps/{{step_id}}/check"),
        ("POST", f"{_LAB}/tasks/{{task_id}}/steps/{{step_id}}/hint"),
        # Practice faults (#564): revealing one gives its answer away and restoring one types on a console; both
        # are a person's own decisions, and so is reading the list.
        ("GET", f"{_LAB}/faults"),
        ("POST", f"{_LAB}/faults/{{fault_id}}/reveal"),
        ("POST", f"{_LAB}/faults/{{fault_id}}/restore"),
    }
)

#: Whole areas no token may enter, whatever routes they grow. The lab
#: assistant is a person's tool: a turn sends lab text to the configured
#: model endpoint, an external side effect no scope grants, and its approval
#: flow must never be something a credential can drive on its own.
REST_SESSION_ONLY_PREFIXES: tuple[str, ...] = ("/api/lab-assistant/",)


def is_session_only(method: str, route_path: str | None) -> bool:
    """Whether a route refuses every token: listed, or inside an area that does."""
    if route_path is None:
        return False
    return (method.upper(), route_path) in REST_SESSION_ONLY_ROUTES or route_path.startswith(
        REST_SESSION_ONLY_PREFIXES
    )

#: Routes a token with a ``lab_prefix`` may not call even with the scope:
#: they list or change a whole collection, which a prefix cannot narrow.
REST_PREFIX_BLOCKED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/folders/"),
        ("GET", _FOLDER),
        ("POST", "/api/folders/"),
        ("PUT", _FOLDER),
        ("DELETE", _FOLDER),
        # An owner change reaches beyond any one folder; the folder route has no ``lab_path`` to check.
        ("PUT", "/api/labs/_/{lab_path:path}/owner"),
        ("PUT", "/api/folders/_/{folder_path:path}/owner"),
        ("POST", "/api/folders/_/{folder_path:path}/delete-approvals"),
        ("GET", "/api/folders/_/{folder_path:path}/delete-approvals/{approval_id}"),
        ("POST", "/api/folders/_/{folder_path:path}/delete"),
        ("GET", "/api/manage/labs"),
        ("GET", "/api/manage/nodes"),
    }
)


def required_scope(method: str, route_path: str | None) -> tuple[bool, str | None]:
    """``(listed, scope)`` for a route: ``listed`` is ``False`` when no token
    may call it; otherwise ``scope`` is what it needs, or ``None`` for any
    valid token."""
    key = (method.upper(), route_path)
    if route_path is None or key not in REST_PAT_ROUTES:
        return False, None
    return True, REST_PAT_ROUTES[key]


def _forbidden(message: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"code": 403, "status": "forbidden", "message": message, "reason": reason, **extra}


def _permits_requested_lab(principal: PatPrincipal, requested: Any) -> bool:
    """Authorize only canonical lab filenames, with no symlink aliases."""
    from app.routers.labs import _existing_lab_path

    canonical = _comparable_lab_path(requested)
    if canonical is None or not principal.permits_lab(canonical):
        return False
    try:
        return _existing_lab_path(canonical) == canonical
    except PermissionError:
        return False


# Effects that may change an unrelated lab or administrative trust boundary
# need the interactive account while the token scopes model one target lab.
# Every form of a wipe is listed, the POST aliases of #438 with the legacy
# GETs, so the rule does not depend on which spelling a caller reaches for.
_INTERACTIVE_PAT_ROUTES = {
    ("GET", f"{_NODE}/console"),
    ("GET", f"{_NODE}/external-console"),
    ("GET", f"{_NODE}/html5"),
    ("GET", f"{_NODE}/telnet"),
    ("GET", f"{_NODE}/rdp"),
    ("POST", f"{_NODE}/snippets/{{snippet_id}}/runs"),
    ("POST", "/api/dynamips/calibrate"),
    ("GET", f"{_NODE}/wipe"),
    ("POST", f"{_NODE}/wipe"),
    ("POST", f"{_NODE}/config-backups/purge"),
    ("POST", "/api/manage/labs/{lab_path:path}/wipe"),
    ("DELETE", "/api/labs/_/{lab_path:path}"),
    ("DELETE", _NODE),
    ("POST", f"{_LAB}/nodes"),
    ("POST", f"{_LAB}/nodes/batch"),
    ("POST", f"{_LAB}/nodes/from-paired-template"),
    ("DELETE", _FOLDER),
    ("DELETE", f"{_LAB}/networks/{{network_id}}"),
    ("POST", f"{_LAB}/networks"),
    ("PATCH", f"{_LAB}/networks/{{network_id}}"),
    ("PUT", f"{_LAB}/networks/{{network_id}}"),
    ("PUT", f"{_LAB}/topology"),
    ("PUT", f"{_LAB}/networks/{{network_id}}/sharing"),
}


def rest_access_denial(
    principal: PatPrincipal,
    method: str,
    route_path: str | None,
    path_params: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Why a token-authenticated REST request is refused, or ``None``.

    ``route_path`` is the matched route's template
    (``/api/labs/{lab_path:path}/nodes``), never the concrete URL. The
    returned mapping is the ``detail`` of the 403.
    """
    method = method.upper()
    key = (method, route_path)
    listed, required = required_scope(method, route_path)
    if key in _INTERACTIVE_PAT_ROUTES or (required == SCOPE_ADMIN and method != "GET"):
        return _forbidden(
            "This operation needs a signed-in session.",
            "session_required",
        )
    if not listed:
        if is_session_only(method, route_path):
            return _forbidden(
                "This endpoint needs a signed-in session; personal access tokens cannot call it.",
                "session_required",
            )
        return _forbidden("Personal access tokens cannot call this endpoint.", "route_not_permitted")
    if required is not None and required not in principal.scopes:
        return _forbidden(
            f"Token lacks the required scope: {required}.", "insufficient_scope", required_scope=required
        )
    if principal.lab_prefix:
        if key in REST_PREFIX_BLOCKED_ROUTES or required == SCOPE_ADMIN:
            return _forbidden(
                "This token is restricted to one folder or lab and cannot list or change collections.",
                "lab_prefix_restricted",
            )
    requested = (path_params or {}).get("lab_path")
    if requested is not None and not _permits_requested_lab(principal, requested):
        return _forbidden(
            "Lab access denied for this token.",
            "lab_prefix_restricted" if principal.lab_prefix else "lab_access_denied",
        )
    return None
