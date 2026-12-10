import asyncio
import hashlib
from contextlib import suppress

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.dependencies import get_current_admin, get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers import mcp_endpoint
from app.routers.labs import LabAccessDenied, authorize_lab_access
from app.schemas.user import UserRead
from app.services.cloud_inventory_service import list_nat_clouds
from app.services.bridge_cloud_service import list_bridge_clouds
from app.services.shared_network_service import list_shared_networks
from app.services import audit_service, iourc_service, qemu_versions, secret_vault
from app.services import lab_assistant as lab_assistant_service
from app.services import lab_assistant_model, lab_assistant_providers
from app.services.api_tokens import token_policy
from app.services.node_runtime_service import NodeRuntimeService
import ipaddress
import json
import logging
import os
import platform
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import psutil

from pydantic import BaseModel

from app.config import (
    CONSOLE_TERMINAL_FONT_OPTIONS,
    EDITABLE_SETTING_KEYS,
    RESTART_REQUIRED_SETTING_KEYS,
    assistant_provider_origin,
    get_settings,
)

router = APIRouter(prefix="/api", tags=["system"], responses=COMMON_RESPONSES)

# Unauthenticated routes. Router-level ``responses`` are always merged into
# every route, so the common 401/403/404/503 table must not live on the
# router that carries them: a public route would advertise codes it never
# returns.
public_router = APIRouter(tags=["system"])

_logger = logging.getLogger("nova-ve.system")

# Editable settings subset (#265). Values persist to
# BASE_DATA_DIR/system-settings.json and take effect on backend restart —
# get_settings() applies them at boot, and the GET below reports which keys
# carry a persisted override so the UI can flag "restart required" after an
# edit. The tuple lives in config.py (single source of truth).


def _settings_overrides_path():
    return get_settings().BASE_DATA_DIR / "system-settings.json"


def _load_settings_overrides() -> dict:
    try:
        raw = json.loads(_settings_overrides_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: raw[k] for k in EDITABLE_SETTING_KEYS if k in raw} if isinstance(raw, dict) else {}


_VALID_MCP_ROLES = ("admin", "editor", "user")
_LAB_ASSISTANT_API_KEY_SECRET = "lab_assistant_api_key"
# Autonomous mode caps (#563): the duration has a hard maximum of 60 minutes.
_AUTONOMOUS_BOUNDS = {
    "LAB_ASSISTANT_AUTONOMOUS_MAX_MINUTES": (5, 60),
    "LAB_ASSISTANT_AUTONOMOUS_MAX_PLANS": (1, 50),
    "LAB_ASSISTANT_AUTONOMOUS_MAX_CONFIG_LINES": (0, 1000),
}


def _validate_mcp_roles(value, setting: str = "MCP_ALLOWED_ROLES", label: str = "MCP") -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{setting} must be a list of roles.")
    cleaned: list[str] = []
    for item in value:
        role = str(item).strip().lower()
        if role not in _VALID_MCP_ROLES:
            raise ValueError(f"Unsupported {label} role: {role!r}. Allowed: {', '.join(_VALID_MCP_ROLES)}.")
        if role not in cleaned:
            cleaned.append(role)
    return cleaned


def _validate_mcp_origins(value) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("MCP_ALLOWED_ORIGINS must be a list of origins.")
    cleaned: list[str] = []
    for item in value:
        origin = str(item).strip().rstrip("/")
        if not origin:
            continue
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError(
                f"Invalid MCP origin {origin!r}: must be an http(s) origin (scheme + host[:port]) with no path."
            )
        normalized = f"{parsed.scheme}://{parsed.netloc}"
        if normalized not in cleaned:
            cleaned.append(normalized)
    return cleaned


def _validate_assistant_url(value) -> str:
    trimmed = str(value or "").strip()
    if not trimmed:
        return ""
    parsed = urlsplit(trimmed)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "LAB_ASSISTANT_BASE_URL must be an http(s) URL without credentials, query or fragment."
        )
    return trimmed.rstrip("/")


