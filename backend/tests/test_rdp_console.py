# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.routers import labs
from app.services.guacamole_db_service import GuacamoleDatabaseService
from app.services.html5_service import Html5SessionService
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService


@pytest.mark.parametrize("password", [None, "container-session-password"])
def test_rdp_display_update_is_configured_for_both_guacamole_auth_modes(password):
    database = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    html5_params = Html5SessionService._connection_parameters("target", 3389, "rdp", password)
    database_params = database._connection_parameters(
        host="target", port=3389, protocol="rdp", rdp_password=password,
    )
    assert html5_params == database_params == {
        "hostname": "target", "port": "3389", "ignore-cert": "true",
        "security": "any", "resize-method": "display-update",
        **({"username": "lab", "password": password} if password else {}),
    }
    assert "resize-method" not in Html5SessionService._connection_parameters("target", 5900, "vnc")


@pytest.mark.parametrize("image", [
    "nova-ve/browser:latest", "nova-ve-lab/nova-ve_desktop:latest",
    "ghcr.io/fahadysf/nova-ve-desktop@sha256:digest",
])
def test_platform_desktop_login_comes_from_running_container(monkeypatch, tmp_path, image):
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: SimpleNamespace(
        TMP_DIR=tmp_path, DOCKER_HOST="unix:///var/run/docker.sock",
    ))
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_runtime_record", lambda *_: {"container_id": "desktop-container"})
    monkeypatch.setattr(service, "_resolve_binary", lambda _: "docker")
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="session-password\n"))
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", run)
    data = {"id": "lab-id", "nodes": {"1": {"type": "docker", "image": image}}}

    assert service.platform_rdp_password(data, 1) == "session-password"
    assert run.call_args.args[0][-6:] == [
        "exec", "--user", "0", "desktop-container", "cat", "/run/nova-ve/rdp-password",
    ]

    run.return_value = SimpleNamespace(returncode=1, stdout="sensitive output")
    with pytest.raises(NodeRuntimeError, match="login is unavailable") as caught:
        service.platform_rdp_password(data, 1)
    assert "sensitive output" not in str(caught.value)


def test_custom_rdp_images_keep_their_own_authentication(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: SimpleNamespace(TMP_DIR=tmp_path))
    service = NodeRuntimeService()
    get_runtime = Mock()
    monkeypatch.setattr(service, "_runtime_record", get_runtime)
    data = {"nodes": {"1": {"type": "docker", "image": "example.com/nova-ve/desktop:latest"}}}

    assert service.platform_rdp_password(data, 1) is None
    get_runtime.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("database_url", ["", "postgresql://configured"])
async def test_secondary_rdp_launcher_passes_password_only_to_guacamole(monkeypatch, database_url):
    data = {"id": "lab-id"}
    endpoint = {"name": "desktop-second", "console": "rdp", "host": "target", "port": 3389}
    runtime = SimpleNamespace(
        console_info=Mock(return_value=endpoint),
        platform_rdp_password=Mock(return_value="session-password"),
    )
    monkeypatch.setattr(labs, "_scoped_lab_path", lambda *_args, **_kwargs: "sample.json")
    monkeypatch.setattr(labs, "_read_lab_data", lambda _: data)
    monkeypatch.setattr(labs, "get_settings", lambda: SimpleNamespace(GUACAMOLE_DATABASE_URL=database_url))
    monkeypatch.setattr(labs, "NodeRuntimeService", lambda: runtime)
    url = "/html5/#/client/test?token=test-token"

    async def create_console_url(_user, **kwargs):
        assert kwargs["rdp_password"] == "session-password"
        assert kwargs["protocol"] == "rdp"
        return url

    async def record_console_open(**kwargs):
        assert "session-password" not in str(kwargs)

    service = "GuacamoleDatabaseService" if database_url else "Html5SessionService"
    monkeypatch.setattr(labs, service, lambda: SimpleNamespace(create_console_url=create_console_url))
    monkeypatch.setattr(labs.audit_service, "record_console_open", record_console_open)
    response = await labs.node_html5(
        "sample.json", 1, console="second", current_user=SimpleNamespace(username="admin", html5=True),
    )

    runtime.console_info.assert_called_once_with(data, 1, mode="second")
    runtime.platform_rdp_password.assert_called_once_with(data, 1)
    assert response.status_code == 307
    assert response.headers["location"] == url


