# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Account-bound encrypted secret vault (#507).

Stores sensitive operational credentials (such as AI provider API keys)
encrypted at rest under ``BASE_DATA_DIR/secrets/``:

* Directory mode is ``0o700`` and key/ciphertext files are ``0o600``, owned by
  the backend service account (``nova-ve`` on production hosts) so no other
  non-root host user can traverse or read them.
* Encryption uses AES-256-CBC + HMAC-SHA256 (Encrypt-then-MAC) via OpenSSL
  with keys passed through a private child-process environment variable (never
  command-line arguments).
* Per-purpose encryption and MAC subkeys are derived via RFC 5869 HKDF-SHA256
  from a dedicated random 256-bit vault key AND the running OS account identity
  (``uid`` + username), binding ciphertext to the service account.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import pwd
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
from pathlib import Path

from app.config import get_settings

logger = logging.getLogger("nova-ve.secret_vault")

_VAULT_VERSION = 1
_VAULT_ALGORITHM = "aes-256-cbc-hmac-sha256"
_SECRETS_DIR_NAME = "secrets"
_KEY_FILE_NAME = "vault.key"
_DATA_FILE_NAME = "vault.enc"
_ENV_KEY_VAR = "NOVA_VE_VAULT_ENC_KEY"
_LOCK = threading.Lock()


class SecretVaultError(RuntimeError):
    """Raised when the encrypted secret vault cannot be read or written."""


def _account_identity() -> tuple[int, str, str]:
    """Return ``(uid, username, binding_context)`` for the running process."""
    uid = os.getuid()
    try:
        username = pwd.getpwuid(uid).pw_name
    except KeyError:
        username = f"uid-{uid}"
    context = f"nova-ve-secret-vault:v{_VAULT_VERSION}:uid={uid}:user={username}"
    return uid, username, context


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256 key derivation (standard library only)."""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    block = b""
    counter = 1
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(block)
        counter += 1
    return bytes(okm[:length])


def _derive_subkeys(master_key: bytes, context: str) -> tuple[bytes, bytes]:
    salt = context.encode("utf-8")
    enc_key = _hkdf_sha256(master_key, salt, b"nova-ve:vault:enc:v1", 32)
    mac_key = _hkdf_sha256(master_key, salt, b"nova-ve:vault:mac:v1", 32)
    return enc_key, mac_key


def _secrets_dir(base_dir: Path | None = None) -> Path:
    root = base_dir if base_dir is not None else get_settings().BASE_DATA_DIR
    return Path(root) / _SECRETS_DIR_NAME


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        os.chmod(path, 0o700)


def _tighten_file_mode(path: Path) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            logger.warning("Tightening overly permissive mode %o on %s to 0600", mode, path.name)
            os.chmod(path, 0o600)
    except OSError:
        pass


def _write_private_atomic(path: Path, data: bytes) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_or_create_master_key(secrets_dir: Path, *, create: bool) -> bytes | None:
    key_path = secrets_dir / _KEY_FILE_NAME
    if key_path.exists():
        _tighten_file_mode(key_path)
        raw = key_path.read_text(encoding="ascii").strip()
        try:
            key = bytes.fromhex(raw)
        except ValueError as exc:
            raise SecretVaultError("Vault key file is malformed.") from exc
        if len(key) != 32:
            raise SecretVaultError("Vault key file has invalid length.")
        return key
    if not create:
        return None
    key = secrets.token_bytes(32)
    _write_private_atomic(key_path, key.hex().encode("ascii"))
    return key


def _openssl_binary() -> str:
    binary = shutil.which("openssl")
    if not binary:
        raise SecretVaultError("OpenSSL binary is required for encrypted secret storage.")
    return binary


def _openssl_env(enc_key: bytes) -> dict[str, str]:
    # Pass key via child-process environment, never in argv.
    env = {k: v for k, v in os.environ.items() if k != _ENV_KEY_VAR}
    env[_ENV_KEY_VAR] = enc_key.hex()
    return env


def _encrypt_payload(plaintext: bytes, master_key: bytes, context: str) -> bytes:
    enc_key, mac_key = _derive_subkeys(master_key, context)
    result = subprocess.run(
        [
            _openssl_binary(),
            "enc",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "10000",
            "-salt",
            "-pass",
            f"env:{_ENV_KEY_VAR}",
        ],
        input=plaintext,
        capture_output=True,
        check=False,
        env=_openssl_env(enc_key),
    )
    if result.returncode != 0:
        raise SecretVaultError("Failed to encrypt secret vault payload.")

    ct_b64 = base64.b64encode(result.stdout).decode("ascii")
    uid_hash = hashlib.sha256(context.encode("utf-8")).hexdigest()[:16]
    mac_input = f"v{_VAULT_VERSION}:{_VAULT_ALGORITHM}:{uid_hash}:{ct_b64}".encode("ascii")
    mac_hex = hmac.new(mac_key, mac_input, hashlib.sha256).hexdigest()

    envelope = {
        "v": _VAULT_VERSION,
        "alg": _VAULT_ALGORITHM,
        "uid_hash": uid_hash,
        "ct": ct_b64,
        "mac": mac_hex,
    }
    return (json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _decrypt_payload(raw_envelope: bytes, master_key: bytes, context: str) -> bytes:
    try:
        envelope = json.loads(raw_envelope.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecretVaultError("Encrypted secret vault is corrupted.") from exc
    if (
        not isinstance(envelope, dict)
        or envelope.get("v") != _VAULT_VERSION
        or envelope.get("alg") != _VAULT_ALGORITHM
    ):
        raise SecretVaultError("Unsupported secret vault format.")

    ct_b64 = envelope.get("ct")
    mac_hex = envelope.get("mac")
    uid_hash = envelope.get("uid_hash")
    if not isinstance(ct_b64, str) or not isinstance(mac_hex, str) or not isinstance(uid_hash, str):
        raise SecretVaultError("Secret vault envelope is incomplete.")

    expected_uid_hash = hashlib.sha256(context.encode("utf-8")).hexdigest()[:16]
    enc_key, mac_key = _derive_subkeys(master_key, context)
    mac_input = f"v{_VAULT_VERSION}:{_VAULT_ALGORITHM}:{uid_hash}:{ct_b64}".encode("ascii")
    expected_mac = hmac.new(mac_key, mac_input, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(uid_hash, expected_uid_hash) or not hmac.compare_digest(mac_hex, expected_mac):
        raise SecretVaultError("Secret vault integrity or account-binding verification failed.")

    try:
        ciphertext = base64.b64decode(ct_b64.encode("ascii"), validate=True)
    except ValueError as exc:
        raise SecretVaultError("Secret vault ciphertext is malformed.") from exc

    result = subprocess.run(
        [
            _openssl_binary(),
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "10000",
            "-pass",
            f"env:{_ENV_KEY_VAR}",
        ],
        input=ciphertext,
        capture_output=True,
        check=False,
        env=_openssl_env(enc_key),
    )
    if result.returncode != 0:
        raise SecretVaultError("Failed to decrypt secret vault payload.")
    return result.stdout


def _read_all_unlocked(base_dir: Path | None = None) -> dict[str, str]:
    sdir = _secrets_dir(base_dir)
    data_path = sdir / _DATA_FILE_NAME
    if not data_path.exists():
        return {}
    _tighten_file_mode(data_path)
    master_key = _load_or_create_master_key(sdir, create=False)
    if master_key is None:
        raise SecretVaultError("Vault key file is missing; stored secrets cannot be decrypted.")
    _, _, context = _account_identity()
    plaintext = _decrypt_payload(data_path.read_bytes(), master_key, context)
    try:
        parsed = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecretVaultError("Decrypted secret vault payload is not valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise SecretVaultError("Decrypted secret vault payload must be a JSON object.")
    return {str(k): str(v) for k, v in parsed.items() if isinstance(k, str) and isinstance(v, str)}


def _write_all_unlocked(secrets_map: dict[str, str], base_dir: Path | None = None) -> None:
    sdir = _secrets_dir(base_dir)
    _ensure_private_dir(sdir)
    master_key = _load_or_create_master_key(sdir, create=True)
    assert master_key is not None
    _, _, context = _account_identity()
    plaintext = json.dumps(secrets_map, sort_keys=True, separators=(",", ":")).encode("utf-8")
    encrypted = _encrypt_payload(plaintext, master_key, context)
    _write_private_atomic(sdir / _DATA_FILE_NAME, encrypted)


def get_secret(name: str, base_dir: Path | None = None) -> str | None:
    """Return a decrypted secret value or ``None`` if not stored."""
    with _LOCK:
        try:
            secrets_map = _read_all_unlocked(base_dir)
        except SecretVaultError as exc:
            logger.error("Unable to read secret %r from vault: %s", name, exc)
            return None
        value = secrets_map.get(name)
        return value if value else None


def has_secret(name: str, base_dir: Path | None = None) -> bool:
    return get_secret(name, base_dir) is not None


def set_secret(name: str, value: str, base_dir: Path | None = None) -> None:
    """Encrypt and persist a secret in the account-bound vault."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError("Secret value cannot be empty.")
    with _LOCK:
        sdir = _secrets_dir(base_dir)
        data_path = sdir / _DATA_FILE_NAME
        current = _read_all_unlocked(base_dir) if data_path.exists() else {}
        current[name] = cleaned
        _write_all_unlocked(current, base_dir)