def _validate_override(key: str, value) -> object:
    if key in {
        "MCP_ENABLED", "LAB_ASSISTANT_ENABLED", "LAB_ASSISTANT_TOOLS_ENABLED", "LAB_ASSISTANT_CONSOLE_ENABLED",
        "LAB_ASSISTANT_AUTONOMOUS_ENABLED",
    }:
        return bool(value)
    if key == "MCP_ALLOWED_ROLES":
        return _validate_mcp_roles(value)
    if key == "LAB_ASSISTANT_REVIEW_ROLES":
        return _validate_mcp_roles(value, key, "review mode")
    if key == "LAB_ASSISTANT_AUTONOMOUS_ROLES":
        return _validate_mcp_roles(value, key, "autonomous mode")
    if key in _AUTONOMOUS_BOUNDS:
        low, high = _AUTONOMOUS_BOUNDS[key]
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError(f"{key} must be a whole number.")
        ivalue = int(value)
        if not low <= ivalue <= high:
            raise ValueError(f"{key} must be between {low} and {high}.")
        return ivalue
    if key == "MCP_ALLOWED_ORIGINS":
        return _validate_mcp_origins(value)
    if key == "LAB_ASSISTANT_PROVIDER":
        provider_id = str(value or "").strip().lower()
        if provider_id and provider_id not in lab_assistant_providers.PRESETS_BY_ID:
            raise ValueError(f"Unsupported AI provider preset: {provider_id!r}.")
        return provider_id
    if key == "LAB_ASSISTANT_PROTOCOL":
        proto = str(value or "openai_compat").strip().lower()
        if proto not in lab_assistant_providers.VALID_PROTOCOLS:
            raise ValueError("LAB_ASSISTANT_PROTOCOL must be 'openai_compat' or 'anthropic'.")
        return proto
    if key == "LAB_ASSISTANT_BASE_URL":
        return _validate_assistant_url(value)
    if key == "LAB_ASSISTANT_MODEL":
        model_name = str(value or "").strip()
        if len(model_name) > 160 or any(ord(c) < 32 for c in model_name):
            raise ValueError("LAB_ASSISTANT_MODEL must be at most 160 printable characters.")
        return model_name
    if key == "LAB_ASSISTANT_TEMPERATURE":
        fvalue = float(value)
        if not 0.0 <= fvalue <= 2.0:
            raise ValueError("LAB_ASSISTANT_TEMPERATURE must be between 0.0 and 2.0.")
        return round(fvalue, 2)
    if key == "LAB_ASSISTANT_MAX_TOKENS":
        ivalue = int(value)
        if not 256 <= ivalue <= 32768:
            raise ValueError("LAB_ASSISTANT_MAX_TOKENS must be between 256 and 32768.")
        return ivalue
    if key == "LAB_ASSISTANT_DAILY_LIMIT":
        ivalue = int(value)
        if ivalue != -1 and not 1000 <= ivalue <= 10_000_000:
            raise ValueError("LAB_ASSISTANT_DAILY_LIMIT must be between 1000 and 10000000 (or -1 for unlimited).")
        return ivalue
    if key == "LAB_ASSISTANT_MAX_TOOL_CALLS":
        ivalue = int(value)
        if not 1 <= ivalue <= 100:
            raise ValueError("LAB_ASSISTANT_MAX_TOOL_CALLS must be between 1 and 100.")
        return ivalue
    if key == "DISCOVERY_CADENCE_SECONDS":
        ivalue = int(value)
        if not 5 <= ivalue <= 300:
            raise ValueError("DISCOVERY_CADENCE_SECONDS must be between 5 and 300 seconds.")
        return ivalue
    if key == "NAT_CLOUD_POOL":
        network = ipaddress.ip_network(str(value).strip(), strict=True)
        if isinstance(network, ipaddress.IPv6Network):
            raise ValueError("NAT_CLOUD_POOL must be IPv4.")
        if network.prefixlen > 24:
            raise ValueError("NAT_CLOUD_POOL must be at least large enough to allocate /24 networks.")
        return str(network)
    if key == "SESSION_MAX_AGE":
        ivalue = int(value)
        if ivalue < 300:
            raise ValueError("SESSION_MAX_AGE must be at least 300 seconds.")
        return ivalue
    if key == "EXTERNAL_CONSOLE_HOST":
        # External console launch (#269): the host advertised verbatim in
        # telnet://, vnc:// and rdp:// URLs. Must be a bare hostname or IPv4
        # address — no scheme, port, path, or userinfo — so the emitted
        # host:port URLs stay unambiguous. An empty value persists as an
        # explicit "feature disabled" override.
        text_value = str(value).strip()
        if not text_value:
            return ""
        if any(char in text_value for char in ("/", ":", "@", " ")) or not text_value.replace(".", "").replace("-", "").isalnum():
            raise ValueError(
                "EXTERNAL_CONSOLE_HOST must be a bare hostname or IPv4 address "
                "(no scheme, port, path, or credentials)."
            )
        return text_value
    if key == "GUACAMOLE_TERMINAL_FONT_NAME":
        # #283: default terminal font for in-browser console sessions.
        # Free-form (fontconfig family name resolved inside guacd); the
        # shipped options list only drives the UI dropdown. Empty = use
        # guacd's own default.
        font_value = str(value).strip()
        if len(font_value) > 64 or any(ord(char) < 32 for char in font_value):
            raise ValueError(
                "GUACAMOLE_TERMINAL_FONT_NAME must be a font family name "
                "(64 characters max, no control characters)."
            )
        return font_value
    raise ValueError(f"Unsupported setting: {key}")


@public_router.get(
    "/api/health",
    summary="Healthcheck",
    description="Public endpoint, no authentication. Checks the database connection.",
)
async def healthcheck(
    db: AsyncSession = Depends(get_db),
):
    await db.execute(text("SELECT 1"))
    return {
        "code": 200,
        "status": "success",
        "message": "Healthcheck passed.",
        "data": {"database": "ok"},
    }


KSM_SYSFS = Path("/sys/kernel/mm/ksm")


def _ksm_facts(base_path: Path | None = None) -> dict:
    """Live Kernel Samepage Merging state from the host sysfs interface.

    QEMU marks guest RAM mergeable itself, so the only host knob is the
    daemon scan: ``run`` starts it, ``pages_sharing``/``pages_shared`` say
    how much it is saving. Never raises — status must not 500 because the
    kernel lacks KSM or /sys is unreadable.
    """
    base = base_path or KSM_SYSFS
    if not base.is_dir():
        return {"available": False}

    def read(name: str) -> int | None:
        try:
            return int((base / name).read_text().strip())
        except (OSError, ValueError):
            return None

    run = read("run")
    sharing, shared = read("pages_sharing"), read("pages_shared")
    page_size = 4096
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError, RuntimeError):
        pass

    facts: dict = {
        "available": True,
        "enabled": run == 1,
        "pages_to_scan": read("pages_to_scan"),
        "sleep_millisecs": read("sleep_millisecs"),
        "pages_sharing": sharing,
        "pages_shared": shared,
    }
    if sharing is not None and shared is not None and shared > 0:
        facts["dedup_ratio"] = round(sharing / shared, 1)
        facts["saved_gb"] = round((sharing - shared) * page_size / 1024**3, 2)
    if run != 1:
        facts["note"] = "KSM is OFF — lab hosts waste most of their dedup capacity this way"
    return facts


