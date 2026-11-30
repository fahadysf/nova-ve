# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Personal access token management for the signed-in account (#438).

Listing, creating and revoking are for a *signed-in session only*: no
token can mint a stronger sibling, see its account's other tokens, or
revoke them. The one route a token may call here is ``/connection``, the
identity and capabilities request behind "Test connection", which is what
lets the settings page tell an unavailable endpoint, invalid credentials
and insufficient permission apart.

The list also publishes the settings the page needs — the endpoint's
switches, the scope catalog, the issuance policy — so the page renders
what the server accepts instead of keeping a copy of the scope names.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.schemas.api_token import ApiTokenCreate, utc_iso
from app.schemas.user import UserRead
from app.services import api_tokens, audit_service
from app.services.api_tokens import ApiTokenError, entry, issue_token, list_tokens, revoke_token

router = APIRouter(prefix="/api/account/api-tokens", tags=["auth"], responses=COMMON_RESPONSES)

#: Where this backend serves MCP, on the same origin as the API.
MCP_ENDPOINT_PATH = "/mcp"
#: The roles reported when the deployment does not restrict them. Every
#: signed-in role may *hold* tokens; ``MCP_ALLOWED_ROLES`` limits which may
#: use the endpoint.
ALL_ROLES = ("admin", "editor", "user")

_STATUS_WORDS = {403: "forbidden", 409: "fail", 422: "error", 429: "fail"}


def _ok(message: str, data) -> dict:
    return {"code": 200, "status": "success", "message": message, "data": data}


def _http_error(exc: ApiTokenError) -> HTTPException:
    return HTTPException(
        status_code=exc.code,
        detail={
            "code": exc.code,
            "status": _STATUS_WORDS.get(exc.code, "fail"),
            "message": exc.message,
            "reason": exc.reason,
        },
        headers=exc.headers,
    )


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"code": 404, "status": "fail", "message": "Token not found."},
    )


async def require_session(
    request: Request, current_user: UserRead = Depends(get_current_user)
) -> UserRead:
    """The account behind a browser session or login JWT — never a token."""
    if getattr(request.state, "api_token", None) is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": 403,
                "status": "forbidden",
                "message": "Tokens are managed from a signed-in session; a token cannot list, create or revoke tokens.",
                "reason": "session_required",
            },
        )
    return current_user


def _ordered(scopes) -> list[str]:
    return [scope for scope in api_tokens.SCOPES if scope in set(scopes)]


def _switch(name: str) -> bool | None:
    """A deployment switch as the page should read it: ``None`` when this
    deployment does not define it, so the page says "unknown" rather than
    guessing "off"."""
    value = getattr(get_settings(), name, None)
    return value if isinstance(value, bool) else None


def _allowed_roles() -> list[str]:
    """The roles ``/mcp`` admits, as the running backend is configured. An
    empty list admits nobody; an undefined setting restricts nobody."""
    configured = getattr(get_settings(), "MCP_ALLOWED_ROLES", None)
    return list(ALL_ROLES if configured is None else configured)


def _endpoint_state() -> dict:
    return {
        "enabled": _switch("MCP_ENABLED"),
        "assistant_enabled": _switch("LAB_ASSISTANT_ENABLED"),
        "endpoint": MCP_ENDPOINT_PATH,
        "allowed_roles": _allowed_roles(),
    }


def _settings(role: str | None) -> dict:
    """The endpoint's state, the scope catalog and the issuance policy.

    Published by the server because it is the authority on all three: the
    scope names the API accepts, the longest lifetime it will issue, and
    the roles that may use the endpoint.
    """
    return {
        **_endpoint_state(),
        "scopes": api_tokens.scope_catalog(role),
        **api_tokens.token_policy(),
        # The name the settings page reads to drop its "no expiry" choice:
        # a published longest lifetime means every token has one.
        "max_expires_in_days": api_tokens.MAX_EXPIRES_IN_DAYS,
        "default_scopes": [api_tokens.SCOPE_LABS_READ],
    }


