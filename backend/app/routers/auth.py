from datetime import timedelta
import asyncio
from fastapi import APIRouter, Depends, Request, Response, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.schemas.auth import LoginRequest
from app.schemas.user import UserRead, UserCreate
from app.services.auth_service import AuthService
from app.services.guacamole_db_service import GuacamoleDatabaseError, GuacamoleDatabaseService
from app.services import audit_service
from app.dependencies import get_current_user, get_optional_user
from app.request_context import client_ip
from app.config import get_settings
from app.core.security import create_access_token
from app.core.constants import UserRole
from app.openapi import COMMON_RESPONSES

router = APIRouter(prefix="/api/auth", tags=["auth"], responses=COMMON_RESPONSES)
settings = get_settings()
SESSION_MAX_AGE_FLOOR = 14400
_guacamole_login_tasks: dict[str, asyncio.Task[None]] = {}


def _session_cookie_max_age() -> int:
    return max(int(settings.SESSION_MAX_AGE), SESSION_MAX_AGE_FLOOR)


@router.post(
    "/login",
    summary="Log in",
    description=(
        "Sets the `nova_session` and `nova_user` cookies and returns a bearer "
        "`access_token`. Invalid credentials are answered with HTTP 200 and "
        "`code: 401` in the body."
    ),
)
async def login(
    request: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    auth_service = AuthService(db)
    user = await auth_service.authenticate(request.username, request.password)
    if not user:
        # #297: the response stays the same whether or not the account
        # exists, but the admin's activity log must still show the probe.
        await audit_service.record(
            "auth.login_failed",
            outcome="failure",
            target_type="user",
            target_id=request.username,
        )
        return {
            "code": 401,
            "status": "unauthorized",
            "message": "Invalid credentials (90001).",
        }

    token = await auth_service.create_session(user, ip=client_ip())
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role},
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    )

    # #282: Create a missing account and warm its token off the login path.
    username = user.username
    if user.html5 and username not in _guacamole_login_tasks:
        try:
            task = asyncio.create_task(GuacamoleDatabaseService().prepare_login(username))
        except GuacamoleDatabaseError:
            pass  # database auth not configured
        else:
            _guacamole_login_tasks[username] = task
            task.add_done_callback(lambda _task: _guacamole_login_tasks.pop(username, None))

    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        path="/",
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        max_age=_session_cookie_max_age(),
    )
    response.set_cookie(
        key=settings.SESSION_USER_COOKIE,
        value=user.username,
        path="/",
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        max_age=_session_cookie_max_age(),
    )

    await audit_service.record("auth.login", actor=user.username)
    return {
        "code": 200,
        "status": "success",
        "message": "User logged in (90013).",
        "data": UserRead.model_validate(user).model_dump(),
        "access_token": access_token,
        "token_type": "bearer",
    }


@router.post("/register", summary="Register the first user, or create a user (administrators)")
async def register(
    request: UserCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead | None = Depends(get_optional_user),
):
    """Register a new user. Admin only, unless no users exist (first user becomes admin)."""
    from sqlalchemy import select, func
    from app.models.user import User

    auth_service = AuthService(db)

    # Allow first user to register without auth (becomes admin)
    result = await db.execute(select(func.count()).select_from(User))
    user_count = result.scalar()

    if user_count > 0 and (not current_user or current_user.role != UserRole.ADMIN):
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "status": "forbidden", "message": "Admin access required to create users."},
        )

    # Check for duplicate username
    result = await db.execute(select(User).where(User.username == request.username))
    if result.scalar_one_or_none():
        return {
            "code": 400,
            "status": "error",
            "message": f"User {request.username} already exists.",
        }

    role = request.role if current_user and current_user.role == UserRole.ADMIN else UserRole.USER
    if user_count == 0:
        role = UserRole.ADMIN

    user = await auth_service.create_user(
        username=request.username,
        password=request.password,
        email=request.email,
        name=request.name,
        role=role,
    )
    await audit_service.record(
        "user.create",
        # No actor for the first-user bootstrap: nobody is signed in yet.
        actor=current_user.username if current_user else None,
        target_type="user",
        target_id=user.username,
        target_name=user.name,
        detail={"role": role, "bootstrap": user_count == 0},
    )

    return {
        "code": 200,
        "status": "success",
        "message": "User created successfully.",
        "data": UserRead.model_validate(user).model_dump(),
    }


@router.get("", summary="Authentication status (legacy)")
async def get_auth(
    current_user: UserRead = Depends(get_current_user),
):
    """Legacy endpoint — kept for compatibility with the upstream API contract."""
    return {
        "code": 200,
        "status": "success",
        "message": "User has been loaded (90002).",
        "data": current_user.model_dump(),
        "eve_uid": "local",
        "eve_expire": "20991231",
    }


@router.get("/me", summary="Current user")
async def get_me(
    current_user: UserRead = Depends(get_current_user),
):
    """Current user profile."""
    return {
        "code": 200,
        "status": "success",
        "message": "User has been loaded (90002).",
        "data": current_user.model_dump(),
        "eve_uid": "local",
        "eve_expire": "20991231",
    }


async def _logout(
    response: Response,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    auth_service = AuthService(db)
    session_cookie = request.cookies.get(settings.SESSION_COOKIE_NAME)
    user_cookie = request.cookies.get(settings.SESSION_USER_COOKIE)

    if session_cookie and user_cookie:
        user_model = await auth_service.validate_session(session_cookie, user_cookie)
        if user_model:
            await auth_service.destroy_session(user_model)
            # #297: only a session that actually ended is a logout; a stale
            # or missing cookie leaves no trace.
            await audit_service.record("auth.logout", actor=user_model.username)

    response.delete_cookie(key=settings.SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(key=settings.SESSION_USER_COOKIE, path="/")
    return {
        "code": 200,
        "status": "success",
        "message": "User logged out (90014).",
    }


@router.post("/logout")
async def logout(
    response: Response,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    return await _logout(response, request, db)


@router.get(
    "/logout",
    summary="Log out (legacy GET)",
    description="State-changing GET kept for older clients; use `POST /api/auth/logout`.",
    deprecated=True,
)
async def logout_legacy(
    response: Response,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    return await _logout(response, request, db)