def _ksm_status() -> str:
    """Compact status string: enabled/disabled/unsupported."""
    facts = _ksm_facts()
    if not facts.get("available"):
        return "unsupported"
    return "enabled" if facts.get("enabled") else "disabled"


@router.get("/status", summary="Host and runtime status")
async def get_status(
    current_user: UserRead = Depends(get_current_user),
):
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    runtime_counts = NodeRuntimeService().runtime_counts()
    settings = get_settings()
    ksm_facts = _ksm_facts()
    return {
        "code": 200,
        "status": "success",
        "message": "Fetched system status (60001).",
        "data": {
            "version": "0.1.0-alpha",
            # #278: the real distro QEMU version (was a hardcoded 8.0.0).
            "qemu_version": qemu_versions.default_version(),
            "uksm": "unsupported",
            # Live host KSM (was hardcoded "unsupported"); see _ksm_facts.
            "ksm": "unsupported" if not ksm_facts.get("available") else (
                "enabled" if ksm_facts.get("enabled") else "disabled"
            ),
            "ksm_facts": ksm_facts,
            "cpulimit": "enabled",
            "cpu": str(psutil.cpu_count(logical=False)),
            "vCPU": str(psutil.cpu_count(logical=True)),
            "disk": f"{disk.used / (1024**3):.4f}",
            "diskavailable": f"{disk.free / (1024**3):.4f}",
            "mindisk": 10,
            "memtotal": str(mem.total // 1024),
            "cached": 0,
            "mem": f"{mem.percent:.4f}",
            "swap": f"{swap.percent:.4f}",
            "swapavailable": str(swap.free // 1024),
            "iol": runtime_counts["iol"],
            "dynamips": runtime_counts["dynamips"],
            "qemu": runtime_counts["qemu"],
            "docker": runtime_counts["docker"],
            "vpcs": runtime_counts["vpcs"],
            # #265 — live host facts for the status dashboard.
            "cpu_percent": psutil.cpu_percent(interval=None),
            "kernel": platform.release(),
            "hostname": platform.node(),
            "uptime_seconds": int(time.time() - psutil.boot_time()),
            "mem_used_gb": round((mem.total - mem.available) / 1024**3, 2),
            "mem_total_gb": round(mem.total / 1024**3, 2),
            "disk_used_gb": round(disk.used / 1024**3, 2),
            "disk_total_gb": round(disk.total / 1024**3, 2),
            "server_id": hashlib.sha256(f"nova-ve server id:{get_settings().SECRET_KEY}".encode()).hexdigest()[:8],
            "labs_dir": str(settings.LABS_DIR),
            "images_dir": str(settings.IMAGES_DIR),
        },
    }


@router.get("/system/qemu-versions", summary="Installed QEMU versions")
async def get_qemu_versions(
    current_user: UserRead = Depends(get_current_user),
):
    """Installed side-by-side QEMU versions (#278).

    Feeds the node-form/template emulator dropdowns and boot-time
    validation hints. ``default`` is the distribution QEMU that every node
    boots on when ``extras.qemu_version`` is empty; ``versions`` lists the
    optional ``nova-ve-qemu-*`` packages installed under
    ``QEMU_VERSIONS_ROOT`` (``/opt/nova-ve/qemu/<version>/``).
    """
    return {
        "code": 200,
        "status": "success",
        "message": "QEMU versions successfully fetched.",
        "data": qemu_versions.catalog(),
    }


@router.get("/system/settings", summary="Get effective settings")
async def get_settings_route(
    current_user: UserRead = Depends(get_current_user),
):
    """Effective operational settings (#265): live config values plus any
    persisted overrides (which apply on backend restart)."""
    settings = get_settings()
    overrides = _load_settings_overrides()
    admin_lab_automation: dict[str, object] = {}
    if current_user.role == "admin":
        base_dir = getattr(settings, "BASE_DATA_DIR", None)
        vault_api_key = (
            secret_vault.get_secret(_LAB_ASSISTANT_API_KEY_SECRET, base_dir)
            if base_dir is not None
            else None
        )
        env_api_key = str(getattr(settings, "LAB_ASSISTANT_API_KEY", "") or "").strip()
        if vault_api_key:
            api_key_source = "vault"
            api_key_hint = secret_vault.secret_hint(vault_api_key)
        elif env_api_key:
            api_key_source = "env"
            api_key_hint = secret_vault.secret_hint(env_api_key)
        else:
            api_key_source = "none"
            api_key_hint = ""

        assistant_base_url = str(getattr(settings, "LAB_ASSISTANT_BASE_URL", "") or "")
        effective_provider = (
            str(getattr(settings, "LAB_ASSISTANT_PROVIDER", "") or "")
            or lab_assistant_providers.infer_provider_id(assistant_base_url)
        )
        admin_lab_automation = {
            "mcp_allowed_roles": list(getattr(settings, "MCP_ALLOWED_ROLES", ["admin", "editor", "user"])),
            "mcp_allowed_origins": list(getattr(settings, "MCP_ALLOWED_ORIGINS", [])),
            "mcp_status": mcp_endpoint.connection_status(),
            "token_policy": token_policy(),
            "assistant_provider": effective_provider,
            "assistant_protocol": str(getattr(settings, "LAB_ASSISTANT_PROTOCOL", "openai_compat") or "openai_compat"),
            "assistant_base_url": assistant_base_url,
            "assistant_model": str(getattr(settings, "LAB_ASSISTANT_MODEL", "") or ""),
            "assistant_temperature": float(getattr(settings, "LAB_ASSISTANT_TEMPERATURE", 0.2)),
            "assistant_max_tokens": int(getattr(settings, "LAB_ASSISTANT_MAX_TOKENS", 6144)),
            "assistant_daily_limit": int(getattr(settings, "LAB_ASSISTANT_DAILY_LIMIT", 100_000)),
            "assistant_tools_enabled": bool(getattr(settings, "LAB_ASSISTANT_TOOLS_ENABLED", True)),
            "assistant_max_tool_calls": int(getattr(settings, "LAB_ASSISTANT_MAX_TOOL_CALLS", 24)),
            "assistant_console_enabled": bool(getattr(settings, "LAB_ASSISTANT_CONSOLE_ENABLED", False)),
            "assistant_review_roles": list(getattr(settings, "LAB_ASSISTANT_REVIEW_ROLES", ["admin", "editor", "user"])),
            "assistant_autonomous_enabled": bool(getattr(settings, "LAB_ASSISTANT_AUTONOMOUS_ENABLED", False)),
            "assistant_autonomous_roles": list(getattr(settings, "LAB_ASSISTANT_AUTONOMOUS_ROLES", ["admin"])),
            "assistant_autonomous_max_minutes": int(getattr(settings, "LAB_ASSISTANT_AUTONOMOUS_MAX_MINUTES", 30)),
            "assistant_autonomous_max_plans": int(getattr(settings, "LAB_ASSISTANT_AUTONOMOUS_MAX_PLANS", 20)),
            "assistant_autonomous_max_config_lines": int(
                getattr(settings, "LAB_ASSISTANT_AUTONOMOUS_MAX_CONFIG_LINES", 200)
            ),
            "assistant_api_key_configured": api_key_source != "none",
            "assistant_api_key_source": api_key_source,
            "assistant_api_key_hint": api_key_hint,
            "assistant_providers": lab_assistant_providers.list_presets_public(),
            "vault": secret_vault.vault_status(base_dir) if base_dir is not None else None,
        }

    restart_required = any(k in overrides for k in RESTART_REQUIRED_SETTING_KEYS)

    return {
        "code": 200,
        "status": "success",
        "message": "System settings successfully fetched (60078).",
        "data": {
            "auth": {
                "session_max_age": overrides.get("SESSION_MAX_AGE", settings.SESSION_MAX_AGE),
                "session_max_age_effective": settings.SESSION_MAX_AGE,
                "session_cookie": settings.SESSION_COOKIE_NAME,
                "cookie_secure": settings.COOKIE_SECURE,
                "access_token_expire_minutes": settings.ACCESS_TOKEN_EXPIRE_MINUTES,
            },
            "networking": {
                "nat_cloud_pool": overrides.get("NAT_CLOUD_POOL", settings.NAT_CLOUD_POOL),
                "nat_cloud_pool_effective": settings.NAT_CLOUD_POOL,
                "docker_host": settings.DOCKER_HOST,
                # External console launch (#269): empty disables the feature;
                # when set it is advertised verbatim in telnet://, vnc:// and
                # rdp:// URLs and newly started console listeners bind the
                # wildcard address (see config.py for the exposure notes).
                "external_console_host": overrides.get(
                    "EXTERNAL_CONSOLE_HOST", getattr(settings, "EXTERNAL_CONSOLE_HOST", "")
                ),
                "external_console_host_effective": getattr(
                    settings, "EXTERNAL_CONSOLE_HOST", ""
                ),
            },
            "reconciliation": {
                "discovery_cadence_seconds": overrides.get(
                    "DISCOVERY_CADENCE_SECONDS", settings.DISCOVERY_CADENCE_SECONDS
                ),
                "discovery_cadence_seconds_effective": settings.DISCOVERY_CADENCE_SECONDS,
            },
            "console": {
                "guacamole_public_path": settings.GUACAMOLE_PUBLIC_PATH,
                "terminal_font_name": overrides.get(
                    "GUACAMOLE_TERMINAL_FONT_NAME", settings.GUACAMOLE_TERMINAL_FONT_NAME
                ),
                "terminal_font_name_effective": settings.GUACAMOLE_TERMINAL_FONT_NAME,
                # Font families shipped with nova-ve (#283); the dropdown's
                # option list. Free-form values stay valid for custom fonts.
                "terminal_font_options": list(CONSOLE_TERMINAL_FONT_OPTIONS),
                "terminal_font_size": settings.GUACAMOLE_TERMINAL_FONT_SIZE,
            },
            "lab_automation": {
                "mcp_enabled": overrides.get("MCP_ENABLED", settings.MCP_ENABLED),
                "mcp_effective": settings.MCP_ENABLED,
                "assistant_enabled": overrides.get("LAB_ASSISTANT_ENABLED", settings.LAB_ASSISTANT_ENABLED),
                "assistant_effective": settings.LAB_ASSISTANT_ENABLED,
                "assistant_configured": bool(
                    getattr(settings, "LAB_ASSISTANT_BASE_URL", "")
                    and getattr(settings, "LAB_ASSISTANT_MODEL", "")
                ),
                **admin_lab_automation,
            },
            "paths": {
                "labs_dir": str(settings.LABS_DIR),
                "images_dir": str(settings.IMAGES_DIR),
                "templates_dir": str(settings.TEMPLATES_DIR),
                "user_templates_dir": str(settings.USER_TEMPLATES_DIR),
                # #429 — custom console snippet definitions.
                "user_snippets_dir": str(getattr(settings, "USER_SNIPPETS_DIR", "") or ""),
            },
            "overrides": sorted(overrides.keys()),
            "restart_required": restart_required,
        },
    }


class SettingsUpdateBody(BaseModel):
    MCP_ENABLED: bool | None = None
    LAB_ASSISTANT_ENABLED: bool | None = None
    DISCOVERY_CADENCE_SECONDS: int | None = None
    NAT_CLOUD_POOL: str | None = None
    SESSION_MAX_AGE: int | None = None
    EXTERNAL_CONSOLE_HOST: str | None = None
    GUACAMOLE_TERMINAL_FONT_NAME: str | None = None


@router.put("/system/settings", summary="Update settings")
async def put_settings_route(
    body: SettingsUpdateBody,
    current_user: UserRead = Depends(get_current_admin),
):
    """Persist editable settings (#265). Values apply on backend restart."""
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": "No editable settings supplied."},
        )

    validated: dict = {}
    try:
        for key, value in updates.items():
            if value is not None:
                validated[key] = _validate_override(key, value)
    except (ValueError, TypeError) as exc:
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": str(exc)},
        )

    previous = _load_settings_overrides()
    overrides = dict(previous)
    overrides.update(validated)
    path = _settings_overrides_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(overrides, indent=1, sort_keys=True))
    except OSError as exc:
        return JSONResponse(
            status_code=500,
            content={"code": 500, "status": "fail", "message": f"Failed to persist settings: {exc}"},
        )

    # #300: which settings took a new value. Saving the values already in
    # force is not an event worth a row.
    changes = {
        key: {"from": previous.get(key), "to": value}
        for key, value in validated.items()
        if previous.get(key) != value
    }
    if changes:
        await audit_service.record(
            "system.settings",
            actor=current_user.username,
            target_type="system",
            target_id="settings",
            target_name="System settings",
            detail={"changes": changes, "restart_required": True},
        )
    return {
        "code": 200,
        "status": "success",
        "message": "Settings persisted. Restart the backend to apply.",
        "data": {"overrides": sorted(overrides.keys()), "restart_required": True},
    }


