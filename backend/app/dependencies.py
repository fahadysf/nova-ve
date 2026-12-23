from fastapi import Request, HTTPException, status, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.routing import Match, Route
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.services.api_tokens import (
    CREDENTIAL_SCOPE_KEY,
    SCOPE_ADMIN,
    authenticate_pat,
    is_pat_attempt,
    rest_access_denial,
)
from app.services.auth_throttle import (
    THROTTLED_MESSAGE,
    THROTTLED_REASON,
    AuthThrottled,
    auth_throttle,
)
from app.services.auth_service import AuthService
from app.schemas.user import UserRead
from app.core.security import verify_access_token

security_bearer = HTTPBearer(auto_error=False)


def _unauthorized(message: str, *, www_authenticate: str = "Bearer") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": 401, "status": "unauthorized", "message": message},
        headers={"WWW-Authenticate": www_authenticate},
    )


def _forbidden(detail: dict) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def matched_route_path(request: Request) -> str | None:
    """Template of the route handling ``request`` (``/api/labs/{lab_path:path}/nodes``).

    FastAPI records the matched route on the scope; the walk over the app's
    routes reproduces the router's own first-full-match when it has not.
    ``None`` when no plain HTTP route matches, which the caller treats as
    "no token may call this".
    """
    route = request.scope.get("route")
    if not isinstance(route, Route):
        route = None
        app = request.scope.get("app")
        for candidate in getattr(app, "routes", ()):
            match, _child_scope = candidate.matches(request.scope)
            if match == Match.FULL:
                route = candidate
                break
    return route.path if isinstance(route, Route) else None


_PAT_NODE_FIELDS = {
    ("PUT", "/api/labs/{lab_path:path}/nodes/{node_id}"): frozenset({"name"}),
    ("POST", "/api/labs/{lab_path:path}/nodes/from-template"): frozenset({
        "name", "template_type", "template_key", "image", "left", "top",
    }),
}


async def _require_safe_node_fields(request: Request, route_path: str | None) -> None:
    allowed = _PAT_NODE_FIELDS.get((request.method, route_path))
    if allowed is None:
        return
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or any(field not in allowed for field in body):
        raise _forbidden({
            "code": 403, "status": "forbidden", "reason": "node_launch_settings_denied",
            "message": "Use a signed-in session to change node launch settings.",
        })


async def _authenticate_token(request: Request, db: AsyncSession, raw_token: str) -> UserRead:
    """Authenticate a personal access token and confine the request to it.

    The token alone decides: an invalid one is refused even when a valid
    browser session is present, and a valid one is then held to the routes
    its scope unlocks and to its folder/lab restriction — before the
    handler runs, so a refused request never reaches the lab or the host.
    """
    try:
        principal = await auth_throttle.guard(raw_token, lambda: authenticate_pat(db, raw_token))
    except AuthThrottled as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": 429, "status": "fail",
                "message": THROTTLED_MESSAGE, "reason": THROTTLED_REASON,
            },
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    if principal is None:
        raise _unauthorized(
            "Invalid, expired or revoked token (90001).",
            www_authenticate='Bearer error="invalid_token"',
        )
    route_path = matched_route_path(request)
    denial = rest_access_denial(principal, request.method, route_path, request.path_params)
    if denial is not None:
        raise _forbidden(denial)
    await _require_safe_node_fields(request, route_path)
    # Handlers whose target comes from the body (create, build, move) read
    # this and check the effective filename themselves.
    request.state.api_token = principal
    request.scope[CREDENTIAL_SCOPE_KEY] = principal.credential_id
    return principal.user


def require_safe_build_nodes(request: Request, nodes) -> None:
    """A scoped token can select trusted templates and set authored topology fields."""
    if getattr(request.state, "api_token", None) is None:
        return
    if any(getattr(node, "extras", None) or "placement_host_id" in node.model_fields_set for node in nodes):
        raise _forbidden({
            "code": 403, "status": "forbidden", "reason": "node_launch_settings_denied",
            "message": "Use a signed-in session to submit launcher overrides or host placement.",
        })


def require_permitted_destination(request: Request, canonical_filename: str) -> None:
    """Refuse a token-restricted request whose *effective* target lab — the
    LABS_DIR-relative filename after the handler's own ACL and path
    normalization — lies outside the token's restriction.

    For ``create``, ``build`` and ``move``, where the destination is chosen
    by the request body rather than the URL. Session requests pass.
    """
    principal = getattr(request.state, "api_token", None)
    if principal is None or principal.permits_lab(canonical_filename):
        return
    raise _forbidden(
        {
            "code": 403,
            "status": "forbidden",
            "message": f"This token is restricted to {principal.lab_prefix}.",
            "reason": "lab_prefix_restricted",
        }
    )


def may_act_as_admin(request: Request, user: UserRead) -> bool:
    """An administrator who, through a token, was also granted the ``admin`` scope."""
    if user.role != "admin":
        return False
    principal = getattr(request.state, "api_token", None)
    return principal is None or SCOPE_ADMIN in principal.scopes


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security_bearer),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    """Dependency to extract and validate session cookie, JWT Bearer token, or
    personal access token.

    Which credential decides follows what the caller presents:

    * A bearer credential that claims to be a personal access token decides
      the request on its own (#438). It is never widened by a browser
      session riding along on the same request, and its invalidity is never
      rescued by one.
    * Anything else keeps the long-standing order: the browser session
      cookie first, then the login JWT from the response of ``/login``.
    """
    raw_token = credentials.credentials if credentials else None
    if is_pat_attempt(raw_token):
        return await _authenticate_token(request, db, raw_token)

    # Try cookie session first for browser compatibility with the legacy platform.
    session_cookie = request.cookies.get("nova_session")
    user_cookie = request.cookies.get("nova_user")

    if session_cookie and user_cookie:
        auth_service = AuthService(db)
        user = await auth_service.validate_session(session_cookie, user_cookie)
        if user:
            return UserRead.model_validate(user)

    # Fall back to JWT Bearer token
    if credentials:
        token = credentials.credentials
        payload = verify_access_token(token)
        username = payload.get("sub")
        if username:
            from sqlalchemy import select
            from app.models.user import User
            result = await db.execute(select(User).where(User.username == username))
            user = result.scalar_one_or_none()
            if user:
                return UserRead.model_validate(user)

    raise _unauthorized("User is not authenticated or session timed out (90001).")


async def get_current_admin(
    current_user: UserRead = Depends(get_current_user),
) -> UserRead:
    """Dependency to ensure the current user is an admin."""
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": 403, "status": "forbidden", "message": "Admin access required."},
        )
    return current_user


async def get_optional_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security_bearer),
    db: AsyncSession = Depends(get_db),
) -> UserRead | None:
    try:
        return await get_current_user(request, credentials, db)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return None
        raise