def test_guacamole_params_by_protocol_remove_vnc_ssh_disable_auth():
    from app.services.html5_service import build_guacamole_connection_parameters

    vnc = build_guacamole_connection_parameters(
        "127.0.0.1", 25001, "vnc", credentials={"username": "admin", "password": "secret"}
    )
    assert vnc["password"] == "secret"
    assert vnc["username"] == "admin"
    assert "disable-auth" not in vnc

    ssh = build_guacamole_connection_parameters(
        "127.0.0.1", 20001, "ssh",
        credentials={"username": "root", "password": "nova"},
        font_name="JetBrains Mono", font_size=14,
    )
    assert ssh["username"] == "root"
    assert ssh["password"] == "nova"
    assert ssh["font-name"] == "JetBrains Mono"
    assert ssh["font-size"] == "14"
    assert "disable-auth" not in ssh

    rdp = build_guacamole_connection_parameters(
        "127.0.0.1", 35001, "rdp",
        credentials={"username": "Administrator", "password": "P@ss", "domain": "CORP"},
        rdp_options={"security": "nla", "ignore-cert": "false"},
    )
    assert rdp["security"] == "nla"
    assert rdp["ignore-cert"] == "false"
    assert rdp["domain"] == "CORP"
    assert rdp["username"] == "Administrator"
    assert rdp["password"] == "P@ss"
    assert rdp["resize-method"] == "display-update"

    telnet = build_guacamole_connection_parameters(
        "127.0.0.1", 15001, "telnet",
        credentials={"username": "admin", "password": "pw"},
        font_name="Roboto Mono", font_size=10,
    )
    assert telnet["disable-auth"] == "true"
    assert telnet["username"] == "admin"
    assert telnet["password"] == "pw"
    assert telnet["font-name"] == "Roboto Mono"
    assert telnet["font-size"] == "10"