class LabAutomationUpdateBody(BaseModel):
    mcp_enabled: bool | None = None
    mcp_allowed_roles: list[str] | None = None
    mcp_allowed_origins: list[str] | None = None
    assistant_enabled: bool | None = None
    assistant_provider: str | None = None
    assistant_protocol: str | None = None
    assistant_base_url: str | None = None
    assistant_model: str | None = None
    assistant_temperature: float | None = None
    assistant_max_tokens: int | None = None
    assistant_daily_limit: int | None = None
    assistant_tools_enabled: bool | None = None
    assistant_max_tool_calls: int | None = None
    assistant_console_enabled: bool | None = None
    assistant_review_roles: list[str] | None = None
    assistant_autonomous_enabled: bool | None = None
    assistant_autonomous_roles: list[str] | None = None
    assistant_autonomous_max_minutes: int | None = None
    assistant_autonomous_max_plans: int | None = None
    assistant_autonomous_max_config_lines: int | None = None
    assistant_api_key: str | None = None
    clear_api_key: bool = False


class LabAutomationTestBody(BaseModel):
    assistant_provider: str | None = None
    assistant_protocol: str | None = None
    assistant_base_url: str | None = None
    assistant_model: str | None = None
    assistant_api_key: str | None = None


_LAB_AUTOMATION_FIELD_MAP = {
    "mcp_enabled": "MCP_ENABLED",
    "mcp_allowed_roles": "MCP_ALLOWED_ROLES",
    "mcp_allowed_origins": "MCP_ALLOWED_ORIGINS",
    "assistant_enabled": "LAB_ASSISTANT_ENABLED",
    "assistant_provider": "LAB_ASSISTANT_PROVIDER",
    "assistant_protocol": "LAB_ASSISTANT_PROTOCOL",
    "assistant_base_url": "LAB_ASSISTANT_BASE_URL",
    "assistant_model": "LAB_ASSISTANT_MODEL",
    "assistant_temperature": "LAB_ASSISTANT_TEMPERATURE",
    "assistant_max_tokens": "LAB_ASSISTANT_MAX_TOKENS",
    "assistant_daily_limit": "LAB_ASSISTANT_DAILY_LIMIT",
    "assistant_tools_enabled": "LAB_ASSISTANT_TOOLS_ENABLED",
    "assistant_max_tool_calls": "LAB_ASSISTANT_MAX_TOOL_CALLS",
    "assistant_console_enabled": "LAB_ASSISTANT_CONSOLE_ENABLED",
    "assistant_review_roles": "LAB_ASSISTANT_REVIEW_ROLES",
    "assistant_autonomous_enabled": "LAB_ASSISTANT_AUTONOMOUS_ENABLED",
    "assistant_autonomous_roles": "LAB_ASSISTANT_AUTONOMOUS_ROLES",
    "assistant_autonomous_max_minutes": "LAB_ASSISTANT_AUTONOMOUS_MAX_MINUTES",
    "assistant_autonomous_max_plans": "LAB_ASSISTANT_AUTONOMOUS_MAX_PLANS",
    "assistant_autonomous_max_config_lines": "LAB_ASSISTANT_AUTONOMOUS_MAX_CONFIG_LINES",
}