def delete_secret(name: str, base_dir: Path | None = None) -> bool:
    """Remove a secret from the vault. Returns True if it existed."""
    with _LOCK:
        sdir = _secrets_dir(base_dir)
        data_path = sdir / _DATA_FILE_NAME
        if not data_path.exists():
            return False
        current = _read_all_unlocked(base_dir)
        if name not in current:
            return False
        del current[name]
        _write_all_unlocked(current, base_dir)
        return True


def secret_hint(value: str | None) -> str:
    """Return a non-sensitive masked preview of a secret for UI display."""
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) < 12:
        return "••••"
    return f"{cleaned[:4]}…{cleaned[-4:]}"


def vault_status(base_dir: Path | None = None) -> dict[str, object]:
    """Non-sensitive status of the encrypted vault for System → Settings."""
    uid, username, _ = _account_identity()
    sdir = _secrets_dir(base_dir)
    key_path = sdir / _KEY_FILE_NAME
    data_path = sdir / _DATA_FILE_NAME

    permissions_ok = True
    for candidate in (sdir, key_path, data_path):
        if candidate.exists():
            try:
                if stat.S_IMODE(candidate.stat().st_mode) & 0o077:
                    permissions_ok = False
            except OSError:
                permissions_ok = False

    return {
        "encrypted": True,
        "algorithm": _VAULT_ALGORITHM,
        "account": username,
        "uid": uid,
        "vault_initialized": key_path.exists() and data_path.exists(),
        "permissions_ok": permissions_ok,
    }
