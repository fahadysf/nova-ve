# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""``api_get``: a bounded, read-only window onto the REST API (#560).

The lab assistant sometimes needs a fact no dedicated operation returns. This
operation lets it issue a ``GET`` on the caller's behalf, held to three rules:

* **The token table decides.** The path is resolved to its route template
  in-process, and only templates a token may ``GET`` (``REST_PAT_ROUTES``)
  are called. The request then carries the caller's own credential, so scope
  and folder confinement apply exactly as for any token.
* **Some readable routes stay out of reach.** Every legacy ``GET`` with a
  side effect (``STATE_CHANGING_GET_ROUTES``), and those
  :data:`DENIED_ROUTE_PREFIXES`, :data:`DENIED_ROUTE_SUFFIXES`,
  :data:`DENIED_ROUTE_FRAGMENTS` and :data:`_APPROVAL_LIST` name, with the
  reason for each. A ``follow`` query, which would stream, is refused too.
* **Only JSON comes back, secrets blanked.** Values under credential-like keys,
  and the ``value`` of a pair that names a credential, are replaced before
  the result leaves this module.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.routing import Match, Route

from app.services.api_tokens import REST_PAT_ROUTES, STATE_CHANGING_GET_ROUTES

MAX_PATH_CHARS = 512
MAX_QUERY_KEYS = 20
MAX_QUERY_KEY_CHARS = 64
MAX_QUERY_VALUE_CHARS = 512

# Readable by a token, but not by the assistant: account, identity and user
# administration (who may act, and as whom), host-wide settings and the IOU
# license, and the system logs, which carry other users' activity.
DENIED_ROUTE_PREFIXES: tuple[str, ...] = (
    "/api/account",
    "/api/auth",
    "/api/users",
    "/api/system/settings",
    "/api/system/iourc",
    "/api/system/logs",
)

# Downloads, launchers and host internals, each refused for the reason given.
# ``_rest`` reads a whole body before it can tell it is not JSON, so a route
# that never answers JSON is refused here rather than read and discarded.
DENIED_ROUTE_SUFFIXES: tuple[str, ...] = (
    "/cast",  # recording: asciinema cast file, bulk download
    "/log",  # recording: raw console log, text/plain (``/content`` is the JSON form)
    "/files/{capture}",  # snippet-run capture file, plain-text download
    "/files/{capture}/content",  # the same capture, bulk text
    "/iol-snapshot",  # IOL snapshot, binary tar
    "/config-snapshot",  # node NVRAM snapshot, binary tar (#695)
    "/nvram-recovery-points/{point_name}",  # versioned NVRAM archive, binary tar (#796)
    "/bundle",  # lab bundle with config artifacts, binary tar.gz (#696)
    "/config-backups",  # node config backup listing: the assistant has no config-backup tooling (#428)
    "/config-backups/{backup_name}",  # node config backup, binary tar with secret-bearing config
    "/icons/{filename}",  # node icon, binary image
    "/console",  # console endpoint for a client to connect to: a launcher
    "/telnet",  # telnet:// launcher file; records a console opening
    "/rdp",  # .rdp launcher file; records a console opening
    "/html5",  # redirect into a new console session
    "/external-console",  # external console launcher; records a console opening
    "/console/screen",  # an open console's text: reached through the console tools, which say so to the user
    "/console/profile",  # the console tools' own view of a node's profile
    "/snippet-catalog",  # lab picker; headless snippet discovery has its own route
    "/console-login",  # which console sign-in fields are saved: not for the assistant to probe
    "/qemu-preview",  # host command line: host paths and console options
    "/live_mac",  # probes the running node and publishes a runtime event to the lab's viewers: a side effect
)

# Exports hand out whole artifacts in bulk; packet capture streams traffic.
DENIED_ROUTE_FRAGMENTS: tuple[str, ...] = ("/export", "/capture")

# The approval queues (``/api/labs/_/wipe-approvals`` and its siblings) are a
# person's screen: a credential never reads the queue it could be approved from.
_APPROVAL_LIST = re.compile(r"/api/(labs|folders)/_/[^/]+-approvals")

# Query parameters that turn a read into a stream that never ends (``follow``
# on a node's log): ``_rest`` would wait on it forever.
_STREAMING_QUERY_KEYS = frozenset({"follow"})

# Redaction works two ways. On the words of a key (``preSharedKey``,
# ``pre_shared_key`` and ``pre-shared key`` are all ``pre shared key``), so
# ``bypass``, ``passive`` and ``keyboard`` survive while every spelling of a
# secret goes. And on the key with case and separators removed, where a
# compound as one token (``enablepassword``, ``ROOTPASSWORD``, ``privatekey``,
# ``authtoken``) is found as a substring. ``tokenizer`` goes with ``token``:
# a false redaction costs a field, a missed secret costs the secret.
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_SECRET_WORDS = frozenset({
    "password", "passwords", "passwd", "pwd", "passphrase", "secret", "secrets",
    "token", "tokens", "psk", "community", "credential", "credentials",
    "authorization", "cookie", "cookies", "apikey", "privkey", "sshkey", "authkey", "pass",
})
_SECRET_COMPOUNDS = (
    "password", "passwd", "passphrase", "passcode", "secret", "token", "privatekey", "presharedkey", "apikey",
    "authkey", "credential", "community",
)
_SEPARATORS = re.compile(r"[^a-z0-9]")
# ``<qualifier> key``: ``api key``, ``private key``, ``pre shared key``, ...
_KEY_QUALIFIERS = frozenset({
    "api", "private", "priv", "ssh", "auth", "authentication", "shared", "preshared",
    "secret", "encryption", "access", "signing",
})
# ``{"key": "DB_PASSWORD", "value": "..."}``: a name/value pair names its
# secret in a sibling field.
_NAME_FIELDS = ("key", "name", "field")
_REDACTED = "[redacted]"
_QUERY_KEY = re.compile(r"[A-Za-z0-9_.\-\[\]]+")