@router.put("/system/settings/lab-automation", summary="Update MCP and AI Lab Assistant settings")
async def put_lab_automation_settings(
    body: LabAutomationUpdateBody,
    current_user: UserRead = Depends(get_current_admin),
):
    """Persist MCP & AI Lab Assistant settings and encrypt any API key in the
    account-bound secret vault (#507). Applied live without restart."""
    raw_updates = body.model_dump(exclude_unset=True)
    api_key_supplied = raw_updates.pop("assistant_api_key", None)
    clear_api_key = bool(raw_updates.pop("clear_api_key", False))

    if not raw_updates and api_key_supplied is None and not clear_api_key:
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": "No MCP or AI Lab Assistant settings supplied."},
        )

    validated: dict = {}
    try:
        for field_name, value in raw_updates.items():
            if value is None:
                continue
            setting_key = _LAB_AUTOMATION_FIELD_MAP[field_name]
            validated[setting_key] = _validate_override(setting_key, value)
    except (ValueError, TypeError) as exc:
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": str(exc)},
        )

    settings = get_settings()
    base_dir = settings.BASE_DATA_DIR

    base_url = validated.get("LAB_ASSISTANT_BASE_URL", settings.LAB_ASSISTANT_BASE_URL)
    protocol = validated.get("LAB_ASSISTANT_PROTOCOL", settings.LAB_ASSISTANT_PROTOCOL)
    if "LAB_ASSISTANT_BASE_URL" in validated or "LAB_ASSISTANT_PROTOCOL" in validated:
        preset = lab_assistant_providers.preset_for_endpoint(base_url)
        if preset and protocol not in preset.supported_protocols:
            return JSONResponse(
                status_code=422,
                content={"code": 422, "status": "fail",
                         "message": f"Choose the {preset.protocol} protocol for the {preset.label} endpoint."},
            )

    # Validate the origin before changing the key. The environment key is
    # already restricted to its own origin by get_settings().
    saved_origin = assistant_provider_origin(settings.LAB_ASSISTANT_BASE_URL)
    next_origin = assistant_provider_origin(base_url)
    replaces_key = bool(api_key_supplied and api_key_supplied.strip() and not clear_api_key)
    previous_key = secret_vault.get_secret(_LAB_ASSISTANT_API_KEY_SECRET, base_dir)
    if next_origin and next_origin != saved_origin and previous_key and not (replaces_key or clear_api_key):
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail",
                     "message": "Enter an API key for the new endpoint or clear the stored key first."},
        )

    # Encrypt/store or clear the API key in the account-bound secret vault first
    # so a vault write error never leaves partial settings persisted on disk.
    api_key_action: str | None = None
    try:
        if clear_api_key:
            if secret_vault.delete_secret(_LAB_ASSISTANT_API_KEY_SECRET, base_dir):
                api_key_action = "cleared"
        elif isinstance(api_key_supplied, str) and api_key_supplied.strip():
            secret_vault.set_secret(_LAB_ASSISTANT_API_KEY_SECRET, api_key_supplied.strip(), base_dir)
            api_key_action = "updated"
    except (secret_vault.SecretVaultError, OSError, ValueError) as exc:
        return JSONResponse(
            status_code=500,
            content={"code": 500, "status": "fail", "message": f"Failed to update encrypted API key vault: {exc}"},
        )

    # Persist non-secret settings to system-settings.json (never the API key).
    previous = _load_settings_overrides()
    overrides = dict(previous)
    overrides.update(validated)
    if validated:
        path = _settings_overrides_path()
        staged: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
                staged = Path(file.name)
                json.dump(overrides, file, indent=1, sort_keys=True)
            staged.replace(path)
        except OSError as exc:
            if api_key_action:
                try:
                    if previous_key:
                        secret_vault.set_secret(_LAB_ASSISTANT_API_KEY_SECRET, previous_key, base_dir)
                    else:
                        secret_vault.delete_secret(_LAB_ASSISTANT_API_KEY_SECRET, base_dir)
                except (secret_vault.SecretVaultError, OSError, ValueError):
                    _logger.exception("Could not restore the Lab Assistant API key after a settings write failed")
            return JSONResponse(
                status_code=500,
                content={"code": 500, "status": "fail", "message": f"Failed to persist settings: {exc}"},
            )
        finally:
            if staged:
                with suppress(OSError):
                    staged.unlink(missing_ok=True)

    # Apply live immediately — MCP and LabAssistantService read get_settings() per request.
    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()
    lab_assistant_service.lab_assistant.forget_tools_unsupported()
    # Autonomous mode (#563): turning the assistant, its tools or Autonomous mode off ends every live session now.
    lab_assistant_service.lab_assistant.end_disabled_grants()

    changes: dict[str, object] = {
        key: {"from": previous.get(key), "to": value}
        for key, value in validated.items()
        if previous.get(key) != value
    }
    if api_key_action is not None:
        changes["LAB_ASSISTANT_API_KEY"] = api_key_action

    if changes:
        await audit_service.record(
            "system.lab_automation",
            actor=current_user.username,
            target_type="system",
            target_id="lab_automation",
            target_name="MCP & AI Lab Assistant settings",
            detail={"changes": changes, "applied_live": True},
        )

    refreshed = get_settings()
    vault_key = secret_vault.get_secret(_LAB_ASSISTANT_API_KEY_SECRET, refreshed.BASE_DATA_DIR)
    env_key = (refreshed.LAB_ASSISTANT_API_KEY or "").strip()
    source = "vault" if vault_key else ("env" if env_key else "none")
    hint = secret_vault.secret_hint(vault_key or env_key)

    return {
        "code": 200,
        "status": "success",
        "message": "MCP & AI Lab Assistant settings saved and applied.",
        "data": {
            "applied_live": True,
            "assistant_configured": bool(refreshed.LAB_ASSISTANT_BASE_URL and refreshed.LAB_ASSISTANT_MODEL),
            "assistant_api_key_configured": source != "none",
            "assistant_api_key_source": source,
            "assistant_api_key_hint": hint,
            "vault": secret_vault.vault_status(refreshed.BASE_DATA_DIR),
        },
    }


