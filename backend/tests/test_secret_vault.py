# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the account-bound encrypted secret vault (#507)."""

from __future__ import annotations

import json
import os
import stat

import pytest

from app.services import secret_vault


def test_secret_vault_roundtrip_and_strict_permissions(tmp_path):
    secret_value = "sk-ant-api03-super-secret-token-9876543210"
    secret_vault.set_secret("lab_assistant_api_key", secret_value, tmp_path)

    secrets_dir = tmp_path / "secrets"
    key_file = secrets_dir / "vault.key"
    data_file = secrets_dir / "vault.enc"

    assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(data_file.stat().st_mode) == 0o600

    # Plaintext secret must never appear on disk.
    raw_enc = data_file.read_text(encoding="utf-8")
    assert secret_value not in raw_enc
    assert "super-secret" not in raw_enc

    assert secret_vault.get_secret("lab_assistant_api_key", tmp_path) == secret_value
    assert secret_vault.has_secret("lab_assistant_api_key", tmp_path) is True

    # Multiple keys coexist cleanly and deletion works.
    secret_vault.set_secret("other_secret", "another-value", tmp_path)
    assert secret_vault.get_secret("lab_assistant_api_key", tmp_path) == secret_value
    assert secret_vault.get_secret("other_secret", tmp_path) == "another-value"

    assert secret_vault.delete_secret("lab_assistant_api_key", tmp_path) is True
    assert secret_vault.get_secret("lab_assistant_api_key", tmp_path) is None
    assert secret_vault.get_secret("other_secret", tmp_path) == "another-value"
    assert secret_vault.delete_secret("lab_assistant_api_key", tmp_path) is False


def test_secret_vault_rejects_different_account_binding(tmp_path, monkeypatch):
    secret_vault.set_secret("lab_assistant_api_key", "sk-or-v1-account-bound", tmp_path)

    # Simulate another OS user attempting to decrypt the same vault.key + vault.enc.
    monkeypatch.setattr(
        secret_vault,
        "_account_identity",
        lambda: (99999, "other-user", "nova-ve-secret-vault:v1:uid=99999:user=other-user"),
    )
    with pytest.raises(secret_vault.SecretVaultError, match="account-binding"):
        secret_vault._read_all_unlocked(tmp_path)

    # Public get_secret fails closed (returns None, never plaintext).
    assert secret_vault.get_secret("lab_assistant_api_key", tmp_path) is None


def test_secret_vault_rejects_tampered_ciphertext(tmp_path):
    secret_vault.set_secret("lab_assistant_api_key", "sk-tamper-test-key", tmp_path)
    data_file = tmp_path / "secrets" / "vault.enc"
    envelope = json.loads(data_file.read_text(encoding="utf-8"))
    envelope["ct"] = "AAAA" + envelope["ct"][4:]
    data_file.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(secret_vault.SecretVaultError, match="integrity"):
        secret_vault._read_all_unlocked(tmp_path)


def test_secret_vault_tightens_permissive_modes_on_read(tmp_path):
    secret_vault.set_secret("lab_assistant_api_key", "sk-mode-test", tmp_path)
    data_file = tmp_path / "secrets" / "vault.enc"
    os.chmod(data_file, 0o644)

    status_before = secret_vault.vault_status(tmp_path)
    assert status_before["permissions_ok"] is False

    assert secret_vault.get_secret("lab_assistant_api_key", tmp_path) == "sk-mode-test"
    assert stat.S_IMODE(data_file.stat().st_mode) == 0o600
    assert secret_vault.vault_status(tmp_path)["permissions_ok"] is True


def test_secret_hint_masks_value():
    assert secret_vault.secret_hint("") == ""
    assert secret_vault.secret_hint("short") == "••••"
    assert secret_vault.secret_hint("sk-ant-1234567890abcd") == "sk-a…abcd"