def test_db_and_html5_params_match_for_vnc_ssh_rdp_telnet(monkeypatch):
    monkeypatch.setattr(
        "app.services.html5_service.get_settings",
        lambda: SimpleNamespace(GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono", GUACAMOLE_TERMINAL_FONT_SIZE=10),
    )
    database = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    database.settings = SimpleNamespace(GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono", GUACAMOLE_TERMINAL_FONT_SIZE=10)

    for proto in ("vnc", "ssh", "rdp"):
        creds = {"username": "u", "password": "p"}
        assert Html5SessionService._connection_parameters("target", 2222, proto, credentials=creds) == database._connection_parameters(
            host="target", port=2222, protocol=proto, credentials=creds,
        )
    telnet_html5 = Html5SessionService._connection_parameters("target", 2222, "telnet", credentials={"username": "u", "password": "p"})
    telnet_db = database._connection_parameters(host="target", port=2222, protocol="telnet", credentials={"username": "u", "password": "p"})
    assert telnet_db == {**telnet_html5, "disable-auth": "true"}


def test_console_credentials_explicit_and_fallbacks(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: SimpleNamespace(
        TMP_DIR=tmp_path, DOCKER_HOST="unix:///var/run/docker.sock",
    ))
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "platform_rdp_password", lambda _data, _nid: "container-pw")

    lab_data = {
        "id": "lab-1",
        "nodes": {
            "1": {
                "id": 1,
                "type": "docker",
                "template": "desktop",
                "image": "nova-ve/desktop:latest",
                "extras": {"rdp_username": "custom", "rdp_password": "explicit-rdp", "rdp_domain": "LAB"},
            },
            "2": {
                "id": 2,
                "type": "docker",
                "template": "desktop",
                "image": "nova-ve/desktop:latest",
                "extras": {},
            },
            "3": {
                "id": 3,
                "type": "docker",
                "template": "mgmt-server",
                "image": "nova-ve/mgmt-server:latest",
                "extras": {"environment": [{"key": "NOVA_VE_MGMT_PASSWORD", "value": "env-pw"}]},
            },
            "4": {
                "id": 4,
                "type": "docker",
                "template": "mgmt-server",
                "image": "nova-ve/mgmt-server:latest",
                "extras": {},
            },
        },
    }

    assert service.console_credentials(lab_data, 1, "rdp") == {
        "username": "custom", "password": "explicit-rdp", "domain": "LAB"
    }
    assert service.console_credentials(lab_data, 2, "rdp") == {
        "username": "lab", "password": "container-pw"
    }
    assert service.console_credentials(lab_data, 3, "ssh") == {
        "username": "root", "password": "env-pw"
    }
    monkeypatch.delenv("NOVA_VE_MGMT_PASSWORD", raising=False)
    assert service.console_credentials(lab_data, 4, "ssh") == {
        "username": "root", "password": "nova"
    }


@pytest.mark.asyncio
async def test_clear_connection_passwords_matches_connection_name_and_escapes_wildcards(monkeypatch):
    executed = []

    class _FakeConn:
        async def execute(self, sql, *args):
            executed.append((sql, args))

        async def close(self):
            return None

    async def fake_connect(_dsn, ssl=False):
        return _FakeConn()

    monkeypatch.setattr("app.services.guacamole_db_service.asyncpg.connect", fake_connect)
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.database_url = "postgresql://guac:pw@127.0.0.1:5432/guacdb"
    service.settings = SimpleNamespace(GUACAMOLE_DATABASE_URL=service.database_url)
    user = SimpleNamespace(username="admin")

    for lab_id in ("lab-1", "lab_100%:part", "x" * 80):
        executed.clear()
        await service.clear_connection_passwords(lab_id, 7)
        assert len(executed) == 1
        sql, args = executed[0]
        assert "ESCAPE '\\'" in sql
        pattern = args[0]
        assert pattern.endswith("%")
        raw_prefix = pattern[:-1].replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")

        primary_name = service._connection_name(user, f"{lab_id}:7:ssh", "ssh")
        second_name = service._connection_name(user, f"{lab_id}:7:second:vnc", "vnc")
        assert primary_name.startswith(raw_prefix)
        assert second_name.startswith(raw_prefix)

    await service.clear_connection_passwords("lab_a%b", 3)
    assert executed[-1][1] == ("lab\\_a\\%b-3-%",)


@pytest.mark.asyncio
async def test_clear_guacamole_connection_passwords_runs_on_active_event_loop(monkeypatch, tmp_path):
    called = []
    fake_settings = SimpleNamespace(
        TMP_DIR=tmp_path,
        GUACAMOLE_DATABASE_URL="postgresql://guac:pw@127.0.0.1:5432/guacdb",
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.guacamole_db_service.get_settings", lambda: fake_settings)

    async def fake_clear(self, lab_id: str, node_id: int) -> None:
        called.append((lab_id, node_id))

    monkeypatch.setattr(GuacamoleDatabaseService, "clear_connection_passwords", fake_clear)
    service = NodeRuntimeService()
    service._clear_guacamole_connection_passwords("lab-async", 9)
    await __import__("asyncio").sleep(0)
    assert called == [("lab-async", 9)]


@pytest.mark.asyncio
async def test_clear_connection_passwords_long_lab_id_isolates_nodes(monkeypatch):
    executed = []

    class _FakeConn:
        async def execute(self, sql, *args):
            executed.append((sql, args))

        async def close(self):
            return None

    async def fake_connect(_dsn, ssl=False):
        return _FakeConn()

    monkeypatch.setattr("app.services.guacamole_db_service.asyncpg.connect", fake_connect)
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.database_url = "postgresql://guac:pw@127.0.0.1:5432/guacdb"
    service.settings = SimpleNamespace(GUACAMOLE_DATABASE_URL=service.database_url)
    user = SimpleNamespace(username="admin")
    long_lab_id = "L" * 80

    await service.clear_connection_passwords(long_lab_id, 1)
    pattern = executed[0][1][0]
    assert pattern.endswith("%")
    raw_prefix = pattern[:-1].replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")

    node1_primary = service._connection_name(user, f"{long_lab_id}:1:ssh", "ssh")
    node1_second = service._connection_name(user, f"{long_lab_id}:1:second:vnc", "vnc")
    node2_primary = service._connection_name(user, f"{long_lab_id}:2:ssh", "ssh")
    assert node1_primary.startswith(raw_prefix)
    assert node1_second.startswith(raw_prefix)
    assert not node2_primary.startswith(raw_prefix)


@pytest.mark.asyncio
async def test_stop_wipe_delete_routes_await_guacamole_password_cleanup(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    labs_dir.mkdir()
    lab_file = labs_dir / "sample.json"
    lab_file.write_text(
        '{"schema": 2, "id": "lab-sync-clear", "meta": {"name": "s"}, '
        '"viewport": {"x": 0, "y": 0, "zoom": 1.0}, '
        '"nodes": {"1": {"id": 1, "name": "R1", "type": "qemu", "interfaces": []}}, '
        '"networks": {}, "links": [], "defaults": {"link_style": "orthogonal"}}'
    )
    fake_settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        TMP_DIR=tmp_path / "tmp",
        GUACAMOLE_DATABASE_URL="postgresql://guac:pw@127.0.0.1:5432/guacdb",
    )
    fake_settings.TMP_DIR.mkdir()
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.guacamole_db_service.get_settings", lambda: fake_settings)
    monkeypatch.setattr(labs, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(NodeRuntimeService, "stop_node", lambda *_a, **_k: None)
    monkeypatch.setattr(NodeRuntimeService, "wipe_node", lambda *_a, **_k: None)

    async def fake_publish(*_a, **_k):
        return None

    async def fake_record(*_a, **_k):
        return None

    monkeypatch.setattr(labs.ws_hub, "publish", fake_publish)
    monkeypatch.setattr(labs.audit_service, "record", fake_record)

    completed: list[tuple[str, int]] = []

    async def fake_clear(self, lab_id: str, node_id: int) -> None:
        await __import__("asyncio").sleep(0)
        completed.append((lab_id, node_id))

    monkeypatch.setattr(GuacamoleDatabaseService, "clear_connection_passwords", fake_clear)
    user = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")

    assert (await labs.stop_node("sample.json", 1, current_user=user))["code"] == 200
    assert completed == [("lab-sync-clear", 1)]

    assert (await labs.wipe_node("sample.json", 1, current_user=user))["code"] == 200
    assert completed == [("lab-sync-clear", 1), ("lab-sync-clear", 1)]

    assert (await labs.delete_node("sample.json", 1, current_user=user))["code"] == 200
    assert completed == [("lab-sync-clear", 1), ("lab-sync-clear", 1), ("lab-sync-clear", 1)]