@router.post("/system/settings/lab-automation/test", summary="Test AI Lab Assistant provider connection")
async def test_lab_automation_connection(
    body: LabAutomationTestBody | None = None,
    current_user: UserRead = Depends(get_current_admin),
):
    """Probe the configured (or draft) AI provider endpoint and credentials (#507)."""
    settings = get_settings()
    lab_assistant_service.lab_assistant.forget_tools_unsupported()
    payload = body or LabAutomationTestBody()

    provider_id = (
        payload.assistant_provider
        if payload.assistant_provider is not None
        else settings.LAB_ASSISTANT_PROVIDER
    )
    preset = lab_assistant_providers.get_preset(provider_id)
    base_url = (
        payload.assistant_base_url
        if payload.assistant_base_url is not None
        else settings.LAB_ASSISTANT_BASE_URL
    )
    model_name = (
        payload.assistant_model
        if payload.assistant_model is not None
        else settings.LAB_ASSISTANT_MODEL
    )
    protocol = (
        payload.assistant_protocol
        if payload.assistant_protocol is not None
        else (settings.LAB_ASSISTANT_PROTOCOL or (preset.protocol if preset else "openai_compat"))
    )

    transient_key = (payload.assistant_api_key or "").strip() if payload.assistant_api_key else ""
    if transient_key:
        api_key = transient_key
    else:
        # Prevent exfiltrating a stored vault/env API key to an arbitrary URL:
        # only attach the stored secret when probing the already-configured origin.
        saved_origin = assistant_provider_origin(settings.LAB_ASSISTANT_BASE_URL)
        same_origin = payload.assistant_base_url is None or (
            saved_origin is not None and assistant_provider_origin(base_url) == saved_origin
        )
        if same_origin:
            api_key = (
                secret_vault.get_secret(_LAB_ASSISTANT_API_KEY_SECRET, settings.BASE_DATA_DIR)
                or (settings.LAB_ASSISTANT_API_KEY or "").strip()
            )
        else:
            api_key = ""

    try:
        result = await lab_assistant_model.test_provider_connection(
            base_url=base_url,
            model=model_name,
            api_key=api_key,
            protocol=protocol,
            extra_headers=preset.extra_headers if preset else (),
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": str(exc)},
        )

    return {
        "code": 200,
        "status": "success",
        "message": result["message"],
        "data": result,
    }


