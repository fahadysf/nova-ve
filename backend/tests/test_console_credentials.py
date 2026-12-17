# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console credentials that Guacamole signs in with, saved in the secret vault."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.config import get_settings
from app.routers import labs
from app.schemas.node import NodeCreate, NodeUpdate
from app.services import console_logins
from app.services.guacamole_db_service import (
    GuacamoleDatabaseError,
    GuacamoleDatabaseService,
    forget_passwords_later,
)
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService


@pytest.fixture()
def vault(monkeypatch, tmp_path):
    monkeypatch.setenv("BASE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "app.services.node_runtime_service.get_settings",
        lambda: SimpleNamespace(TMP_DIR=tmp_path, DOCKER_HOST="unix:///var/run/docker.sock"),
    )
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


LAB_ID = "lab-1"
NODE_UUID = "6e1adec4-1c8b-4f0b-9d3a-4b2b6c0d8e01"


def _lab(**extras) -> dict:
    return {
        "id": LAB_ID,
        "nodes": {
            "1": {"id": 1, "type": "docker", "image": "example/desktop:latest", "uuid": NODE_UUID, "extras": extras}
        },
    }


def test_telnet_console_is_signed_in_with_the_saved_console_sign_in(vault):
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1", enable_secret="en-1")

    sign_in = NodeRuntimeService().console_login(_lab(), 1, "telnet")

    assert sign_in == ({"username": "ops", "password": "pw-1"}, {})


def test_vnc_console_carries_its_saved_password(vault):
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="vnc-1", rdp_password="rdp-1")

    sign_in = NodeRuntimeService().console_login(_lab(), 1, "vnc")

    assert sign_in == ({"password": "vnc-1"}, {})


def test_rdp_console_uses_the_saved_password_with_the_configured_login(vault):
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, rdp_password="rdp-1")
    lab = _lab(rdp_username="admin", rdp_domain="LAB", rdp_security="nla", rdp_ignore_cert="false")

    sign_in = NodeRuntimeService().console_login(lab, 1, "rdp")

    assert sign_in == (
        {"username": "admin", "password": "rdp-1", "domain": "LAB"},
        {"security": "nla", "ignore-cert": "false"},
    )


def test_rdp_console_without_a_saved_password_keeps_the_platform_login(vault, monkeypatch):
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "platform_rdp_password", lambda data, node_id: "container-pw")

    sign_in = service.console_login(_lab(), 1, "rdp")

    assert sign_in == (
        {"username": "lab", "password": "container-pw"},
        {"security": "any", "ignore-cert": "true"},
    )


def test_console_without_saved_credentials_opens_without_a_sign_in(vault):
    assert NodeRuntimeService().console_login(_lab(), 1, "telnet") == ({}, {})


LAB_FILE = "lab-1.json"
ADMIN = SimpleNamespace(username="admin", role="admin")


def _docker_lab() -> dict:
    return {
        "schema": 2,
        "id": LAB_ID,
        "meta": {"name": "credentials"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1, "name": "desktop", "type": "docker", "template": "docker",
                "image": "example/desktop:latest", "console": "rdp", "cpu": 1, "ram": 512,
                "ethernet": 1, "interfaces": [], "uuid": NODE_UUID, "extras": {},
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }


@pytest.fixture()
def lab(vault, monkeypatch, tmp_path):
    for name in ("labs", "images", "tmp", "templates"):
        (tmp_path / name).mkdir()
    settings = SimpleNamespace(
        LABS_DIR=tmp_path / "labs", IMAGES_DIR=tmp_path / "images", TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates", DOCKER_HOST="unix:///var/run/docker.sock",
    )
    for module in ("lab_service", "folder_service", "node_runtime_service", "template_service"):
        monkeypatch.setattr(f"app.services.{module}.get_settings", lambda: settings)
    (settings.LABS_DIR / LAB_FILE).write_text(json.dumps(_docker_lab()))
    return settings


def _saved_extras() -> dict:
    return LabService.read_lab_json_static(LAB_FILE)["nodes"]["1"]["extras"]


@pytest.mark.asyncio
async def test_node_edit_saves_console_passwords_to_the_vault_and_flags_them_in_the_lab_file(lab):
    response = await labs.update_node(
        LAB_FILE,
        1,
        NodeUpdate(extras={"rdp_username": "admin", "rdp_password": "rdp-1", "vnc_password": "vnc-1"}),
        current_user=ADMIN,
    )

    assert response["code"] == 200
    assert console_logins.get_login(LAB_ID, NODE_UUID) == {"rdp_password": "rdp-1", "vnc_password": "vnc-1"}
    assert _saved_extras() == {"rdp_username": "admin", "has_rdp_password": True, "has_vnc_password": True}
    assert response["data"]["extras"] == _saved_extras()


@pytest.mark.asyncio
async def test_node_edit_clears_a_console_password(lab):
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="vnc-1", rdp_password="rdp-1")

    response = await labs.update_node(
        LAB_FILE, 1, NodeUpdate(extras={"clear_vnc_password": True}), current_user=ADMIN
    )

    assert response["code"] == 200
    assert console_logins.get_login(LAB_ID, NODE_UUID) == {"rdp_password": "rdp-1"}
    assert _saved_extras() == {"has_rdp_password": True}


