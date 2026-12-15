# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Per-node console credentials: the sign-in and the console passwords.

The lab assistant (#561) may sign in on a node's console (a login prompt,
an enable password) before it runs read-only commands. What it types comes
from here: one entry per lab identity and node uuid in the encrypted,
account-bound secret vault (:mod:`app.services.secret_vault`), stored under
the name ``console-login:<lab id>:<node uuid>`` as a small JSON object.

The same entry holds the passwords of the node's VNC and RDP consoles, and
a telnet console opened through Guacamole is signed in with the saved
username and password.

Values are write-only to every caller except the console command service:
:func:`has_login` reports *which* sign-in fields are set, never their
values, and nothing here logs a value.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.config import get_settings
from app.services import secret_vault
from app.schemas.node import CONSOLE_PASSWORDS

FIELDS = ("username", "password", "enable_secret")
SECRET_PREFIX = "console-login"
MAX_VALUE_CHARS = 128
# A lab identity or node uuid as the lab file stores them: no separators,
# whitespace or control characters, so one entry can never alias another.
_KEY_PART_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# Printable ASCII only: a CR or LF inside a value would submit a line early.
_VALUE_RE = re.compile(r"^[\x20-\x7e]+$")


def _base_dir() -> Path:
    return get_settings().BASE_DATA_DIR


def secret_name(lab_id: str, node_uuid: str) -> str:
    """The vault name of one node's console sign-in."""
    for label, value in (("lab id", lab_id), ("node uuid", node_uuid)):
        if not isinstance(value, str) or not _KEY_PART_RE.fullmatch(value):
            raise ValueError(f"The {label} is not a valid console sign-in key.")
    return f"{SECRET_PREFIX}:{lab_id}:{node_uuid}"


def _read(name: str) -> dict[str, str]:
    raw = secret_vault.get_secret(name, _base_dir())
    if not raw:
        return {}
    try:
        stored = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(stored, dict):
        return {}
    return {key: value for key, value in stored.items() if key in FIELDS + CONSOLE_PASSWORDS and isinstance(value, str) and value}


def get_login(lab_id: str, node_uuid: str) -> dict | None:
    """The saved fields for one node (a subset of :data:`FIELDS` and :data:`CONSOLE_PASSWORDS`), or ``None``."""
    return _read(secret_name(lab_id, node_uuid)) or None


def _entry(lab_id: str, node_uuid: str) -> str | None:
    """The vault name of a node's entry, or ``None`` when its lab id or uuid cannot name one."""
    try:
        return secret_name(lab_id, node_uuid)
    except ValueError:
        return None


def saved_fields(lab_id: str, node_uuid: str) -> dict[str, str]:
    """The fields saved for one node: empty when none is or when its lab id or uuid cannot name an entry."""
    name = _entry(lab_id, node_uuid)
    return _read(name) if name else {}


def _check_value(field: str, value: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"The console {field.replace('_', ' ')} must be text.")
    if len(value) > MAX_VALUE_CHARS or not _VALUE_RE.fullmatch(value):
        raise ValueError(
            f"The console {field.replace('_', ' ')} must be 1-{MAX_VALUE_CHARS} printable characters."
        )


def _store(name: str, changes: dict[str, str | None]) -> None:
    """Apply ``None``-keeps and ``""``-clears; an entry left with no field is removed."""
    current = _read(name)
    for field, value in changes.items():
        if value is None:
            continue
        if value == "":
            current.pop(field, None)
        else:
            current[field] = value
    if current:
        secret_vault.set_secret(name, json.dumps(current, sort_keys=True), _base_dir())
    else:
        secret_vault.delete_secret(name, _base_dir())


def set_login(
    lab_id: str,
    node_uuid: str,
    *,
    username: str | None = None,
    password: str | None = None,
    enable_secret: str | None = None,
) -> None:
    """Save the given sign-in fields; ``None`` keeps a field, ``""`` clears it."""
    changes = {"username": username, "password": password, "enable_secret": enable_secret}
    for field, value in changes.items():
        if value:
            _check_value(field, value)
    _store(secret_name(lab_id, node_uuid), changes)


def set_console_passwords(
    lab_id: str, node_uuid: str, *, vnc_password: str | None = None, rdp_password: str | None = None
) -> None:
    """Save the node's VNC and RDP console passwords; ``None`` keeps a field, ``""`` clears it."""
    changes = {"vnc_password": vnc_password, "rdp_password": rdp_password}
    for field, value in changes.items():
        if value:
            _check_value(field, value)
    _store(secret_name(lab_id, node_uuid), changes)


def clear_login(lab_id: str, node_uuid: str) -> None:
    """Forget the node's console sign-in and keep its console passwords. Idempotent."""
    _store(secret_name(lab_id, node_uuid), dict.fromkeys(FIELDS, ""))


def forget_node(lab_id: str, node_uuid: str) -> None:
    """Forget every credential of the node. Idempotent; a lab id or uuid that cannot name an entry has none."""
    name = _entry(lab_id, node_uuid)
    if name:
        secret_vault.delete_secret(name, _base_dir())


def has_login(lab_id: str, node_uuid: str) -> dict[str, bool]:
    """Which sign-in fields are saved for one node — never their values."""
    stored = _read(secret_name(lab_id, node_uuid))
    return {field: field in stored for field in FIELDS}