@router.get("/system/iourc", summary="IOURC license status")
async def get_iourc_status(
    current_user: UserRead = Depends(get_current_user),
):
    return {
        "code": 200,
        "status": "success",
        "message": "IOURC license status fetched.",
        "data": iourc_service.status().as_dict(),
    }


@router.post("/system/iourc", summary="Upload the IOURC license")
async def upload_iourc(
    file: UploadFile = File(...),
    current_user: UserRead = Depends(get_current_user),
):
    content = await file.read(iourc_service.IOURC_MAX_BYTES + 1)
    try:
        saved = iourc_service.store_uploaded_iourc(content)
    except iourc_service.IourcError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "code": 400,
                "status": "fail",
                "message": str(exc),
            },
        )
    # #300: that the license was replaced is the fact worth keeping. Its
    # contents are a secret and are never written to the trail.
    await audit_service.record(
        "system.iourc",
        actor=current_user.username,
        target_type="system",
        target_id="iourc",
        target_name="IOL license",
    )
    return {
        "code": 200,
        "status": "success",
        "message": "IOURC license uploaded.",
        "data": saved.as_dict(),
    }


@router.get("/system/bridge-clouds", summary="List host Bridge-Cloud bridges")
async def get_bridge_clouds(
    current_user: UserRead = Depends(get_current_user),
):
    """Enumerate host-owned Bridge-Cloud bridges (``br-eth*``).

    Used by the Bridge-Cloud network-config modal in the frontend to
    populate the host-bridge dropdown.  Auth-gated (mirrors
    ``/api/status`` / ``/api/poll``).  Results are cached server-side for
    5 s to dampen UI poll cost.
    """
    return {
        "code": 200,
        "status": "success",
        "data": await list_bridge_clouds(),
    }


@router.get("/system/clouds", summary="List host cloud resources")
async def get_clouds(
    current_user: UserRead = Depends(get_current_admin),
):
    """Enumerate reusable host cloud resources for network creation."""
    return {
        "code": 200,
        "status": "success",
        "data": {
            "nat_clouds": list_nat_clouds(),
            "bridge_clouds": await list_bridge_clouds(),
            "shared_bridges": list_shared_networks(),
        },
    }