@pytest.mark.asyncio
async def test_a_resubmitted_empty_password_stays_saved_and_the_flag_follows_the_vault(lab):
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, rdp_password="rdp-1")

    response = await labs.update_node(
        LAB_FILE, 1, NodeUpdate(extras={"rdp_password": "", "has_rdp_password": False}), current_user=ADMIN
    )

    assert response["code"] == 200
    assert console_logins.get_login(LAB_ID, NODE_UUID) == {"rdp_password": "rdp-1"}
    assert _saved_extras() == {"has_rdp_password": True}


@pytest.mark.asyncio
async def test_invalid_console_password_leaves_the_vault_and_the_lab_file_untouched(lab):
    before = LabService.read_lab_json_static(LAB_FILE)

    response = await labs.update_node(
        LAB_FILE, 1, NodeUpdate(name="renamed", extras={"vnc_password": "two\nlines"}), current_user=ADMIN
    )

    assert response["code"] == 422
    assert console_logins.get_login(LAB_ID, NODE_UUID) is None
    assert LabService.read_lab_json_static(LAB_FILE) == before


@pytest.mark.asyncio
async def test_api_token_cannot_change_console_passwords(lab, monkeypatch):
    monkeypatch.setattr("app.request_context.current_credential", lambda: "nova_ve_pat")

    response = await labs.update_node(
        LAB_FILE, 1, NodeUpdate(extras={"vnc_password": "vnc-1"}), current_user=ADMIN
    )

    assert (response["code"], response["reason"]) == (403, "session_required")
    assert console_logins.get_login(LAB_ID, NODE_UUID) is None


def test_node_creation_refuses_console_passwords():
    with pytest.raises(ValidationError, match="Console passwords are saved by editing the node"):
        NodeCreate(
            name="desktop", type="docker", template="docker", image="example/desktop:latest",
            extras={"vnc_password": "vnc-1"},
        )


@pytest.mark.parametrize(
    ("extras", "normalized"),
    [
        ({"rdp_security": " TLS "}, {"rdp_security": "tls"}),
        ({"rdp_ignore_cert": True}, {"rdp_ignore_cert": "true"}),
        ({"rdp_ignore_cert": "FALSE"}, {"rdp_ignore_cert": "false"}),
        ({"rdp_security": None}, {"rdp_security": None}),
    ],
)
def test_rdp_options_are_normalized(extras, normalized):
    assert NodeUpdate(extras=extras).extras == normalized


def _schedule_recorder(monkeypatch) -> list:
    """Stub what ``labs._lifecycle`` touches and record every password forget it schedules."""
    scheduled = []
    monkeypatch.setattr(labs, "forget_passwords_later", lambda lab_id, node_ids: scheduled.append((lab_id, list(node_ids))))
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())
    monkeypatch.setattr(labs.cluster_service, "is_starting", lambda lab_id, node_id: False)
    monkeypatch.setattr(labs.cluster_registry, "remote", lambda lab_id, node_id: None)

    async def run_mutation(operation, data, node_id):
        return operation(), False

    monkeypatch.setattr(labs, "run_mutation", run_mutation)
    return scheduled


@pytest.mark.asyncio
async def test_stopped_wiped_or_deleted_node_loses_its_guacamole_passwords_once(monkeypatch):
    scheduled = _schedule_recorder(monkeypatch)

    await labs._lifecycle(lambda: None, {"id": LAB_ID}, 7, None)

    assert scheduled == [(LAB_ID, [7])]


@pytest.mark.asyncio
async def test_a_refused_stop_keeps_the_guacamole_passwords(monkeypatch):
    scheduled = _schedule_recorder(monkeypatch)

    def refused():
        raise NodeRuntimeError("still running")

    with pytest.raises(NodeRuntimeError):
        await labs._lifecycle(refused, {"id": LAB_ID}, 7, None)

    assert scheduled == []


