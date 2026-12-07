# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from functools import lru_cache

import asyncpg
import httpx

from app.config import get_settings
from app.schemas.user import UserRead
from app.services.html5_service import DEFAULT_TERMINAL_COLOR_SCHEME, build_guacamole_connection_parameters


class GuacamoleDatabaseError(Exception):
    pass


logger = logging.getLogger("nova-ve.guacamole")

_AUTH_TOKEN_CACHE: dict[tuple[str, str], str] = {}


@dataclass(frozen=True)
class _TokenRequest:
    task: asyncio.Task[str]
    warmup: bool


_AUTH_TOKEN_REQUESTS: dict[tuple[asyncio.AbstractEventLoop, str, str], _TokenRequest] = {}
# #282: last successful use per cache key — drives the keepalive loop so
# only recently-active users stay warm.
_AUTH_TOKEN_LAST_USE: dict[tuple[str, str], float] = {}

# Refresh cached tokens every 10 minutes; entries untouched for 2 hours
# drop out of the keepalive set (a fresh login re-warms them).
_TOKEN_KEEPALIVE_INTERVAL_S = 600
_TOKEN_KEEPALIVE_ACTIVE_WINDOW_S = 7200


async def _token_keepalive_loop() -> None:
    """#282: keep recently-used Guacamole tokens warm.

    Guacamole invalidates API tokens after its idle timeout, so a cached
    token goes stale during long UI-idle periods and the next console
    launch pays the cold path again (validation miss + fresh request
    against a possibly-idle webapp). This loop re-validates/re-requests
    tokens for users active within the last 2 hours, keeping the
    console-open path at its warm cost.
    """
    while True:
        await asyncio.sleep(_TOKEN_KEEPALIVE_INTERVAL_S)
        try:
            service = GuacamoleDatabaseService()
        except GuacamoleDatabaseError:
            continue  # not configured — nothing to keep warm
        current_url = service.settings.GUACAMOLE_INTERNAL_URL.strip()
        for cache_key in list(_AUTH_TOKEN_LAST_USE):
            # Re-read activity after each await. A user may have signed in
            # while an earlier account was being refreshed.
            last_use = _AUTH_TOKEN_LAST_USE[cache_key]
            if time.monotonic() - last_use > _TOKEN_KEEPALIVE_ACTIVE_WINDOW_S:
                _AUTH_TOKEN_LAST_USE.pop(cache_key)
                continue
            internal_url, username = cache_key
            if internal_url == current_url:
                await service.warm_auth_token(username, track_activity=False)


_token_keepalive_task: asyncio.Task | None = None


def start_token_keepalive() -> None:
    """Start the keepalive loop once per process (app startup)."""
    global _token_keepalive_task
    if _token_keepalive_task is not None and not _token_keepalive_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _token_keepalive_task = loop.create_task(_token_keepalive_loop())