@router.get("/system/shared-networks", summary="List networks offered for sharing")
async def get_shared_networks(
    for_lab: str | None = Query(
        default=None, description="Leave out networks this lab owns or already uses."
    ),
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Networks other labs offer for sharing (#319).

    Open to every signed-in user: the owner opted in, and the listing carries
    only what is needed to pick a network.
    """
    try:
        if for_lab:
            for_lab = await authorize_lab_access(current_user, for_lab, db)
        shared = list_shared_networks(for_lab)
    except (PermissionError, LabAccessDenied) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "code": 200,
        "status": "success",
        "data": shared,
    }


@router.get("/poll", summary="Host disk usage")
async def poll(
    current_user: UserRead = Depends(get_current_user),
):
    disk = psutil.disk_usage("/")
    return {
        "code": 200,
        "status": "success",
        "data": {
            "diskavailable": f"{disk.free / (1024**3):.4f}",
            "disk": f"{disk.used / (1024**3):.4f}",
            "mindisk": 10,
        },
    }


# ----------------------------------------------------------------------
# Log viewer (#265): per-node runtime logs, pattern-filtered tail.
# ----------------------------------------------------------------------
def _docker_log_entry(record_file, record, lab_id: str, node_id) -> dict:
    """Synthetic listing entry for a docker node's daemon-side logs."""
    return {
        "name": record_file.name.replace(".json", ""),
        "label": str(record.get("name") or record_file.stem),
        "kind": "docker",
        "lab_id": lab_id,
        "node_id": node_id,
        "path": f"docker://{lab_id}/{node_id}",
        "size": 0,
        "mtime": int(time.time()),
    }


def _collect_log_files() -> list[dict]:
    """Every node runtime log on disk or in the docker daemon.

    Runtime records live in TMP_DIR/node-runtime/*.json. qemu/iol/dynamips
    records carry ``stdout_log`` (addressable by file path); docker records
    have no stdout file — they are addressable via the synthetic
    ``docker://{lab_id}/{node_id}`` path and read through the runtime
    service's docker-logs adapter.
    """
    settings = get_settings()
    records_dir = settings.TMP_DIR / "node-runtime"
    entries: list[dict] = []
    if not records_dir.exists():
        return entries
    for record_file in sorted(records_dir.glob("*.json")):
        try:
            record = json.loads(record_file.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        lab_id = str(record.get("lab_id") or "")
        node_id = record.get("node_id")
        kind = str(record.get("kind") or "")
        log_path_raw = record.get("stdout_log")
        if not log_path_raw:
            if kind == "docker" and lab_id and node_id is not None:
                entries.append(_docker_log_entry(record_file, record, lab_id, node_id))
            continue
        log_path = Path(str(log_path_raw))
        try:
            stat = log_path.stat()
        except OSError:
            # Docker records reference a stdout file that never materializes
            # (container logs live in the docker daemon) — fall through to
            # the synthetic docker:// path so they stay visible.
            if kind == "docker" and lab_id and node_id is not None:
                entries.append(_docker_log_entry(record_file, record, lab_id, node_id))
            continue
        # Path safety: only surface files under TMP_DIR.
        try:
            resolved = log_path.resolve()
            if settings.TMP_DIR.resolve() not in resolved.parents:
                continue
        except OSError:
            continue
        entries.append(
            {
                "name": record_file.name.replace(".json", ""),
                "label": str(record.get("name") or record_file.stem),
                "kind": kind,
                "lab_id": lab_id,
                "node_id": node_id,
                "path": str(resolved),
                "size": stat.st_size,
                "mtime": int(stat.st_mtime),
            }
        )
    return entries


@router.get("/system/logs", summary="List runtime log files")
async def list_log_files(
    current_user: UserRead = Depends(get_current_admin),
):
    return {
        "code": 200,
        "status": "success",
        "message": "Log files listed.",
        "data": {"logs": _collect_log_files()},
    }


@router.get("/system/logs/tail", summary="Tail a runtime log")
async def tail_log_file(
    path: str,
    lines: int = 200,
    pattern: str = "",
    current_user: UserRead = Depends(get_current_admin),
):
    """Tail a runtime log, optionally filtering by substring.

    File-backed logs must match one of the listed entries verbatim
    (path-safety allowlist); ``docker://`` synthetic paths read through the
    runtime service's docker-logs adapter.
    """
    if lines < 1 or lines > 2000:
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": "lines must be 1..2000."},
        )

    raw_path = str(path)
    if raw_path.startswith("docker://"):
        allowed = {entry["path"]: entry for entry in _collect_log_files()}
        target = allowed.get(raw_path)
        if target is None:
            return JSONResponse(
                status_code=404,
                content={"code": 404, "status": "fail", "message": "Unknown log file."},
            )
        try:
            from app.services.node_runtime_service import NodeRuntimeService

            content = await asyncio.to_thread(
                NodeRuntimeService().read_logs,
                target["lab_id"], int(target["node_id"] or 0), tail=lines,
            )
        except (ValueError, TypeError):
            return JSONResponse(
                status_code=422,
                content={"code": 422, "status": "fail", "message": "Malformed docker log path."},
            )
        except Exception as exc:
            return JSONResponse(
                status_code=500,
                content={"code": 500, "status": "fail", "message": f"Docker logs read failed: {exc}"},
            )
        collected = content.splitlines(keepends=True)
        needle = pattern.strip().lower()
        if needle:
            collected = [line for line in collected if needle in line.lower()]
        return {
            "code": 200,
            "status": "success",
            "message": "Log tail fetched.",
            "data": {
                "log": target,
                "lines": len(collected),
                "pattern": needle,
                "content": "".join(collected),
            },
        }

    allowed = {entry["path"]: entry for entry in _collect_log_files()}
    target = allowed.get(str(Path(path).resolve()))
    if target is None:
        return JSONResponse(
            status_code=404,
            content={"code": 404, "status": "fail", "message": "Unknown log file."},
        )

    try:
        with open(target["path"], "r", encoding="utf-8", errors="ignore") as handle:
            collected = handle.readlines()[-lines:]
    except OSError as exc:
        return JSONResponse(
            status_code=500,
            content={"code": 500, "status": "fail", "message": f"Read failed: {exc}"},
        )

    needle = pattern.strip().lower()
    if needle:
        collected = [line for line in collected if needle in line.lower()]

    return {
        "code": 200,
        "status": "success",
        "message": "Log tail fetched.",
        "data": {
            "log": target,
            "lines": len(collected),
            "pattern": needle,
            "content": "".join(collected),
        },
    }


@router.get("/system/logs/activity", summary="User activity trail")
async def list_activity_log(
    q: str = "",
    category: str = "",
    action: str = "",
    actor: str = "",
    from_ts: int | None = Query(default=None, alias="from"),
    to_ts: int | None = Query(default=None, alias="to"),
    limit: int = Query(default=audit_service.DEFAULT_PAGE_SIZE, ge=1, le=audit_service.MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    current_user: UserRead = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """User activity trail (#297) — who did what, from where, in which lab.

    Admin only. ``q`` is free text over actor, target, lab, source address
    and detail; ``category``/``action``/``actor`` narrow it; ``from``/``to``
    are epoch-second bounds; ``limit``/``offset`` page through the result.
    """
    page = await audit_service.list_entries(
        db,
        q=q,
        category=category,
        action=action,
        actor=actor,
        since=from_ts,
        until=to_ts,
        limit=limit,
        offset=offset,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Activity log loaded.",
        "data": page,
    }