async def _settle_background_tasks() -> None:
    """Let the tasks the code under test scheduled run to completion."""
    await asyncio.gather(*[task for task in asyncio.all_tasks() if task is not asyncio.current_task()], return_exceptions=True)


@pytest.mark.asyncio
async def test_guacamole_password_forget_runs_in_the_background(monkeypatch):
    cleared = []

    async def forget(self, lab_id, node_ids):
        cleared.append((lab_id, node_ids))

    monkeypatch.setattr(GuacamoleDatabaseService, "forget_node_passwords", forget)
    monkeypatch.setattr(
        "app.services.guacamole_db_service.get_settings",
        lambda: SimpleNamespace(GUACAMOLE_DATABASE_URL="postgresql://configured"),
    )

    forget_passwords_later(LAB_ID, [3, 4])

    assert cleared == []
    await _settle_background_tasks()
    assert cleared == [(LAB_ID, [3, 4])]


@pytest.mark.asyncio
async def test_guacamole_password_forget_needs_database_auth(monkeypatch):
    forget = AsyncMock()
    monkeypatch.setattr(GuacamoleDatabaseService, "forget_node_passwords", forget)
    monkeypatch.setattr(
        "app.services.guacamole_db_service.get_settings",
        lambda: SimpleNamespace(GUACAMOLE_DATABASE_URL=""),
    )

    forget_passwords_later(LAB_ID, [3])
    await _settle_background_tasks()

    forget.assert_not_called()


@pytest.mark.asyncio
async def test_unreachable_guacamole_database_is_logged(monkeypatch, caplog):
    async def forget(self, lab_id, node_ids):
        raise GuacamoleDatabaseError("guacdb is down")

    monkeypatch.setattr(GuacamoleDatabaseService, "forget_node_passwords", forget)
    monkeypatch.setattr(
        "app.services.guacamole_db_service.get_settings",
        lambda: SimpleNamespace(GUACAMOLE_DATABASE_URL="postgresql://configured"),
    )
    with caplog.at_level(logging.WARNING, logger="nova-ve.guacamole"):
        forget_passwords_later(LAB_ID, [3])
        await _settle_background_tasks()

    assert "guacdb is down" in caplog.text


@pytest.mark.asyncio
async def test_guacamole_password_forget_targets_the_node_consoles_with_a_bounded_timeout(monkeypatch):
    connects, statements = [], []

    class FakeConn:
        async def execute(self, sql, *args):
            statements.append((sql, args))

        async def close(self):
            return None

    async def fake_connect(dsn, **options):
        connects.append(options)
        return FakeConn()

    monkeypatch.setattr("app.services.guacamole_db_service.asyncpg.connect", fake_connect)
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.database_url = "postgresql://guac:pw@127.0.0.1:5432/guacdb"
    user = SimpleNamespace(username="admin")

    await service.forget_node_passwords("lab_100%", [7])

    assert connects == [{"ssl": False, "timeout": 5}]
    ((sql, (prefixes,)),) = statements
    assert "starts_with(c.connection_name, prefix)" in sql
    assert prefixes == ["lab_100%-7-"]
    assert service._connection_name(user, "lab_100%:7:second:vnc", "vnc").startswith("lab_100%-7-")


@pytest.mark.asyncio
async def test_deleting_a_node_forgets_its_console_credentials(lab, monkeypatch):
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1")
    monkeypatch.setattr(labs, "_remove_runtime", AsyncMock(return_value=None))
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())

    @asynccontextmanager
    async def no_reservation(*_args):
        yield

    monkeypatch.setattr(labs.cluster_service, "exclusive", no_reservation)

    response = await labs.delete_node(LAB_FILE, 1, current_user=ADMIN, db=None, if_match=None)

    assert response["code"] == 200
    assert console_logins.get_login(LAB_ID, NODE_UUID) is None


def test_forgetting_nodes_drops_the_console_credentials_of_each(vault):
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1")
    console_logins.set_login(LAB_ID, "other-node", username="ops", password="pw-2")

    labs._forget_console_credentials(LAB_ID, [{"uuid": NODE_UUID}, {"uuid": None}])

    assert console_logins.get_login(LAB_ID, NODE_UUID) is None
    assert console_logins.get_login(LAB_ID, "other-node") == {"username": "ops", "password": "pw-2"}


@pytest.mark.parametrize("extras", [{"rdp_security": "ntlm"}, {"rdp_security": 3}, {"rdp_ignore_cert": "maybe"}])
def test_unknown_rdp_options_are_refused(extras):
    with pytest.raises(ValidationError):
        NodeUpdate(extras=extras)