class GuacamoleDatabaseService:
    ROOT_GROUP_NAME = "nova-ve"

    def __init__(self) -> None:
        self.settings = get_settings()
        self.database_url = self.settings.GUACAMOLE_DATABASE_URL.strip()
        if not self.database_url:
            raise GuacamoleDatabaseError("Guacamole database auth is not configured.")

    async def create_console_url(
        self,
        current_user: UserRead,
        *,
        host: str,
        port: int,
        protocol: str,
        connection_name: str,
        connection_key: str | None = None,
        rdp_password: str | None = None,
        credentials: dict[str, str] | None = None,
        rdp_options: dict[str, str] | None = None,
        color_scheme: str = DEFAULT_TERMINAL_COLOR_SCHEME,
        font_name: str | None = None,
        font_size: int | None = None,
    ) -> str:
        username = self._guacamole_username(current_user)
        password = self._guacamole_password(current_user)
        target_host = self._target_host(host)
        stable_connection_key = connection_key or connection_name

        connection_id = None
        entity_id = None
        for attempt in range(3):
            try:
                conn = await asyncpg.connect(self._asyncpg_dsn(), ssl=False)
                async with conn.transaction():
                    entity_id = await self._ensure_entity(conn, username)
                    await self._ensure_user(conn, entity_id, password, refresh_existing=True)
                    root_group_id = await self._ensure_root_connection_group(conn)
                    group_id = await self._ensure_connection_group(conn, username, root_group_id)
                    connection_id = await self._ensure_connection(
                        conn,
                        group_id=group_id,
                        name=self._connection_name(current_user, stable_connection_key, protocol),
                        protocol=protocol,
                        host=target_host,
                        port=port,
                        rdp_password=rdp_password,
                        credentials=credentials,
                        rdp_options=rdp_options,
                        color_scheme=color_scheme,
                        font_name=font_name,
                        font_size=font_size,
                    )
                    await self._ensure_connection_permission(conn, entity_id, connection_id)
                await conn.close()
                break
            except Exception as exc:
                try:
                    await conn.close()
                except Exception:
                    pass
                if attempt == 2:
                    raise GuacamoleDatabaseError(f"Guacamole database provisioning failed: {exc}") from exc
                await asyncio.sleep(0.25 * (attempt + 1))

        if connection_id is None:
            raise GuacamoleDatabaseError("Guacamole database provisioning did not produce a connection id.")

        auth_token = await self._auth_token(username, password)

        await self._disconnect_active_for_connection(auth_token, connection_id)

        client_identifier = self._client_identifier(connection_id)
        return f"{self._public_path()}#/client/{client_identifier}?token={auth_token}"

    def _target_host(self, fallback_host: str) -> str:
        target_host = self.settings.GUACAMOLE_TARGET_HOST.strip()
        if target_host:
            return target_host
        return fallback_host

    def _public_path(self) -> str:
        public_path = self.settings.GUACAMOLE_PUBLIC_PATH.strip() or "/html5/"
        if "://" not in public_path and not public_path.startswith("/"):
            public_path = f"/{public_path}"
        if not public_path.endswith("/"):
            public_path = f"{public_path}/"
        return public_path

    def _asyncpg_dsn(self) -> str:
        if self.database_url.startswith("postgresql+asyncpg://"):
            return "postgresql://" + self.database_url.split("://", 1)[1]
        return self.database_url

    def _internal_url(self, path: str) -> str:
        base = self.settings.GUACAMOLE_INTERNAL_URL.strip() or "http://127.0.0.1:8081/html5/"
        if not base.endswith("/"):
            base = f"{base}/"
        return f"{base.rstrip('/')}/{path.lstrip('/')}"

    @staticmethod
    def _guacamole_username(current_user: UserRead) -> str:
        return str(current_user.username).strip() or "user"

    def _guacamole_password(self, current_user: UserRead) -> str:
        username = self._guacamole_username(current_user)
        material = f"{self.settings.SECRET_KEY}:{username}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    @staticmethod
    def _node_key_prefix(lab_id: str, node_id: int) -> str:
        raw_prefix = f"{lab_id}:{node_id}:".replace(":", "-")
        if len(raw_prefix) <= 72:
            return raw_prefix
        lab_hash = hashlib.sha256(lab_id.encode("utf-8")).hexdigest()[:16]
        return f"{lab_hash}-{node_id}-"[:72]

    @classmethod
    def _connection_name(cls, current_user: UserRead, connection_key: str, protocol: str) -> str:
        username = str(current_user.username).strip() or "user"
        base = f"{connection_key}-{protocol}-{username}"
        digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:12]
        parts = connection_key.split(":", 2)
        if len(parts) == 3 and parts[1].isascii() and parts[1].isdigit():
            node_prefix = cls._node_key_prefix(parts[0], int(parts[1]))
            safe_prefix = f"{node_prefix}{parts[2].replace(':', '-')}"[:72]
        else:
            safe_prefix = connection_key.replace(":", "-")[:72]
        return f"{safe_prefix}-{protocol}-{digest}"[:120]
    def _client_identifier(self, connection_id: int) -> str:
        raw = f"{connection_id}\0c\0{self.settings.GUACAMOLE_DATA_SOURCE}".encode("utf-8")
        import base64

        return base64.b64encode(raw).decode("utf-8")

    async def _ensure_entity(self, conn, username: str) -> int:
        lookup = "SELECT entity_id FROM guacamole_entity WHERE type = 'USER' AND name = $1"
        entity_id = await conn.fetchval(lookup, username)
        if entity_id is None:
            entity_id = await conn.fetchval(
                """
                INSERT INTO guacamole_entity (name, type)
                VALUES ($1, 'USER')
                ON CONFLICT (type, name) DO NOTHING
                RETURNING entity_id
                """,
                username,
            )
            if entity_id is None:
                # A console open and login can provision at the same time.
                # Read again to see the other transaction's committed row.
                entity_id = await conn.fetchval(lookup, username)
                if entity_id is None:
                    raise GuacamoleDatabaseError("Guacamole account was removed during provisioning.")
        return int(entity_id)

    async def _ensure_user(self, conn, entity_id: int, password: str, *, refresh_existing: bool) -> None:
        password_hash = hashlib.sha256(password.encode("utf-8")).digest()
        await conn.execute(
            """
            INSERT INTO guacamole_user (
                entity_id, password_hash, password_salt, password_date, disabled, expired
            )
            VALUES ($1, $2, NULL, NOW(), FALSE, FALSE)
            ON CONFLICT (entity_id) DO UPDATE SET
                password_hash = EXCLUDED.password_hash,
                password_salt = EXCLUDED.password_salt,
                password_date = EXCLUDED.password_date,
                disabled = EXCLUDED.disabled,
                expired = EXCLUDED.expired
            WHERE $3::boolean
            """,
            entity_id,
            password_hash,
            refresh_existing,
        )

    async def _ensure_root_connection_group(self, conn) -> int:
        group_id = await conn.fetchval(
            """
            SELECT connection_group_id
            FROM guacamole_connection_group
            WHERE connection_group_name = $1 AND parent_id IS NULL
            ORDER BY connection_group_id
            LIMIT 1
            """,
            self.ROOT_GROUP_NAME,
        )
        if group_id is not None:
            return int(group_id)

        group_id = await conn.fetchval(
            """
            INSERT INTO guacamole_connection_group (connection_group_name, type)
            VALUES ($1, 'ORGANIZATIONAL')
            RETURNING connection_group_id
            """,
            self.ROOT_GROUP_NAME,
        )
        return int(group_id)

    async def _ensure_connection_group(self, conn, username: str, root_group_id: int) -> int:
        group_name = f"nova-ve:{username}"
        group_id = await conn.fetchval(
            """
            SELECT connection_group_id
            FROM guacamole_connection_group
            WHERE connection_group_name = $1 AND parent_id = $2
            ORDER BY connection_group_id
            LIMIT 1
            """,
            group_name,
            root_group_id,
        )
        if group_id is not None:
            return int(group_id)

        group_id = await conn.fetchval(
            """
            INSERT INTO guacamole_connection_group (connection_group_name, parent_id, type)
            VALUES ($1, $2, 'ORGANIZATIONAL')
            RETURNING connection_group_id
            """,
            group_name,
            root_group_id,
        )
        return int(group_id)

    async def _ensure_connection(
        self,
        conn,
        *,
        group_id: int,
        name: str,
        protocol: str,
        host: str,
        port: int,
        rdp_password: str | None = None,
        credentials: dict[str, str] | None = None,
        rdp_options: dict[str, str] | None = None,
        color_scheme: str = DEFAULT_TERMINAL_COLOR_SCHEME,
        font_name: str | None = None,
        font_size: int | None = None,
    ) -> int:
        connection_id = await conn.fetchval(
            """
            SELECT connection_id
            FROM guacamole_connection
            WHERE connection_name = $1 AND parent_id = $2
            """,
            name,
            group_id,
        )
        if connection_id is None:
            connection_id = await conn.fetchval(
                """
                INSERT INTO guacamole_connection (connection_name, parent_id, protocol)
                VALUES ($1, $2, $3)
                RETURNING connection_id
                """,
                name,
                group_id,
                protocol,
            )
            connection_id = int(connection_id)
        else:
            connection_id = int(connection_id)
            await conn.execute(
                """
                UPDATE guacamole_connection
                SET protocol = $1
                WHERE connection_id = $2
                """,
                protocol,
                connection_id,
            )

        await conn.execute(
            "DELETE FROM guacamole_connection_parameter WHERE connection_id = $1",
            connection_id,
        )

        params = self._connection_parameters(
            host=host,
            port=port,
            protocol=protocol,
            rdp_password=rdp_password,
            credentials=credentials,
            rdp_options=rdp_options,
            color_scheme=color_scheme,
            font_name=font_name,
            font_size=font_size,
        )

        for parameter_name, parameter_value in params.items():
            await conn.execute(
                """
                INSERT INTO guacamole_connection_parameter (
                    connection_id,
                    parameter_name,
                    parameter_value
                )
                VALUES ($1, $2, $3)
                """,
                connection_id,
                parameter_name,
                parameter_value,
            )

        return connection_id

    def _connection_parameters(
        self,
        *,
        host: str,
        port: int,
        protocol: str,
        rdp_password: str | None = None,
        credentials: dict[str, str] | None = None,
        rdp_options: dict[str, str] | None = None,
        color_scheme: str = DEFAULT_TERMINAL_COLOR_SCHEME,
        font_name: str | None = None,
        font_size: int | None = None,
    ) -> dict[str, str]:
        effective_credentials = credentials
        if effective_credentials is None and protocol == "rdp" and rdp_password is not None:
            effective_credentials = {"username": "lab", "password": rdp_password}
        settings = getattr(self, "settings", None)
        resolved_font_name = (
            font_name.strip()
            if font_name is not None
            else str(getattr(settings, "GUACAMOLE_TERMINAL_FONT_NAME", "") or "").strip()
        )
        resolved_font_size = (
            font_size
            if font_size is not None
            else int(getattr(settings, "GUACAMOLE_TERMINAL_FONT_SIZE", 12) or 12)
        )
        return build_guacamole_connection_parameters(
            host,
            port,
            protocol,
            credentials=effective_credentials,
            rdp_options=rdp_options,
            font_name=resolved_font_name,
            font_size=resolved_font_size,
            color_scheme=color_scheme,
            include_telnet_disable_auth=True,
        )

    async def clear_connection_passwords(self, lab_id: str, node_id: int) -> None:
        if not self.database_url:
            return
        safe_prefix = self._node_key_prefix(lab_id, node_id)
        escaped_prefix = (
            safe_prefix.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"{escaped_prefix}%"
        conn = await asyncpg.connect(self._asyncpg_dsn(), ssl=False)
        try:
            await conn.execute(
                """
                DELETE FROM guacamole_connection_parameter AS p
                USING guacamole_connection AS c
                WHERE p.connection_id = c.connection_id
                  AND p.parameter_name = 'password'
                  AND c.connection_name LIKE $1 ESCAPE '\\'
                """,
                pattern,
            )
        finally:
            await conn.close()
    async def _ensure_connection_permission(self, conn, entity_id: int, connection_id: int) -> None:
        await conn.execute(
            """
            DELETE FROM guacamole_connection_permission
            WHERE entity_id = $1
              AND connection_id = $2
              AND permission = 'READ'
            """,
            entity_id,
            connection_id,
        )
        await conn.execute(
            """
            INSERT INTO guacamole_connection_permission (
                entity_id,
                connection_id,
                permission
            )
            VALUES ($1, $2, 'READ')
            """,
            entity_id,
            connection_id,
        )

    async def _request_auth_token(self, username: str, password: str) -> str:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                self._internal_url("/api/tokens"),
                data={"username": username, "password": password},
            )
        if response.status_code >= 400:
            raise GuacamoleDatabaseError(f"Guacamole token exchange failed: HTTP {response.status_code}")
        payload = response.json()
        auth_token = str(payload.get("authToken", "")).strip()
        if not auth_token:
            raise GuacamoleDatabaseError("Guacamole token exchange returned no auth token.")
        return auth_token

    async def _auth_token(
        self, username: str, password: str, *, warmup: bool = False, track_activity: bool = True,
    ) -> str:
        cache_key = (self.settings.GUACAMOLE_INTERNAL_URL.strip(), username)
        request = self._token_request(cache_key, username, password, warmup=warmup)
        try:
            # Cancelling one caller must leave the shared request available.
            auth_token = await asyncio.shield(request.task)
        except Exception:
            if warmup or not request.warmup:
                raise
            # The warm-up can run before the first console provisions its
            # Guacamole user. Retry once after the foreground provisioning.
            retry = self._token_request(cache_key, username, password, warmup=False)
            auth_token = await asyncio.shield(retry.task)
        if track_activity:
            _AUTH_TOKEN_LAST_USE[cache_key] = time.monotonic()
        return auth_token

    def _token_request(
        self, cache_key: tuple[str, str], username: str, password: str, *, warmup: bool,
    ) -> _TokenRequest:
        request_key = (asyncio.get_running_loop(), *cache_key)
        request = _AUTH_TOKEN_REQUESTS.get(request_key)
        if request is None or request.task.done():
            task = asyncio.create_task(self._load_auth_token(cache_key, username, password))
            request = _TokenRequest(task=task, warmup=warmup)
            _AUTH_TOKEN_REQUESTS[request_key] = request

            def clear_request(finished: asyncio.Task[str]) -> None:
                if _AUTH_TOKEN_REQUESTS.get(request_key) is request:
                    _AUTH_TOKEN_REQUESTS.pop(request_key)
                if not finished.cancelled():
                    finished.exception()  # A caller may have disconnected before completion.

            task.add_done_callback(clear_request)
        return request

    async def _load_auth_token(
        self, cache_key: tuple[str, str], username: str, password: str,
    ) -> str:
        cached = _AUTH_TOKEN_CACHE.get(cache_key)
        if cached and await self._token_is_valid(cached):
            return cached

        auth_token = await self._request_auth_token(username, password)
        _AUTH_TOKEN_CACHE[cache_key] = auth_token
        return auth_token

    async def prepare_login(self, username: str) -> None:
        """Create a missing DB-backed account before warming its token (#282)."""
        username = str(username).strip() or "user"
        try:
            conn = await asyncpg.connect(self._asyncpg_dsn(), ssl=False, timeout=5, command_timeout=5)
            try:
                async with conn.transaction():
                    exists = await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM guacamole_entity AS e
                            JOIN guacamole_user AS u USING (entity_id)
                            WHERE e.type = 'USER' AND e.name = $1
                        )
                        """,
                        username,
                    )
                    if not exists:
                        entity_id = await self._ensure_entity(conn, username)
                        password = self._token_password_for(username)
                        await self._ensure_user(conn, entity_id, password, refresh_existing=False)
            finally:
                await conn.close(timeout=5)
        except Exception:  # noqa: BLE001 — best-effort background provisioning
            logger.debug("guacamole login provisioning failed for %s", username, exc_info=True)
            return

        # Guacamole must be able to read the committed account.
        await self.warm_auth_token(username)

    async def warm_auth_token(self, username: str, *, track_activity: bool = True) -> None:
        """Populate the token cache for *username* off the critical path (#282).

        The fresh-token request against an idle Guacamole webapp costs
        ~0.5s+ (Java/Tomcat + DB-auth warmup), which is exactly the stall
        users saw on the first console launch after login. Fire-and-forget
        safe: every failure is swallowed — the console path re-requests on
        its own if the cache is still empty.
        """
        if not self.database_url:
            return
        try:
            password = self._token_password_for(username)
            await self._auth_token(username, password, warmup=True, track_activity=track_activity)
            logger.debug("guacamole token pre-warmed for %s", username)
        except Exception:  # noqa: BLE001 — best-effort warm-up
            logger.debug("guacamole token pre-warm failed for %s", username, exc_info=True)

    def _token_password_for(self, username: str) -> str:
        # _guacamole_password takes the full UserRead; derive the same
        # material directly so warm-up needs only the username.
        normalized = str(username).strip() or "user"
        material = f"{self.settings.SECRET_KEY}:{normalized}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    async def _disconnect_active_for_connection(self, auth_token: str, connection_id: int) -> None:
        # Telnet `,server,nowait` accepts multiple TCP clients but routes serial I/O to one;
        # a stale guacd tunnel left behind by a torn-down WebSocket will silently swallow new
        # opens. Before issuing a fresh URL, ask Guacamole to terminate any active tunnels
        # for this connection so the new client lands on a clean socket.
        target_id = str(connection_id)
        data_source = self.settings.GUACAMOLE_DATA_SOURCE
        list_url = self._internal_url(f"/api/session/data/{data_source}/activeConnections")
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(list_url, params={"token": auth_token})
                if response.status_code >= 400:
                    return
                active = response.json() or {}
                stale_ids = [
                    str(tunnel_id)
                    for tunnel_id, tunnel in active.items()
                    if str((tunnel or {}).get("connectionIdentifier", "")) == target_id
                ]
                if not stale_ids:
                    return
                patch_url = self._internal_url(f"/api/session/data/{data_source}/activeConnections")
                patch_body = [{"op": "remove", "path": f"/{tid}"} for tid in stale_ids]
                await client.patch(patch_url, params={"token": auth_token}, json=patch_body)
        except httpx.HTTPError:
            return

    async def _token_is_valid(self, auth_token: str) -> bool:
        data_source = self.settings.GUACAMOLE_DATA_SOURCE
        url = self._internal_url(f"/api/session/data/{data_source}/self/effectivePermissions")
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(url, params={"token": auth_token})
        except httpx.HTTPError:
            return False
        return response.status_code < 400