class ApiGet(BaseModel):
    """Arguments of ``api_get``. Shares ``Args``' configuration (unknown
    fields refused) without importing ``mcp_tools``, which registers this."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=5, max_length=MAX_PATH_CHARS,
        description="An API path starting with /api/, without a query string.",
    )
    query: dict[str, str] | None = Field(None, description="Query parameters, at most 20.")

    @field_validator("path")
    @classmethod
    def _plain_api_path(cls, value: str) -> str:
        if not value.startswith("/api/"):
            raise ValueError("the path must start with /api/")
        if any(ch in value for ch in "?#%\\") or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("the path must be plain: no query string, fragment, escapes or control characters")
        if "//" in value or any(part in (".", "..") for part in value.split("/")):
            raise ValueError("the path must not contain empty, '.' or '..' segments")
        return value

    @field_validator("query")
    @classmethod
    def _bounded_query(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        if len(value) > MAX_QUERY_KEYS:
            raise ValueError(f"at most {MAX_QUERY_KEYS} query parameters")
        for key, item in value.items():
            if len(key) > MAX_QUERY_KEY_CHARS or not _QUERY_KEY.fullmatch(key):
                raise ValueError(f"query keys are 1 to {MAX_QUERY_KEY_CHARS} of A-Z a-z 0-9 _ . - [ ]")
            if len(item) > MAX_QUERY_VALUE_CHARS or any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
                raise ValueError(f"query values are at most {MAX_QUERY_VALUE_CHARS} visible characters")
        return value


def route_template(app: Any, path: str) -> str | None:
    """The template of the route a ``GET`` of ``path`` reaches, or ``None``.

    The same first-full-match walk the router makes (see
    ``dependencies.matched_route_path``), over a synthetic request scope.
    """
    scope = {"type": "http", "method": "GET", "path": path, "root_path": "", "query_string": b"", "headers": []}
    for candidate in getattr(app, "routes", ()):
        match, _child_scope = candidate.matches(scope)
        if match == Match.FULL:
            return candidate.path if isinstance(candidate, Route) else None
    return None


def is_denied(template: str) -> bool:
    """Whether a token-readable route is still out of the assistant's reach."""
    return (
        ("GET", template) in STATE_CHANGING_GET_ROUTES
        or any(template == prefix or template.startswith(prefix + "/") for prefix in DENIED_ROUTE_PREFIXES)
        or template.endswith(DENIED_ROUTE_SUFFIXES)
        or any(fragment in template for fragment in DENIED_ROUTE_FRAGMENTS)
        or _APPROVAL_LIST.fullmatch(template) is not None
    )


def credential_like(name: Any) -> bool:
    """Whether a key names a secret, judged on its words and on its compounds."""
    text = str(name)
    words = [word.lower() for word in _WORD.findall(text)]
    squashed = _SEPARATORS.sub("", text.lower())
    return any(compound in squashed for compound in _SECRET_COMPOUNDS) or any(word in _SECRET_WORDS for word in words) or any(
        first in _KEY_QUALIFIERS and second in ("key", "keys") for first, second in zip(words, words[1:])
    )


def redact(value: Any) -> Any:
    """``value`` with every item under a credential-like key blanked, and the
    ``value`` of a pair whose ``key``, ``name`` or ``field`` names a secret."""
    if isinstance(value, dict):
        pair_is_secret = any(
            isinstance(value.get(field), str) and credential_like(value[field]) for field in _NAME_FIELDS
        )
        return {
            key: _REDACTED if credential_like(key) or (pair_is_secret and key == "value") else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


async def run_api_get(request, principal, credential, args: ApiGet) -> dict:
    """``GET`` ``args.path`` as the caller and return its redacted JSON data."""
    from app.services.mcp_tools import ToolError, _rest

    template = route_template(request.app, args.path)
    if template is None or ("GET", template) not in REST_PAT_ROUTES or is_denied(template):
        raise ToolError(403, "This API path is not available to the assistant.", reason="route_not_permitted")
    if args.query and _STREAMING_QUERY_KEYS.intersection(args.query):
        raise ToolError(403, "A streaming read is not available to the assistant.", reason="route_not_permitted")
    try:
        payload = await _rest(request, credential, "GET", args.path, params=args.query)
    except ToolError as exc:
        # ``_rest`` reports a body it could not parse under the response's own
        # status; a success there means the route answered with something else.
        if exc.code < 400:
            raise ToolError(415, "This API path does not return JSON.", reason="unsupported_content") from None
        raise
    except AttributeError:
        # A JSON body that is not an object.
        raise ToolError(415, "This API path returned an unexpected JSON shape.", reason="unsupported_content") from None
    data = payload["data"] if isinstance(payload, dict) and "data" in payload else payload
    return {"path": args.path, "data": redact(data)}