@router.get("/connection", summary="Verify the credential and report what it may do")
async def connection(
    request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """The identity and capabilities request behind "Test connection".

    Works with any credential, and the outcomes the page distinguishes are
    different answers: an unusable credential is a 401 before this runs; a
    disabled endpoint is a 200 with ``enabled: false``; a token whose account
    role the endpoint does not admit is a 403 ``role_not_allowed``; anything
    else reports who is calling and what they may do, so a token left without
    any effective scope shows as one. A personal access token in the bearer
    header answers for the token (its effective scopes, its restriction, its
    expiry); a browser session answers for the session. The identity is
    minimal — username and role.

    This is a REST request. It says nothing about whether a client can reach
    ``/mcp`` itself: the network path, TLS, the reverse proxy and the Origin
    allow-list are not exercised.
    """
    principal = getattr(request.state, "api_token", None)
    state = _endpoint_state()
    # In the order ``/mcp`` decides: switched off first, then the role.
    if principal is not None and state["enabled"] is not False and current_user.role not in state["allowed_roles"]:
        raise HTTPException(status_code=403, detail={
            "code": 403, "status": "forbidden", "reason": "role_not_allowed",
            "message": "This account's role cannot access the MCP endpoint.",
        })
    if principal is None:
        return _ok(
            "Session verified.",
            {
                **state,
                "auth": "session",
                "identity": {"username": current_user.username, "role": current_user.role},
                "scopes": [],
                "token": None,
            },
        )
    token = {
        "id": str(principal.id),
        "name": principal.name,
        "prefix": principal.prefix,
        "scopes": _ordered(principal.scopes),
        "granted_scopes": _ordered(principal.granted_scopes),
        "lab_prefix": principal.lab_prefix,
        "expires_at": utc_iso(principal.expires_at),
    }
    return _ok(
        "Token verified.",
        {
            **state,
            "auth": "token",
            "identity": {"username": principal.user.username, "role": principal.user.role},
            "scopes": token["scopes"],
            "token": token,
        },
    )


@router.get("", summary="List the account's personal access tokens")
async def list_api_tokens(
    current_user: UserRead = Depends(require_session),
    db: AsyncSession = Depends(get_db),
):
    """Every active token of the signed-in account, newest first, plus any
    that ended in the last 30 days — under ``tokens``, next to the
    ``settings`` the page needs. Never includes a secret."""
    rows = await list_tokens(db, current_user.username)
    return _ok(
        "Tokens listed.",
        {"tokens": [entry(row) for row in rows], "settings": _settings(current_user.role)},
    )


@router.post("", summary="Create a personal access token")
async def create_api_token(
    payload: ApiTokenCreate,
    current_user: UserRead = Depends(require_session),
    db: AsyncSession = Depends(get_db),
):
    """Create a token; the secret is returned **once** and never again.

    The grant is bounded by the account: the ``admin`` scope needs an
    administrator, and a folder/lab restriction has to lie inside what the
    account can open. Expiry is 1 to 365 days; there is no non-expiring
    token.
    """
    try:
        row, raw = await issue_token(
            db,
            current_user,
            name=payload.name,
            scopes=payload.scopes,
            expires_in_days=payload.expires_in_days,
            lab_prefix=payload.lab_prefix,
        )
    except ApiTokenError as exc:
        raise _http_error(exc) from exc
    return _ok("Token created. Copy the secret now; it will not be shown again.", {**entry(row), "token": raw})


@router.delete("/{token_id}", summary="Revoke a personal access token")
async def revoke_api_token(
    token_id: UUID,
    current_user: UserRead = Depends(require_session),
    db: AsyncSession = Depends(get_db),
):
    """Revoke one of the account's tokens. Idempotent: revoking a revoked
    token succeeds without a second audit entry. Another account's token is
    reported as not found."""
    row, revoked = await revoke_token(db, current_user.username, token_id)
    if row is None:
        raise _not_found()
    if revoked:
        await audit_service.record(
            "auth.token_revoke",
            actor=current_user.username,
            target_type="api_token",
            target_id=str(row.id),
            target_name=row.name,
            detail={
                "scopes": row.scopes,
                "lab_prefix": row.lab_prefix,
                "token_prefix": row.prefix,
                "expired": row.expires_at is not None and row.revoked_at >= row.expires_at,
            },
        )
    return _ok("Token revoked.", entry(row))
