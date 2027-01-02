import asyncio
import base64
from contextlib import asynccontextmanager
import copy
import hashlib
import hmac
import json
import os
import secrets
import socket
import struct
import subprocess
import threading
import time
from unittest.mock import AsyncMock
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.routers import labs
from app.services import node_runtime_service as node_runtime_module
from app.services.guacamole_db_service import GuacamoleDatabaseService, _AUTH_TOKEN_CACHE
from app.services.html5_service import Html5SessionService, guacamole_connection_parameters
from app.services.lab_service import LabService
from app.services.node_runtime_service import (
    NodeRuntimeError,
    NodeRuntimeService,
    _merge_qemu_args,
    _parse_qemu_tokens,
)
from tests.conftest import _stub_host_net_for_qemu_start, _unregistered_lab_db


@pytest.fixture(autouse=True)
def reset_runtime_registry():
    NodeRuntimeService.reset_registry()
    NodeRuntimeService.reset_metrics_cache()
    yield
    NodeRuntimeService.reset_registry()
    NodeRuntimeService.reset_metrics_cache()


@pytest.fixture(autouse=True)
def reset_guacamole_token_cache():
    _AUTH_TOKEN_CACHE.clear()
    yield
    _AUTH_TOKEN_CACHE.clear()


@pytest.fixture()
def runtime_settings(tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    labs_dir.mkdir()
    images_dir.mkdir()
    tmp_dir.mkdir()
    return SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
        GUACAMOLE_DATABASE_URL="",
        GUACAMOLE_DATA_SOURCE="postgresql",
        SECRET_KEY="unit-test-secret-key",
        GUACAMOLE_INTERNAL_URL="http://127.0.0.1:8081/html5/",
        GUACAMOLE_JSON_SECRET_KEY="4c0b569e4c96df157eee1b65dd0e4d41",
        GUACAMOLE_PUBLIC_PATH="/html5/",
        GUACAMOLE_TARGET_HOST="host.docker.internal",
        GUACAMOLE_JSON_EXPIRE_SECONDS=300,
        GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
    )


@pytest.fixture()
def sample_lab(runtime_settings):
    lab_path = runtime_settings.LABS_DIR / "sample.json"
    lab_data = {
        "schema": 2,
        "id": "lab-123",
        "meta": {"name": "sample"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "router-1",
                "type": "qemu",
                "image": "router-image",
                "console": "telnet",
                "cpu": 2,
                "ram": 1024,
                "ethernet": 2,
                "firstmac": "50:00:00:01:00:00",
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    lab_path.write_text(json.dumps(lab_data))

    image_dir = runtime_settings.IMAGES_DIR / "qemu" / "router-image"
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").write_text("base-image")
    return lab_data


@pytest.fixture()
def patched_settings(monkeypatch, runtime_settings):
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: runtime_settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: runtime_settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: runtime_settings)
    return runtime_settings


def test_planned_mac_persists_in_the_matching_nested_lab(patched_settings):
    labs_dir = patched_settings.LABS_DIR
    target = labs_dir / "team" / "nested" / "same.json"
    sibling = labs_dir / "team" / "same.json"
    root = labs_dir / "same.json"
    target.parent.mkdir(parents=True)

    def document(lab_id):
        return {
            "schema": 2,
            "id": lab_id,
            "meta": {"revision": 7},
            "nodes": {"1": {"interfaces": [{"index": 0, "planned_mac": None}]}},
            "networks": {},
            "links": [],
        }

    for path, lab_id in ((root, "root-lab"), (sibling, "sibling-lab"), (target, "target-lab")):
        path.write_text(json.dumps(document(lab_id)))
    root_bytes, sibling_bytes = root.read_bytes(), sibling.read_bytes()

    NodeRuntimeService()._persist_planned_mac_to_lab_json("target-lab", 1, 0, "02:00:00:00:00:01")

    saved = LabService.read_lab_json_static("team/nested/same.json")
    assert saved["nodes"]["1"]["interfaces"][0]["planned_mac"] == "02:00:00:00:00:01"
    assert saved["meta"]["revision"] == 7
    assert (root.read_bytes(), sibling.read_bytes()) == (root_bytes, sibling_bytes)


_BAD_RECORD_MARKER = b"invalid-runtime-record-marker"


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(b'{"detail":"' + _BAD_RECORD_MARKER + b'"}', id="missing-identity"),
        pytest.param(b'{"lab_id":"","node_id":1}', id="empty-lab-id"),
        pytest.param(b'{"lab_id":"test-lab","node_id":true}', id="boolean-node-id"),
        pytest.param(b'{"lab_id":"test-lab","node_id":1}', id="mismatched-filename"),
        pytest.param(b'["' + _BAD_RECORD_MARKER + b'"]', id="non-dict"),
        pytest.param(b'{"detail":"' + _BAD_RECORD_MARKER, id="invalid-json"),
        pytest.param(b"\xff" + _BAD_RECORD_MARKER, id="invalid-utf8"),
    ],
)
def test_malformed_runtime_records_do_not_block_eager_or_lazy_reads(
    patched_settings, caplog, contents
):
    runtime_dir = patched_settings.TMP_DIR / "node-runtime"
    runtime_dir.mkdir()
    good = {"lab_id": "test-lab", "node_id": 1, "kind": "qemu"}
    (runtime_dir / "test-lab-1.json").write_text(json.dumps(good))
    eager_bad = runtime_dir / "test-lab-2.json"
    eager_bad.write_bytes(contents)

    service = NodeRuntimeService()
    assert service._registry == {"test-lab:1": good}
    assert service._runtime_record("test-lab", 1, include_stopped=True) == good
    assert "test-lab-2.json" in caplog.text

    lazy_bad = runtime_dir / "test-lab-3.json"
    lazy_bad.write_bytes(contents)
    assert service._runtime_record("test-lab", 3, include_stopped=True) is None
    assert "test-lab-3.json" in caplog.text
    assert _BAD_RECORD_MARKER.decode() not in caplog.text
    assert eager_bad.read_bytes() == lazy_bad.read_bytes() == contents


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_field,admitted",
    [
        pytest.param({"pid": "invalid"}, False, id="pid"),
        pytest.param({"pid_create_time": []}, False, id="create-time"),
        pytest.param({"pid_create_time": float("nan")}, False, id="nonfinite-create-time"),
        pytest.param({"pid_create_time": 10**400}, False, id="overflowing-create-time"),
        pytest.param({"kind": {}}, False, id="kind"),
        pytest.param({"kind": "docker", "container_name": []}, False, id="container-name"),
        pytest.param({"pid": -1}, False, id="negative-pid"),
        pytest.param({"kind": "docker", "container_name": "invalid\0name"}, False, id="nul-container-name"),
        pytest.param({"pid": 123}, True, id="liveness-evaluation-error"),
    ],
)
async def test_invalid_liveness_fields_do_not_disrupt_runtime_consumers(
    patched_settings, sample_lab, monkeypatch, bad_field, admitted
):
    runtime_dir = patched_settings.TMP_DIR / "node-runtime"
    runtime_dir.mkdir()
    lab_id = sample_lab["id"]
    bad = {"lab_id": lab_id, "node_id": 1, "kind": "qemu", **bad_field}
    good = {"lab_id": lab_id, "node_id": 2, "kind": "qemu"}
    bad_path = runtime_dir / f"{lab_id}-1.json"
    bad_text = json.dumps(bad)
    bad_path.write_text(bad_text)
    (runtime_dir / f"{lab_id}-2.json").write_text(json.dumps(good))
    sample_lab["nodes"]["2"] = {**sample_lab["nodes"]["1"], "id": 2, "status": 0}
    lab_path = patched_settings.LABS_DIR / "sample.json"
    lab_path.write_text(json.dumps(sample_lab))

    def is_alive(record):
        if record["node_id"] == bad["node_id"]:
            raise ValueError("Invalid process data")
        assert record == good
        return True

    async def publish(*args, **kwargs):
        pass

    monkeypatch.setattr(NodeRuntimeService, "_is_runtime_alive", staticmethod(is_alive))
    monkeypatch.setattr(
        NodeRuntimeService, "_check_alive_sync", staticmethod(lambda record, *_: is_alive(record))
    )
    monkeypatch.setattr("app.services.ws_hub.ws_hub.publish", publish)

    service = NodeRuntimeService()
    assert (f"{lab_id}:1" in service._registry) is admitted
    assert service.runtime_counts()["qemu"] == 1
    await NodeRuntimeService._run_heartbeat_cycle()
    assert json.loads(lab_path.read_text())["nodes"]["2"]["status"] == 2
    assert bad_path.read_text() == bad_text


def test_malformed_runtime_state_blocks_start_and_stop(patched_settings, sample_lab, monkeypatch):
    runtime_dir = patched_settings.TMP_DIR / "node-runtime"
    runtime_dir.mkdir()
    state_file = runtime_dir / f'{sample_lab["id"]}-1.json'
    state_file.write_text("{}")
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_start_qemu_node", lambda *_: pytest.fail("Started a node"))
    monkeypatch.setattr(service, "_stop_qemu_runtime", lambda *_: pytest.fail("Stopped a node"))

    for operate in (service.start_node, service.stop_node):
        with pytest.raises(NodeRuntimeError, match="Repair the malformed runtime state"):
            operate(sample_lab, 1)
    assert state_file.read_text() == "{}"


def _fake_subprocess_run_factory(recorded_calls):
    real_run = subprocess.run

    def _fake_run(cmd, capture_output=False, text=False, **kwargs):
        if os.path.basename(cmd[0]) == "openssl":
            return real_run(cmd, capture_output=capture_output, text=text, **kwargs)
        recorded_calls.append(cmd)
        if os.path.basename(cmd[0]) == "qemu-img":
            Path(cmd[-1]).write_text("overlay-image")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return _fake_run


class _FakeProcess:
    def __init__(self, pid: int):
        self.pid = pid

    def poll(self):
        return None


def _decrypt_guacamole_payload_value(payload: str, secret_key: str) -> dict:
    ciphertext = base64.b64decode(payload, validate=True)
    decrypted = subprocess.run(
        [
            "openssl",
            "enc",
            "-aes-128-cbc",
            "-d",
            "-K",
            secret_key,
            "-iv",
            "00" * 16,
            "-nosalt",
        ],
        input=ciphertext,
        capture_output=True,
        check=True,
    ).stdout
    signature, body = decrypted[:32], decrypted[32:]
    expected = hmac.new(bytes.fromhex(secret_key), body, hashlib.sha256).digest()
    assert hmac.compare_digest(signature, expected)
    return json.loads(body)


def _decrypt_guacamole_payload(url: str, secret_key: str) -> dict:
    parsed = urlparse(url)
    payload = parse_qs(parsed.query)["data"][0]
    return _decrypt_guacamole_payload_value(payload, secret_key)


def _mock_runtime_binaries(monkeypatch):
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._resolve_binary",
        staticmethod(lambda binary: binary),
    )


def test_resolve_qemu_machine_uses_inferred_q35_defaults_when_template_omits_capabilities(
    monkeypatch, patched_settings, tmp_path
):
    templates_dir = tmp_path / "templates" / "qemu"
    templates_dir.mkdir(parents=True)
    (templates_dir / "legacy.yml").write_text(
        """type: qemu
name: Legacy Router
cpu: 1
ram: 512
ethernet: 2
console_type: telnet
"""
    )
    monkeypatch.setattr(
        "app.services.template_service.get_settings",
        lambda: SimpleNamespace(
            TEMPLATES_DIR=tmp_path / "templates",
            IMAGES_DIR=patched_settings.IMAGES_DIR,
        ),
    )

    service = NodeRuntimeService()
    machine, max_nics, hotplug_capable = service._resolve_qemu_machine(
        {"type": "qemu", "template": "legacy"}
    )

    assert machine == "q35"
    assert max_nics == 8
    assert hotplug_capable is True


@pytest.fixture()
def _us203_instance_id(monkeypatch, tmp_path):
    """Seed an instance_id so ``host_net.bridge_name`` does not blow up.

    Also redirects the runtime pid registry under ``tmp_path`` so the
    backend's ``runtime_pids.register`` writes never touch the real
    ``/var/lib/nova-ve/runtime/`` (which CI cannot write to).
    """
    instance_dir = tmp_path / "nova-ve-instance"
    instance_dir.mkdir(parents=True, exist_ok=True)
    (instance_dir / "instance_id").write_text("test-instance-203")
    monkeypatch.setenv("NOVA_VE_INSTANCE_DIR", str(instance_dir))

    pids_path = tmp_path / "runtime" / "pids.json"
    pids_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NOVA_VE_PIDS_JSON", str(pids_path))
    return "test-instance-203"


def _us203_helper_mock(
    monkeypatch,
    *,
    present_bridges: set[str] | None = None,
    ipv4_addrs: "list[tuple[str, str]] | None" = None,
):
    """Capture every privileged-helper call. Returns the calls dict.

    All US-203 tests MUST mock the helper — never spawn a real
    ``ip link add`` in CI.
    """
    from app.services import host_net

    if present_bridges is None:
        present_bridges = set()
    if ipv4_addrs is None:
        ipv4_addrs = []

    calls: dict[str, list] = {
        "bridge_exists": [],
        "bridge_add": [],
        "bridge_addr_add": [],
        "list_ipv4_addrs": [],
        "veth_pair_add": [],
        "link_master": [],
        "link_up": [],
        "link_netns": [],
        "link_set_name_in_netns": [],
        "link_set_mac_in_netns": [],
        "addr_add_in_netns": [],
        "addr_up_in_netns": [],
        "link_del": [],
    }

    def fake_bridge_exists(name: str) -> bool:
        calls["bridge_exists"].append(name)
        return name in present_bridges

    def fake_bridge_add(name: str) -> None:
        calls["bridge_add"].append(name)

    def fake_bridge_addr_add(name: str, cidr: str) -> None:
        calls["bridge_addr_add"].append((name, cidr))

    def fake_list_ipv4_addrs() -> "list[tuple[str, str]]":
        calls["list_ipv4_addrs"].append(True)
        return list(ipv4_addrs)

    def fake_veth_pair_add(host_end: str, peer_end: str) -> None:
        calls["veth_pair_add"].append((host_end, peer_end))

    def fake_link_master(iface: str, bridge: str) -> None:
        calls["link_master"].append((iface, bridge))

    def fake_link_up(iface: str) -> None:
        calls["link_up"].append(iface)

    def fake_link_netns(iface: str, pid: int) -> None:
        calls["link_netns"].append((iface, pid))

    def fake_link_set_name_in_netns(pid: int, oldname: str, newname: str) -> None:
        calls["link_set_name_in_netns"].append((pid, oldname, newname))

    def fake_addr_add_in_netns(pid: int, iface: str, cidr: str) -> None:
        calls["addr_add_in_netns"].append((pid, iface, cidr))

    def fake_addr_up_in_netns(pid: int, iface: str) -> None:
        calls["addr_up_in_netns"].append((pid, iface))

    def fake_link_set_mac_in_netns(pid: int, iface: str, mac: str) -> None:
        # Recorded with how many links were already up: the MAC must come first.
        calls["link_set_mac_in_netns"].append((pid, iface, mac, len(calls["addr_up_in_netns"])))

    def fake_link_del(name: str) -> None:
        calls["link_del"].append({"fn": "link_del", "name": name})

    def fake_try_link_del(name: str) -> None:
        calls["link_del"].append({"fn": "try_link_del", "name": name})

    monkeypatch.setattr(host_net, "bridge_exists", fake_bridge_exists)
    monkeypatch.setattr(host_net, "bridge_add", fake_bridge_add)
    monkeypatch.setattr(host_net, "bridge_addr_add", fake_bridge_addr_add)
    monkeypatch.setattr(host_net, "list_ipv4_addrs", fake_list_ipv4_addrs)
    monkeypatch.setattr(host_net, "veth_pair_add", fake_veth_pair_add)
    monkeypatch.setattr(host_net, "link_master", fake_link_master)
    monkeypatch.setattr(host_net, "link_up", fake_link_up)
    monkeypatch.setattr(host_net, "link_netns", fake_link_netns)
    monkeypatch.setattr(host_net, "link_set_name_in_netns", fake_link_set_name_in_netns)
    monkeypatch.setattr(host_net, "addr_add_in_netns", fake_addr_add_in_netns)
    monkeypatch.setattr(host_net, "addr_up_in_netns", fake_addr_up_in_netns)
    monkeypatch.setattr(host_net, "link_set_mac_in_netns", fake_link_set_mac_in_netns)
    monkeypatch.setattr(host_net, "link_del", fake_link_del)
    monkeypatch.setattr(host_net, "try_link_del", fake_try_link_del)
    return calls


@pytest.mark.asyncio
async def test_start_stop_and_wipe_qemu_node(monkeypatch, patched_settings, sample_lab):
    recorded_runs = []
    recorded_popen = []
    killed = []

    _mock_runtime_binaries(monkeypatch)
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", _fake_subprocess_run_factory(recorded_runs))

    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded_popen.append({"cmd": cmd, "cwd": str(cwd)})
        if stdout is not None:
            stdout.write(b"boot ok\n")
        return _FakeProcess(4321)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", lambda pid: SimpleNamespace(
        create_time=lambda: 111.0,
        cpu_percent=lambda interval=0.0: 7.2,
        memory_info=lambda: SimpleNamespace(rss=2048),
        wait=lambda timeout=5: None,
        is_running=lambda: True,
        status=lambda: "sleeping",
    ))
    monkeypatch.setattr("app.services.node_runtime_service.psutil.process_iter", lambda *_args, **_kwargs: iter(()))
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(
        NodeRuntimeService,
        "reconcile_orphan_qemu",
        classmethod(lambda _cls: {"adopted": 0, "scanned": 0}),
    )
    async def fake_console_url(*_args, **_kwargs):
        return "/html5/#/client/test-client?token=test-token"

    monkeypatch.setattr(
        "app.services.html5_service.Html5SessionService.create_console_url",
        fake_console_url,
    )

    start_response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )
    assert start_response["code"] == 200
    assert os.path.basename(recorded_popen[0]["cmd"][0]) == "qemu-system-x86_64"
    overlay_path = patched_settings.TMP_DIR / "lab-123" / "1" / "virtioa.qcow2"
    assert overlay_path.exists()

    # #468: the inventory serves the background poller's last-polled sample;
    # request-time psutil sampling (a first-call cpu_percent, always 0 in
    # production) no longer exists. Seed the cache the way a poll cycle
    # would and expect exactly those values through the listing.
    node_runtime_module._METRICS_CACHE[("lab-123", 1)] = {
        "cpu_usage": 7,
        "ram_usage": 2048,
        "disk_usage": "0.0000",
        "polled_at": time.time(),
    }

    nodes_response = await labs.list_nodes("sample.json", current_user=SimpleNamespace(username="admin"))
    node = nodes_response["data"]["1"]
    assert node["status"] == 2
    assert node["cpu_usage"] == 7
    assert node["ram_usage"] == 2048
    assert node["url"] == "/api/labs/sample.json/nodes/1/html5"

    log_response = await labs.node_logs("sample.json", 1, tail=20, follow=False, current_user=SimpleNamespace(username="admin"))
    assert log_response["data"]["logs"] == "boot ok"

    console_response = await labs.node_console("sample.json", 1, current_user=SimpleNamespace(username="admin"))
    assert console_response["code"] == 200
    assert console_response["data"]["console"] == "telnet"
    assert console_response["data"]["port"] > 0
    assert console_response["data"]["url"] == "/api/labs/sample.json/nodes/1/html5"

    telnet_response = await labs.node_telnet("sample.json", 1, current_user=SimpleNamespace(username="admin"))
    assert "telnet://127.0.0.1:" in telnet_response.body.decode()
    assert telnet_response.headers["content-disposition"].endswith('node-1.telnet"')

    html5_response = await labs.node_html5(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="admin", html5=True, pod=0),
    )
    assert html5_response.status_code == 307
    assert html5_response.headers["location"] == "/html5/#/client/test-client?token=test-token"

    stop_response = await labs.stop_node("sample.json", 1, current_user=SimpleNamespace(username="admin"))
    assert stop_response["code"] == 200
    assert killed == []  # A running QEMU that exits gracefully needs no signal.

    wipe_response = await labs.wipe_node("sample.json", 1, current_user=SimpleNamespace(username="admin"))
    assert wipe_response["code"] == 200
    assert not overlay_path.exists()


@pytest.mark.asyncio
async def test_single_node_details_probe_guest_agent(monkeypatch, patched_settings, sample_lab):
    calls = []
    probes = []

    def enrich(self, lab_id, node_id, node):
        calls.append((lab_id, node_id))
        return {**node, "qemu_guest_agent_running": False}

    monkeypatch.setattr(NodeRuntimeService, "enrich_node", enrich)

    def probe(self, lab_data, node_id):
        probes.append((lab_data["id"], node_id))
        return True

    monkeypatch.setattr(NodeRuntimeService, "qemu_guest_agent_status_for_node", probe)

    response = await labs.get_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin")
    )

    assert response["code"] == 200
    assert response["data"]["qemu_guest_agent_running"] is True
    assert calls == [("lab-123", 1)]
    assert probes == [("lab-123", 1)]


@pytest.mark.asyncio
async def test_start_node_fails_when_qemu_image_missing(monkeypatch, patched_settings, sample_lab):
    _mock_runtime_binaries(monkeypatch)
    missing_image_lab = dict(sample_lab)
    missing_image_lab["nodes"] = {
        "1": {
            **sample_lab["nodes"]["1"],
            "image": "missing-image",
        }
    }
    (patched_settings.LABS_DIR / "sample.json").write_text(json.dumps(missing_image_lab))

    response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )
    assert response["code"] == 400
    assert "base image not found" in response["message"].lower()


@pytest.mark.asyncio
async def test_start_node_rejects_legacy_qemu_rdp_console(monkeypatch, patched_settings, sample_lab):
    recorded_runs = []
    _mock_runtime_binaries(monkeypatch)
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", _fake_subprocess_run_factory(recorded_runs))

    rdp_lab = dict(sample_lab)
    rdp_lab["nodes"] = {
        "1": {
            **sample_lab["nodes"]["1"],
            "template": "win",
            "console": "rdp",
        }
    }
    (patched_settings.LABS_DIR / "sample.json").write_text(json.dumps(rdp_lab))

    response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )

    assert response["code"] == 400
    assert "QEMU RDP consoles are not supported" in response["message"]


@pytest.mark.asyncio
async def test_rdp_file_generation_uses_console_runtime(monkeypatch, patched_settings, sample_lab):
    monkeypatch.setattr(
        "app.routers.labs.NodeRuntimeService",
        lambda: SimpleNamespace(
            console_info=lambda _lab_data, _node_id: {
                "console": "rdp",
                "host": "127.0.0.1",
                "port": 3391,
                "url": "/html5/#/client/demo",
            }
        ),
    )

    response = await labs.node_rdp("sample.json", 1, current_user=SimpleNamespace(username="admin"))
    body = response.body.decode()
    assert "full address:s:127.0.0.1:3391" in body
    assert response.headers["content-disposition"].endswith('node-1.rdp"')


@pytest.mark.asyncio
async def test_html5_respects_user_flag(monkeypatch, patched_settings, sample_lab):
    monkeypatch.setattr(
        "app.routers.labs.NodeRuntimeService",
        lambda: SimpleNamespace(
            console_info=lambda _lab_data, _node_id, mode="primary": {
                "console": "telnet",
                "host": "127.0.0.1",
                "port": 2323,
                "url": "/html5/#/client/demo",
            }
        ),
    )

    response = await labs.node_html5(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="user", html5=False, pod=0),
    )
    assert response["code"] == 403
    assert "disabled" in response["message"].lower()


@pytest.mark.asyncio
async def test_html5_session_service_encrypts_guacamole_json(patched_settings):
    service = Html5SessionService()
    original_token_hex = secrets.token_hex
    secrets.token_hex = lambda _n=8: "cafebabe"
    encrypted_payload = service._encrypted_payload(
        current_user=SimpleNamespace(username="admin"),
        host="host.docker.internal",
        port=3389,
        protocol="rdp",
        connection_name="rdp-node",
    )
    secrets.token_hex = original_token_hex

    payload = _decrypt_guacamole_payload_value(encrypted_payload, patched_settings.GUACAMOLE_JSON_SECRET_KEY)
    assert payload["username"] == "admin-cafebabe"
    assert payload["connections"]["rdp-node"]["protocol"] == "rdp"
    assert payload["connections"]["rdp-node"]["parameters"]["hostname"] == "host.docker.internal"
    assert payload["connections"]["rdp-node"]["parameters"]["port"] == "3389"
    assert payload["connections"]["rdp-node"]["parameters"]["ignore-cert"] == "true"


@pytest.mark.asyncio
async def test_html5_session_service_builds_direct_client_url(monkeypatch, patched_settings):
    service = Html5SessionService()

    async def fake_request_auth_token(_encrypted_payload: str):
        return "TOKEN-123", "json"

    async def fake_connection_identifier(_auth_token: str, _data_source: str, _connection_name: str):
        return "alpine-vnc"

    monkeypatch.setattr(service, "_request_auth_token", fake_request_auth_token)
    monkeypatch.setattr(service, "_connection_identifier", fake_connection_identifier)

    url = await service.create_console_url(
        SimpleNamespace(username="admin"),
        host="192.0.2.50",
        port=3389,
        protocol="rdp",
        connection_name="rdp-node",
    )

    assert url == "/html5/#/client/YWxwaW5lLXZuYwBjAGpzb24%3D?token=TOKEN-123"


@pytest.mark.asyncio
async def test_html5_route_prefers_db_backed_service_when_configured(monkeypatch, patched_settings, sample_lab):
    from app.services.console_recording import ConsoleRecordingService

    recorder = ConsoleRecordingService()
    monkeypatch.setattr(labs, "get_console_recorder", lambda: recorder)
    patched_settings.GUACAMOLE_DATABASE_URL = "postgresql+asyncpg://guacuser:guacuser@127.0.0.1:5433/guacdb"
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    monkeypatch.setattr("app.services.guacamole_db_service.get_settings", lambda: patched_settings)

    monkeypatch.setattr(
        "app.routers.labs.NodeRuntimeService",
        lambda: SimpleNamespace(
            console_info=lambda _lab_data, _node_id, mode="primary": {
                "name": "alpine-a",
                "console": "telnet",
                "host": "127.0.0.1",
                "port": 2323,
                "url": "/html5/#/client/demo",
            },
            console_login=lambda *_args: ({}, {}),
        ),
    )

    async def fake_db_console_url(*_args, **_kwargs):
        return "/html5/#/client/db-backed?token=dbtoken"

    monkeypatch.setattr(
        "app.services.guacamole_db_service.GuacamoleDatabaseService.create_console_url",
        fake_db_console_url,
    )

    try:
        response = await labs.node_html5(
            "sample.json",
            1,
            current_user=SimpleNamespace(username="admin", html5=True, pod=0),
        )
        assert response.status_code == 307
        assert response.headers["location"] == "/html5/#/client/db-backed?token=dbtoken"
    finally:
        await recorder.close_all()


@pytest.mark.parametrize("database_url", ["", "postgresql://configured"])
def test_html5_route_validates_and_passes_terminal_colors(monkeypatch, database_url):
    app = FastAPI()
    app.add_api_route("/{lab_path:path}/nodes/{node_id}/html5", labs.node_html5)
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(username="admin", html5=True)
    monkeypatch.setattr(labs, "_scoped_lab_path", lambda *_args, **_kwargs: "sample.json")
    monkeypatch.setattr(labs, "_read_lab_data", lambda _: {"id": "lab-123"})
    monkeypatch.setattr(labs, "_console_relay_needed", lambda *_: False)
    monkeypatch.setattr(labs, "get_settings", lambda: SimpleNamespace(GUACAMOLE_DATABASE_URL=database_url))
    monkeypatch.setattr(labs, "NodeRuntimeService", lambda: SimpleNamespace(
        console_info=lambda *_args, **_kwargs: {
            "name": "router", "console": "telnet", "host": "127.0.0.1", "port": 2323,
        },
        console_login=lambda *_args: ({}, {}),
    ))
    create_url = AsyncMock(return_value="/html5/#/client/test")
    service = "GuacamoleDatabaseService" if database_url else "Html5SessionService"
    monkeypatch.setattr(labs, service, lambda: SimpleNamespace(create_console_url=create_url))
    monkeypatch.setattr(labs.audit_service, "record_console_open", AsyncMock())
    endpoint = "/sample.json/nodes/1/html5"

    client = TestClient(app, follow_redirects=False)
    result = client.get(
        endpoint,
        params={
            "foreground": "#000000",
            "background": "#F5F5F5",
            "font_name": "JetBrainsMono Nerd Font Mono",
            "font_size": 14,
        },
    )
    assert result.status_code == 307
    assert create_url.await_args.kwargs["color_scheme"] == "foreground: rgb:00/00/00; background: rgb:f5/f5/f5"
    assert create_url.await_args.kwargs["font_name"] == "JetBrainsMono Nerd Font Mono"
    assert create_url.await_args.kwargs["font_size"] == 14

    create_url.reset_mock()
    for params in (
        {"foreground": "#fff"},
        {"foreground": "#ffffff; color9: rgb:00/00/00"},
        {"background": "#abcdef\n"},
        {"font_name": "   "},
        {"font_name": "Roboto\nMono"},
        {"font_name": "x" * 65},
        {"font_size": 5},
        {"font_size": 73},
        {"font_size": "large"},
    ):
        assert client.get(endpoint, params=params).status_code == 422
    create_url.assert_not_awaited()


def test_guacamole_connection_name_ignores_transient_host_and_port():
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    user = SimpleNamespace(username="admin")

    key_one = service._connection_name(user, "lab-1:1:telnet", "telnet")
    key_two = service._connection_name(user, "lab-1:1:telnet", "telnet")
    key_other = service._connection_name(user, "lab-1:2:telnet", "telnet")

    assert key_one == key_two
    assert key_one != key_other


def test_guacamole_connection_name_remains_unique_for_long_keys():
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    user = SimpleNamespace(username="admin")
    prefix = "x" * 150

    key_one = service._connection_name(user, prefix + "alpha", "telnet")
    key_two = service._connection_name(user, prefix + "beta", "telnet")

    assert key_one != key_two


@pytest.mark.parametrize("disable_auth", [True, False])
def test_telnet_connection_parameters_include_terminal_font_defaults(monkeypatch, disable_auth):
    monkeypatch.setattr(
        "app.services.html5_service.get_settings",
        lambda: SimpleNamespace(GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono", GUACAMOLE_TERMINAL_FONT_SIZE=10),
    )

    params = guacamole_connection_parameters(
        "host.docker.internal", 2323, "telnet", {}, disable_auth=disable_auth, rdp_options={}
    )

    assert params == {
        "hostname": "host.docker.internal",
        "port": "2323",
        "font-name": "Roboto Mono",
        "font-size": "10",
        "color-scheme": "foreground: rgb:f5/f5/f5; background: rgb:00/00/00",
        **({"disable-auth": "true"} if disable_auth else {}),
    }


@pytest.mark.parametrize("protocol", ["telnet", "vnc", "rdp"])
def test_guacamole_terminal_scheme_applies_only_to_telnet(monkeypatch, protocol):
    scheme = "foreground: rgb:aa/ff/99; background: rgb:00/11/00"
    monkeypatch.setattr(
        "app.services.html5_service.get_settings",
        lambda: SimpleNamespace(GUACAMOLE_TERMINAL_FONT_NAME="", GUACAMOLE_TERMINAL_FONT_SIZE=12),
    )

    params = guacamole_connection_parameters(
        "target", 2323, protocol, {}, disable_auth=True, rdp_options={},
        color_scheme=scheme, font_name="FiraCode Nerd Font Mono", font_size=13,
    )

    if protocol == "telnet":
        assert params["color-scheme"] == scheme
        assert params["font-name"] == "FiraCode Nerd Font Mono"
        assert params["font-size"] == "13"
    else:
        assert "color-scheme" not in params
        assert "font-name" not in params
        assert "font-size" not in params


@pytest.mark.asyncio
async def test_guacamole_auth_token_reuses_cached_token_when_valid(monkeypatch, runtime_settings):
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = runtime_settings.GUACAMOLE_DATABASE_URL

    async def fake_request_auth_token(username: str, password: str) -> str:
        assert username == "admin"
        assert password == "pw"
        return "fresh-token"

    async def fake_token_is_valid(token: str) -> bool:
        return token == "cached-token"

    monkeypatch.setattr(service, "_request_auth_token", fake_request_auth_token)
    monkeypatch.setattr(service, "_token_is_valid", fake_token_is_valid)

    _AUTH_TOKEN_CACHE[(service.settings.GUACAMOLE_INTERNAL_URL.strip(), "admin")] = "cached-token"
    token = await service._auth_token("admin", "pw")

    assert token == "cached-token"


@pytest.mark.asyncio
async def test_guacamole_auth_token_refreshes_when_cached_token_is_invalid(monkeypatch, runtime_settings):
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = runtime_settings.GUACAMOLE_DATABASE_URL

    calls = []

    async def fake_request_auth_token(username: str, password: str) -> str:
        calls.append((username, password))
        return "fresh-token"

    async def fake_token_is_valid(token: str) -> bool:
        return False

    monkeypatch.setattr(service, "_request_auth_token", fake_request_auth_token)
    monkeypatch.setattr(service, "_token_is_valid", fake_token_is_valid)

    cache_key = (service.settings.GUACAMOLE_INTERNAL_URL.strip(), "admin")
    _AUTH_TOKEN_CACHE[cache_key] = "stale-token"

    token = await service._auth_token("admin", "pw")

    assert token == "fresh-token"
    assert calls == [("admin", "pw")]
    assert _AUTH_TOKEN_CACHE[cache_key] == "fresh-token"


@pytest.mark.asyncio
async def test_warm_auth_token_populates_cache_off_critical_path(monkeypatch, runtime_settings):
    """#282: warm_auth_token requests a token for the username alone and
    lands it in the shared cache, so the first console open after login
    skips the cold token request."""
    import time as _time

    from app.services import guacamole_db_service as guac_module

    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    # Non-empty so warm_auth_token doesn't take its "not configured" exit;
    # the network calls are mocked below.
    service.database_url = "postgresql://guacdb-test"

    requested = []

    async def fake_request_auth_token(username: str, password: str) -> str:
        requested.append((username, password))
        return "warm-token"

    async def fake_token_is_valid(token: str) -> bool:
        return False  # cache miss -> must request

    monkeypatch.setattr(service, "_request_auth_token", fake_request_auth_token)
    monkeypatch.setattr(service, "_token_is_valid", fake_token_is_valid)

    await service.warm_auth_token("admin")

    cache_key = (runtime_settings.GUACAMOLE_INTERNAL_URL.strip(), "admin")
    assert _AUTH_TOKEN_CACHE[cache_key] == "warm-token"
    # The password matches the SECRET_KEY-derived material _guacamole_password uses.
    assert requested and requested[0][1] == service._token_password_for("admin")
    # Last-use bookkeeping drives the keepalive window.
    assert guac_module._AUTH_TOKEN_LAST_USE[cache_key] <= _time.monotonic()


@pytest.mark.asyncio
async def test_login_preflight_and_immediate_console_share_token_exchange(monkeypatch, runtime_settings):
    from fastapi import Response
    from unittest.mock import AsyncMock

    from app.routers import auth
    from app.schemas.auth import LoginRequest
    from app.schemas.user import UserRead

    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = "postgresql://guacdb-test"
    user = UserRead(username="fixture", name="Fixture", email="fixture@example.test")
    entered = asyncio.Event()
    release = asyncio.Event()
    provisioning = asyncio.Event()
    finish_provisioning = asyncio.Event()
    committed = False
    requests = []

    @asynccontextmanager
    async def transaction():
        nonlocal committed
        yield
        committed = True

    async def ensure_user(conn, entity_id, password, *, refresh_existing):
        assert conn is connection and entity_id == 1
        assert password == service._guacamole_password(user)
        assert refresh_existing is False
        provisioning.set()
        await finish_provisioning.wait()

    connection = SimpleNamespace(
        transaction=transaction, fetchval=AsyncMock(return_value=False), close=AsyncMock(),
    )
    connect = AsyncMock(return_value=connection)
    monkeypatch.setattr("app.services.guacamole_db_service.asyncpg.connect", connect)
    monkeypatch.setattr(service, "_ensure_entity", AsyncMock(return_value=1))
    monkeypatch.setattr(service, "_ensure_user", ensure_user)

    async def enter_exchange(username, password):
        assert committed
        connection.close.assert_awaited_once()
        if password != service._guacamole_password(user):
            raise AssertionError("Incorrect fixture password material")
        requests.append(username)
        entered.set()
        await release.wait()
        return "fixture-guacamole-token"

    monkeypatch.setattr(service, "_request_auth_token", enter_exchange)
    monkeypatch.setattr(service, "_token_is_valid", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "GuacamoleDatabaseService", lambda: service)
    monkeypatch.setattr(auth, "AuthService", lambda _db: SimpleNamespace(
        authenticate=AsyncMock(return_value=user), create_session=AsyncMock(return_value="fixture-session")
    ))
    monkeypatch.setattr(auth, "create_access_token", lambda **kwargs: "fixture-access-token")
    monkeypatch.setattr(auth.audit_service, "record", AsyncMock())

    original_tasks = asyncio.all_tasks()
    try:
        login = await asyncio.wait_for(auth.login(
            LoginRequest(username=user.username, password="fixture-password"), Response(), db=None
        ), timeout=2)
        assert login["code"] == 200
        await asyncio.wait_for(provisioning.wait(), timeout=2)
        assert not committed and not entered.is_set()
        repeated_login = await asyncio.wait_for(auth.login(
            LoginRequest(username=user.username, password="fixture-password"), Response(), db=None
        ), timeout=2)
        assert repeated_login["code"] == 200
        connect.assert_awaited_once()
        finish_provisioning.set()
        await asyncio.wait_for(entered.wait(), timeout=2)
        password = service._guacamole_password(user)
        console = asyncio.create_task(service._auth_token(user.username, password))
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(console, timeout=2) == "fixture-guacamole-token"
        assert await service._auth_token(user.username, password) == "fixture-guacamole-token"
        assert requests == [user.username]
    finally:
        finish_provisioning.set()
        release.set()
        await asyncio.gather(*(asyncio.all_tasks() - original_tasks), return_exceptions=True)


@pytest.mark.asyncio
async def test_prepare_login_reuses_existing_guacamole_account(monkeypatch, runtime_settings):
    from unittest.mock import AsyncMock

    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = "postgresql://guacdb-test"

    @asynccontextmanager
    async def transaction():
        yield

    connection = SimpleNamespace(
        transaction=transaction, fetchval=AsyncMock(return_value=True), close=AsyncMock(),
    )
    connect = AsyncMock(return_value=connection)
    existing = AsyncMock()
    warm = AsyncMock()
    monkeypatch.setattr("app.services.guacamole_db_service.asyncpg.connect", connect)
    monkeypatch.setattr(service, "_ensure_entity", existing)
    monkeypatch.setattr(service, "_ensure_user", existing)
    monkeypatch.setattr(service, "warm_auth_token", warm)

    await service.prepare_login("fixture")

    connection.fetchval.assert_awaited_once()
    connection.close.assert_awaited_once()
    existing.assert_not_awaited()
    warm.assert_awaited_once_with("fixture")


@pytest.mark.asyncio
async def test_cancelled_token_waiter_does_not_interrupt_concurrent_console(monkeypatch, runtime_settings):
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def exchange(username, password):
        calls.append(username)
        started.set()
        await release.wait()
        return "fixture-token"

    monkeypatch.setattr(service, "_request_auth_token", exchange)
    first = asyncio.create_task(service._auth_token("fixture", "fixture-password"))
    second = None
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(service._auth_token("fixture", "fixture-password"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await asyncio.wait_for(second, timeout=2) == "fixture-token"
        assert calls == ["fixture"]
    finally:
        release.set()
        await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_foreground_token_exchange_recovers_from_failed_warmup(monkeypatch, runtime_settings):
    from app.services.guacamole_db_service import GuacamoleDatabaseError

    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = "postgresql://guacdb-test"
    started = asyncio.Event()
    release = asyncio.Event()
    requests = 0

    async def exchange(username, password):
        nonlocal requests
        requests += 1
        if requests == 1:
            started.set()
            await release.wait()
            raise GuacamoleDatabaseError("Fixture account was not provisioned when warm-up began")
        return "post-provision-token"

    monkeypatch.setattr(service, "_request_auth_token", exchange)
    prewarm = asyncio.create_task(service.warm_auth_token("fixture"))
    foreground = []
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        password = service._token_password_for("fixture")
        foreground = [asyncio.create_task(service._auth_token("fixture", password)) for _ in range(2)]
        await asyncio.sleep(0)
        assert requests == 1
        release.set()
        assert await asyncio.wait_for(asyncio.gather(*foreground), timeout=2) == ["post-provision-token"] * 2
        assert requests == 2
    finally:
        release.set()
        await asyncio.gather(prewarm, *foreground, return_exceptions=True)


@pytest.mark.asyncio
async def test_warm_auth_token_swallows_failures(monkeypatch, runtime_settings):
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = runtime_settings.GUACAMOLE_DATABASE_URL

    async def failing_request_auth_token(username: str, password: str) -> str:
        raise ConnectionError("guacamole unreachable")

    monkeypatch.setattr(service, "_request_auth_token", failing_request_auth_token)

    # Must not raise — warm-up is fire-and-forget from the login path.
    await service.warm_auth_token("admin")


def test_token_password_for_matches_guacamole_password_material(runtime_settings):
    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = runtime_settings.GUACAMOLE_DATABASE_URL

    user = SimpleNamespace(username="admin")
    assert service._token_password_for("admin") == service._guacamole_password(user)
    # Username normalization mirrors _guacamole_username.
    assert service._token_password_for("  ") == service._guacamole_password(SimpleNamespace(username=""))
    assert service._token_password_for(" spaced ") == service._token_password_for("spaced")


@pytest.mark.asyncio
async def test_token_keepalive_does_not_extend_user_activity(monkeypatch, runtime_settings):
    from unittest.mock import AsyncMock

    from app.services import guacamole_db_service as guac_module

    service = GuacamoleDatabaseService.__new__(GuacamoleDatabaseService)
    service.settings = runtime_settings
    service.database_url = "postgresql://guacdb-test"
    monkeypatch.setattr(guac_module, "GuacamoleDatabaseService", lambda: service)
    last_use = {}
    monkeypatch.setattr(guac_module, "_AUTH_TOKEN_LAST_USE", last_use)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(guac_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(service, "_request_auth_token", AsyncMock(return_value="fixture-token"))
    validate = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_token_is_valid", validate)

    key = (runtime_settings.GUACAMOLE_INTERNAL_URL, "fixture")
    await service.warm_auth_token(key[1])
    assert last_use[key] == 100.0

    window = guac_module._TOKEN_KEEPALIVE_ACTIVE_WINDOW_S
    times = iter((100.0 + window - 10.0, 100.0 + window + 10.0))

    async def advance_clock(interval):
        assert interval == guac_module._TOKEN_KEEPALIVE_INTERVAL_S
        timestamp = next(times, None)
        if timestamp is None:
            raise asyncio.CancelledError
        clock.now = timestamp

    monkeypatch.setattr(guac_module.asyncio, "sleep", advance_clock)
    with pytest.raises(asyncio.CancelledError):
        await guac_module._token_keepalive_loop()
    validate.assert_awaited_once_with("fixture-token")
    assert key not in last_use

    # Opening the console after the idle window records new user activity.
    assert await service._auth_token(key[1], service._token_password_for(key[1])) == "fixture-token"
    assert last_use[key] == clock.now


@pytest.mark.asyncio
async def test_token_keepalive_start_is_idempotent():
    from app.services import guacamole_db_service as guac_module

    guac_module.start_token_keepalive()
    first = guac_module._token_keepalive_task
    assert first is not None and not first.done()
    guac_module.start_token_keepalive()
    assert guac_module._token_keepalive_task is first
    first.cancel()
    try:
        await first
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_start_stop_docker_nodes_attach_to_shared_lab_network(monkeypatch, patched_settings, _us203_instance_id):
    """US-203: containers always start with ``--network=none`` and we drive
    veth setup manually via the privileged helper. No ``docker network
    create`` / ``docker network connect`` calls are made.
    """
    lab_data = {
        "schema": 2,
        "id": "lab-123",
        "meta": {"name": "docker-demo"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-a",
                "type": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None}
                ],
            },
            "2": {
                "id": 2,
                "name": "alpine-b",
                "type": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None}
                ],
            },
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lab-link",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": "nove0000n1"},
            }
        },
        "links": [
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            },
            {
                "id": "lnk_002",
                "from": {"node_id": 2, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            },
        ],
        "defaults": {"link_style": "orthogonal"},
    }

    recorded_calls: list[list[str]] = []
    containers: dict[str, dict[str, object]] = {}
    helper_mock = _us203_helper_mock(monkeypatch, present_bridges={"nove0000n1"})

    _mock_runtime_binaries(monkeypatch)

    def fake_run(cmd, capture_output=False, text=False, **_kwargs):
        recorded_calls.append(cmd)
        if os.path.basename(cmd[0]) != "docker":
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = cmd[3:] if len(cmd) > 2 and cmd[1] == "--host" else cmd[1:]
        if args[0] == "run":
            container_name = args[args.index("--name") + 1]
            containers[container_name] = {
                "running": True,
                "pid": 2200 + len(containers),
            }
            return SimpleNamespace(returncode=0, stdout=f"{container_name}-cid\n", stderr="")

        if args[:2] == ["inspect", "-f"]:
            template = args[2]
            container_name = args[3]
            container = containers.get(container_name)
            if not container:
                return SimpleNamespace(returncode=1, stdout="", stderr="missing")
            if template == "{{.State.Pid}}":
                return SimpleNamespace(returncode=0, stdout=f"{container['pid']}\n", stderr="")
            if template == "{{.State.Running}}":
                return SimpleNamespace(
                    returncode=0,
                    stdout=("true" if container["running"] else "false") + "\n",
                    stderr="",
                )
            if template == "{{.Id}}":
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"{container_name}-cid\n",
                    stderr="",
                )

        if args[0] == "stop":
            container_name = args[-1]
            if container_name in containers:
                containers[container_name]["running"] = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        if args[0] == "rm":
            container_name = args[-1]
            containers.pop(container_name, None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        raise AssertionError(f"Unhandled docker invocation: {cmd}")

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(create_time=lambda: float(pid)),
    )

    service = NodeRuntimeService()
    service.start_node(lab_data, 1)
    service.start_node(lab_data, 2)

    # No `docker network create` / `docker network connect` calls fired.
    assert not [c for c in recorded_calls if c[3:5] == ["network", "create"]]
    assert not [c for c in recorded_calls if c[3:5] == ["network", "connect"]]

    # Every `docker run` invocation has `--network none` and no aliasing.
    run_calls = [c for c in recorded_calls if c[3] == "run"]
    assert len(run_calls) == 2
    for call in run_calls:
        assert call[call.index("--network") + 1] == "none"
        assert "--network-alias" not in call

    # Manual veth path was driven by the helper for every interface.
    assert helper_mock["veth_pair_add"], "manual veth path not invoked"
    assert helper_mock["link_master"], "veth host-end was not attached to bridge"
    assert helper_mock["link_set_name_in_netns"], "peer was not renamed inside netns"

    # Renamed names match `eth{interface_index}` exactly (non-negotiable).
    for _pid, _old, new in helper_mock["link_set_name_in_netns"]:
        assert new == "eth0"

    service.stop_node(lab_data, 1)
    service.stop_node(lab_data, 2)

    # Stop path swept the host-end veths.
    swept = {entry["name"] for entry in helper_mock["link_del"] if entry["fn"] == "try_link_del"}
    assert swept, "veth host-ends were not swept on stop"


def test_linux_bridge_identifier_resolves_to_docker_bridge_driver(patched_settings):
    lab_data = {
        "schema": 2,
        "id": "lab-linuxbridge",
        "meta": {"name": "linux-bridge-test"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-x",
                "type": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None}
                ],
            }
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lab-link",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
            }
        },
        "links": [
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            }
        ],
        "defaults": {"link_style": "orthogonal"},
    }

    service = NodeRuntimeService()
    specs = service._docker_network_specs(lab_data, lab_data["nodes"]["1"])

    assert len(specs) == 1
    spec = specs[0]
    assert spec["id"] == 1
    assert spec["name"] == "nova-ve-lablinuxbrid-net1"
    assert spec["internal"] is False


def test_no_legacy_bridge_type_string_in_v2_lab(patched_settings):
    service = NodeRuntimeService()

    node_types = ["qemu", "docker", "iol", "dynamips"]
    networks = {
        "1": {
            "id": 1,
            "name": "net1",
            "type": "linux_bridge",
            "visibility": True,
            "implicit": False,
            "config": {},
        },
        "2": {
            "id": 2,
            "name": "net2",
            "type": "ovs_bridge",
            "visibility": True,
            "implicit": False,
            "config": {},
        },
        "3": {
            "id": 3,
            "name": "net3",
            "type": "internal",
            "visibility": True,
            "implicit": False,
            "config": {},
        },
    }

    def _walk_for_bridge_type(obj, path=""):
        """Recursively walk dict/list; fail if any value is exactly 'bridge' in a 'type' key."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "type" and v == "bridge":
                    raise AssertionError(
                        f"Legacy network type 'bridge' found at path '{path}.{k}': {obj}"
                    )
                _walk_for_bridge_type(v, path=f"{path}.{k}")
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                _walk_for_bridge_type(item, path=f"{path}[{i}]")

    for node_type in node_types:
        lab_data = {
            "schema": 2,
            "id": f"lab-{node_type}",
            "meta": {"name": f"{node_type}-lab"},
            "viewport": {"x": 0, "y": 0, "zoom": 1.0},
            "nodes": {
                "1": {
                    "id": 1,
                    "name": f"{node_type}-node",
                    "type": node_type,
                    "image": "test-image",
                    "console": "telnet",
                    "cpu": 1,
                    "ram": 512,
                    "ethernet": 1,
                    "interfaces": [
                        {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None}
                    ],
                }
            },
            "networks": networks,
            "links": [
                {
                    "id": "lnk_001",
                    "from": {"node_id": 1, "interface_index": 0},
                    "to": {"network_id": 1},
                    "style_override": None,
                    "label": "",
                    "color": "",
                    "width": "1",
                    "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
                }
            ],
            "defaults": {"link_style": "orthogonal"},
        }

        _walk_for_bridge_type(lab_data)

        if node_type == "docker":
            specs = service._docker_network_specs(lab_data, lab_data["nodes"]["1"])
            _walk_for_bridge_type(specs)


@pytest.mark.asyncio
async def test_docker_runtime_stays_running_without_host_pid_visibility(monkeypatch, patched_settings, _us203_instance_id):
    """Even when ``psutil`` cannot see the container PID (rootless docker
    on macOS), the manual veth setup runs to completion and the runtime is
    persisted as ``status == 2``.
    """
    lab_data = {
        "schema": 2,
        "id": "lab-123",
        "meta": {"name": "docker-demo"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-a",
                "type": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None}
                ],
            }
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lab-link",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": "nove0000n1"},
            }
        },
        "links": [
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            }
        ],
        "defaults": {"link_style": "orthogonal"},
    }

    def fake_run(cmd, capture_output=False, text=False, **_kwargs):
        args = cmd[3:] if len(cmd) > 2 and cmd[1] == "--host" else cmd[1:]
        if args[0] == "run":
            return SimpleNamespace(returncode=0, stdout="container-id\n", stderr="")
        if args[:2] == ["inspect", "-f"] and args[2] == "{{.State.Pid}}":
            return SimpleNamespace(returncode=0, stdout="4321\n", stderr="")
        if args[:2] == ["inspect", "-f"] and args[2] == "{{.State.Running}}":
            return SimpleNamespace(returncode=0, stdout="true\n", stderr="")
        if args[:2] == ["inspect", "-f"] and args[2] == "{{json .}}":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"State": {"Running": True, "Pid": 4321}, "HostConfig": {"NetworkMode": "none"}}), stderr="")
        if args[0] in {"stop", "rm"}:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    _mock_runtime_binaries(monkeypatch)
    _us203_helper_mock(monkeypatch, present_bridges={"nove0000n1"})
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)

    def fake_psutil_process(pid):
        if pid == 4321:
            raise psutil.Error("pid not visible on host")
        return SimpleNamespace(create_time=lambda: 1.0)

    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", fake_psutil_process)

    service = NodeRuntimeService()
    service.start_node(lab_data, 1)
    enriched = service.enrich_node("lab-123", 1, lab_data["nodes"]["1"])
    assert enriched["status"] == 2


# ---------------------------------------------------------------------------
# US-072: read_live_mac coverage
# ---------------------------------------------------------------------------

_QEMU_LAB_DATA = {
    "schema": 2,
    "id": "lab-live-qemu",
    "meta": {"name": "qemu-live"},
    "viewport": {"x": 0, "y": 0, "zoom": 1.0},
    "nodes": {
        "1": {
            "id": 1,
            "name": "router-1",
            "type": "qemu",
            "image": "router-image",
            "console": "telnet",
            "cpu": 1,
            "ram": 1024,
            "ethernet": 1,
            "interfaces": [
                {
                    "index": 0,
                    "name": "Gi1",
                    "planned_mac": "aa:bb:cc:dd:ee:01",
                    "port_position": None,
                    "network_id": 0,
                }
            ],
        }
    },
    "networks": {},
    "links": [],
    "defaults": {"link_style": "orthogonal"},
}


def _seed_qemu_runtime(service, qmp_socket: str | None = "/tmp/fake-qmp.sock") -> None:
    runtime = {
        "lab_id": "lab-live-qemu",
        "node_id": 1,
        "kind": "qemu",
        "name": "router-1",
        "console": "telnet",
        "console_port": 12345,
        "pid": 9999,
        "pid_create_time": 1.0,
        "work_dir": "/tmp/live-mac-qemu",
        "stdout_log": "/tmp/live-mac-qemu/stdout.log",
        "stderr_log": "/tmp/live-mac-qemu/stderr.log",
        "qmp_socket": qmp_socket,
        "command": [],
        "started_at": 1.0,
    }
    service._registry[service._key("lab-live-qemu", 1)] = runtime


def test_qemu_live_mac_read_confirmed(patched_settings):
    service = NodeRuntimeService()
    _seed_qemu_runtime(service)
    service._qmp_client = lambda socket_path, command: {
        "return": [{"name": "net0", "main-mac": "AA:BB:CC:DD:EE:01"}]
    }

    result = service.read_live_mac("lab-live-qemu", 1, 0, lab_data=_QEMU_LAB_DATA)

    assert result["state"] == "confirmed"
    assert result["runtime_type"] == "qemu"
    assert result["planned_mac"] == "aa:bb:cc:dd:ee:01"
    assert result["live_mac"].lower() == "aa:bb:cc:dd:ee:01"


def test_qemu_live_mac_read_mismatch(patched_settings):
    service = NodeRuntimeService()
    _seed_qemu_runtime(service)
    service._qmp_client = lambda socket_path, command: {
        "return": [{"name": "net0", "main-mac": "11:22:33:44:55:66"}]
    }

    result = service.read_live_mac("lab-live-qemu", 1, 0, lab_data=_QEMU_LAB_DATA)

    assert result["state"] == "mismatch"
    assert result["live_mac"].lower() == "11:22:33:44:55:66"
    assert result["reason"]


def test_qemu_live_mac_read_unavailable_when_qmp_socket_missing(patched_settings):
    service = NodeRuntimeService()
    _seed_qemu_runtime(service, qmp_socket=None)

    def _raises(socket_path, command):
        raise FileNotFoundError("qmp socket not found")

    service._qmp_client = _raises

    result = service.read_live_mac("lab-live-qemu", 1, 0, lab_data=_QEMU_LAB_DATA)

    assert result["state"] == "unavailable"
    assert "qmp" in (result["reason"] or "").lower()


_DOCKER_LAB_DATA = {
    "schema": 2,
    "id": "lab-live-docker",
    "meta": {"name": "docker-live"},
    "viewport": {"x": 0, "y": 0, "zoom": 1.0},
    "nodes": {
        "5": {
            "id": 5,
            "name": "alpine-c",
            "type": "docker",
            "image": "nova-ve/alpine-telnet:latest",
            "console": "telnet",
            "cpu": 1,
            "ram": 256,
            "ethernet": 2,
            "interfaces": [
                {
                    "index": 0,
                    "name": "eth0",
                    "planned_mac": "02:42:ac:11:00:05",
                    "port_position": None,
                    "network_id": 1,
                },
                {
                    "index": 1,
                    "name": "eth1",
                    "planned_mac": "02:42:ac:22:00:05",
                    "port_position": None,
                    "network_id": 2,
                },
            ],
        }
    },
    "networks": {
        "1": {"id": 1, "name": "lab-link", "type": "linux_bridge", "visibility": True, "implicit": False, "config": {}},
        "2": {"id": 2, "name": "lab-mgmt", "type": "linux_bridge", "visibility": True, "implicit": False, "config": {}},
    },
    "links": [
        {
            "id": "lnk-d-1",
            "from": {"node_id": 5, "interface_index": 0},
            "to": {"network_id": 1},
            "style_override": None,
            "label": "",
            "color": "",
            "width": "1",
            "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
        },
        {
            "id": "lnk-d-2",
            "from": {"node_id": 5, "interface_index": 1},
            "to": {"network_id": 2},
            "style_override": None,
            "label": "",
            "color": "",
            "width": "1",
            "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
        },
    ],
    "defaults": {"link_style": "orthogonal"},
}


def _seed_docker_runtime(service) -> None:
    runtime = {
        "lab_id": "lab-live-docker",
        "node_id": 5,
        "kind": "docker",
        "name": "alpine-c",
        "console": "telnet",
        "console_port": 22000,
        "container_name": "nova-ve-lablivedocke-5",
        "container_id": "deadbeef",
        "pid": 8888,
        "pid_create_time": 1.0,
        "work_dir": "/tmp/live-mac-docker",
        "stdout_log": "/tmp/live-mac-docker/stdout.log",
        "stderr_log": "/tmp/live-mac-docker/stderr.log",
        "command": [],
        "network_names": ["nova-ve-lablivedocke-net1", "nova-ve-lablivedocke-net2"],
        "started_at": 1.0,
    }
    service._registry[service._key("lab-live-docker", 5)] = runtime


def test_docker_live_mac_read_confirmed(monkeypatch, patched_settings):
    """US-205b: live MAC read via netns sysfs returns confirmed match."""
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    # PID is resolved fresh via ``docker inspect {{.State.Pid}}`` on every read.
    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 8888)

    calls: list[tuple[int, str]] = []

    def _read_iface_mac(pid: int, iface: str) -> str:
        calls.append((pid, iface))
        return "02:42:ac:11:00:05\n"

    service._read_iface_mac = _read_iface_mac

    result = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)

    assert result["state"] == "confirmed"
    assert result["runtime_type"] == "docker"
    assert result["live_mac"].lower() == "02:42:ac:11:00:05"
    # MAC is read inside the container's netns for eth{interface_index}.
    assert calls == [(8888, "eth0")]


def test_docker_live_mac_read_mismatch_multi_network(monkeypatch, patched_settings):
    """US-205b: per-iface netns read returns the correct NIC's MAC across multi-NIC nodes."""
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 8888)

    macs_by_iface = {
        "eth0": "02:42:ac:11:00:05",
        "eth1": "ff:ff:ff:ff:ff:ff",
    }

    def _read_iface_mac(pid: int, iface: str) -> str:
        return macs_by_iface[iface]

    service._read_iface_mac = _read_iface_mac

    result = service.read_live_mac("lab-live-docker", 5, 1, lab_data=_DOCKER_LAB_DATA)

    assert result["state"] == "mismatch"
    assert result["live_mac"].lower() == "ff:ff:ff:ff:ff:ff"
    assert result["planned_mac"] == "02:42:ac:22:00:05"


def test_docker_live_mac_read_unavailable_when_helper_fails(monkeypatch, patched_settings):
    """US-205b: helper failure (e.g. nsenter EPERM) degrades to unavailable, never raises."""
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 8888)

    def _read_iface_mac(pid: int, iface: str) -> str:
        raise RuntimeError("nsenter: failed to enter netns")

    service._read_iface_mac = _read_iface_mac

    result = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)

    assert result["state"] == "unavailable"
    assert "read-iface-mac" in (result["reason"] or "")


def test_docker_live_mac_does_not_parse_network_settings(monkeypatch, patched_settings):
    """US-205b regression: post-US-207 ``--network=none`` containers have an
    empty ``.NetworkSettings.Networks`` so live-MAC MUST come from sysfs via
    nsenter — parsing ``.NetworkSettings`` is forbidden because it would
    always return null and silently break Wave 4's MAC-mismatch detection.

    Note: ``docker inspect {{.State.Pid}}`` is now called on every read to
    refresh the container's kernel PID (codex critic finding); only the
    ``.NetworkSettings``-style inspect (``_docker_inspect`` hook) is forbidden.
    """
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 8888)

    def _inspect_must_not_be_called(*_args, **_kwargs):
        raise AssertionError(
            "_read_docker_live_mac must not parse .NetworkSettings post-US-207 "
            "(containers run with --network=none and .NetworkSettings.Networks "
            "is permanently empty)"
        )

    service._docker_inspect = _inspect_must_not_be_called

    def _read_iface_mac(pid: int, iface: str) -> str:
        assert pid == 8888
        assert iface == "eth0"
        return "02:42:ac:11:00:05"

    service._read_iface_mac = _read_iface_mac

    result = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)

    assert result["state"] == "confirmed"
    assert result["live_mac"].lower() == "02:42:ac:11:00:05"


def test_docker_live_mac_unavailable_when_runtime_pid_missing(monkeypatch, patched_settings):
    """US-205b: when ``docker inspect {{.State.Pid}}`` returns 0 (container
    exited / never ran) the live-MAC read must degrade to unavailable rather
    than passing pid=0 to nsenter.

    Codex critic follow-up: this also exercises the stale-PID guard on the
    fresh-inspect path (``_docker_container_pid`` returns 0 — read_iface_mac
    must NOT be invoked).
    """
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    # Freshly-inspected PID is 0 (container exited / not running).
    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 0)

    def _read_iface_mac_must_not_be_called(*_args, **_kwargs):
        raise AssertionError(
            "read_iface_mac must not be invoked when fresh inspect returns pid=0"
        )

    service._read_iface_mac = _read_iface_mac_must_not_be_called

    result = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)

    assert result["state"] == "unavailable"
    assert "pid" in (result["reason"] or "").lower()


def test_docker_live_mac_unavailable_when_helper_returns_empty(monkeypatch, patched_settings):
    """US-205b: empty stdout from helper (e.g. iface not yet attached) -> unavailable."""
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 8888)

    service._read_iface_mac = lambda pid, iface: "   \n"

    result = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)

    assert result["state"] == "unavailable"
    assert "empty" in (result["reason"] or "").lower()


def test_docker_live_mac_resolves_pid_freshly_on_every_read(monkeypatch, patched_settings):
    """US-205b codex critic finding: PID must be resolved via fresh
    ``docker inspect {{.State.Pid}}`` on every read — never from
    ``runtime["pid"]`` (captured once at start time).

    Docker restart policies are explicitly supported (see ``start_node`` step
    1333 — ``--restart unless-stopped``), so the kernel PID can change after
    ``docker restart`` / crash-restart / PID rollover.  Using the cached
    runtime PID would either read a stale netns or — worst case — inspect an
    unrelated process's namespace if the PID was reused.

    Two consecutive reads against the same runtime simulate a container
    restart by returning a different PID from ``_docker_container_pid``: each
    read must invoke the helper again and pass the latest PID to
    ``read_iface_mac``.
    """
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)

    pid_inspect_calls: list[tuple[str, str]] = []
    pid_sequence = iter([8888, 9999])

    def _fake_pid(docker_binary: str, container_name: str) -> int:
        pid_inspect_calls.append((docker_binary, container_name))
        return next(pid_sequence)

    monkeypatch.setattr(service, "_docker_container_pid", _fake_pid)

    iface_calls: list[tuple[int, str]] = []

    def _read_iface_mac(pid: int, iface: str) -> str:
        iface_calls.append((pid, iface))
        return "02:42:ac:11:00:05"

    service._read_iface_mac = _read_iface_mac

    # First read: fresh inspect returns pid=8888.
    r1 = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)
    # Second read: fresh inspect returns pid=9999 (simulated restart).
    r2 = service.read_live_mac("lab-live-docker", 5, 0, lab_data=_DOCKER_LAB_DATA)

    assert r1["state"] == "confirmed"
    assert r2["state"] == "confirmed"

    # Each read called _docker_container_pid exactly once (no caching).
    assert len(pid_inspect_calls) == 2, pid_inspect_calls
    # Container name plumbs through unchanged.
    assert all(call[1] == "nova-ve-lablivedocke-5" for call in pid_inspect_calls)

    # Each read passed the latest fresh PID to read_iface_mac (no stale value).
    assert iface_calls == [(8888, "eth0"), (9999, "eth0")]

    # The cached runtime["pid"] (8888) was never reused — proven by the
    # second read using 9999 even though _seed_docker_runtime stored 8888.
    assert service._registry[service._key("lab-live-docker", 5)]["pid"] == 8888


@pytest.mark.skipif(
    os.geteuid() != 0 or subprocess.run(
        ["sh", "-c", "command -v docker"], capture_output=True
    ).returncode != 0,
    reason=(
        "privileged integration test: requires root (for nsenter into a "
        "container netns) and a working docker CLI on PATH"
    ),
)
def test_docker_live_mac_privileged_against_real_network_none_container(
    monkeypatch, patched_settings, tmp_path
):
    """US-205b plan requirement (network-runtime-wiring.md:342): start a
    real ``alpine`` container with ``--network=none`` and exercise
    ``_read_docker_live_mac`` against it end-to-end.

    Containers started with ``--network=none`` have no ``eth0`` (the only
    in-netns iface is ``lo``), so the legitimate post-US-207 outcome is that
    the function returns ``unavailable`` rather than a stale string.  We
    cross-check by entering the container netns directly with ``nsenter``
    and confirming ``ip`` finds no ``eth0`` there.
    """
    container_name = f"nova-ve-test-us205b-{secrets.token_hex(4)}"
    run = subprocess.run(
        [
            "docker", "run", "-d", "--rm",
            "--network=none",
            "--name", container_name,
            "alpine", "sleep", "60",
        ],
        capture_output=True, text=True,
    )
    if run.returncode != 0:
        pytest.skip(f"docker run failed (no docker daemon?): {run.stderr.strip()}")
    container_id = run.stdout.strip()
    try:
        pid_inspect = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Pid}}", container_name],
            capture_output=True, text=True, check=True,
        )
        real_pid = int(pid_inspect.stdout.strip())
        assert real_pid > 0

        # Cross-check via nsenter: --network=none means no eth0.  Ask ``ip``:
        # with only the netns entered, /sys is still the host's.
        nsenter = subprocess.run(
            ["nsenter", "-t", str(real_pid), "-n", "ip", "link", "show", "dev", "eth0"],
            capture_output=True, text=True,
        )
        assert nsenter.returncode != 0, (
            f"--network=none container unexpectedly has eth0: {nsenter.stdout!r}"
        )

        service = NodeRuntimeService()
        # Seed a runtime with a deliberately stale (and wrong) cached pid to
        # prove the function does NOT read it; only fresh docker inspect.
        runtime = {
            "lab_id": "lab-live-real",
            "node_id": 7,
            "kind": "docker",
            "name": "alpine-real",
            "console": "telnet",
            "console_port": 22000,
            "container_name": container_name,
            "container_id": container_id,
            "pid": 1,  # deliberately wrong / stale — must be ignored
            "pid_create_time": 0.0,
            "work_dir": str(tmp_path),
            "stdout_log": str(tmp_path / "stdout.log"),
            "stderr_log": str(tmp_path / "stderr.log"),
            "command": [],
            "network_names": [],
            "started_at": 1.0,
        }
        service._registry[service._key("lab-live-real", 7)] = runtime

        lab_data = {
            "schema": 2,
            "id": "lab-live-real",
            "meta": {"name": "live-real"},
            "viewport": {"x": 0, "y": 0, "zoom": 1.0},
            "nodes": {
                "7": {
                    "id": 7,
                    "name": "alpine-real",
                    "type": "docker",
                    "image": "alpine",
                    "console": "telnet",
                    "cpu": 1,
                    "ram": 256,
                    "ethernet": 1,
                    "interfaces": [
                        {
                            "index": 0,
                            "name": "eth0",
                            "planned_mac": "02:42:ac:11:00:07",
                            "port_position": None,
                            "network_id": 1,
                        },
                    ],
                }
            },
            "networks": {
                "1": {"id": 1, "name": "lab-link", "type": "linux_bridge",
                      "visibility": True, "implicit": False, "config": {}},
            },
            "links": [],
            "defaults": {"link_style": "orthogonal"},
        }

        result = service.read_live_mac("lab-live-real", 7, 0, lab_data=lab_data)

        # --network=none -> no eth0 inside the netns -> function must report
        # unavailable, not a stale or fabricated MAC.
        assert result["state"] == "unavailable", result
        assert result["live_mac"] is None, result
        assert result["runtime_type"] == "docker"
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            capture_output=True, text=True,
        )


def test_iol_and_dynamips_return_unavailable(patched_settings):
    service = NodeRuntimeService()

    for runtime_type in ("iol", "dynamips"):
        lab_data = {
            "schema": 2,
            "id": f"lab-{runtime_type}",
            "meta": {"name": runtime_type},
            "viewport": {"x": 0, "y": 0, "zoom": 1.0},
            "nodes": {
                "9": {
                    "id": 9,
                    "name": f"{runtime_type}-node",
                    "type": runtime_type,
                    "image": "ignored",
                    "console": "telnet",
                    "cpu": 1,
                    "ram": 256,
                    "ethernet": 1,
                    "interfaces": [
                        {
                            "index": 0,
                            "name": "e0/0",
                            "planned_mac": "aa:bb:cc:dd:ee:09",
                            "port_position": None,
                            "network_id": 0,
                        }
                    ],
                }
            },
            "networks": {},
            "links": [],
            "defaults": {"link_style": "orthogonal"},
        }

        result = service.read_live_mac(f"lab-{runtime_type}", 9, 0, lab_data=lab_data)
        assert result["state"] == "unavailable"
        assert result["runtime_type"] == runtime_type
        assert result["reason"] == f"{runtime_type} live-mac read is not supported"


def test_iol_start_uses_isolated_launcher_identity_and_tap_wiring(
    monkeypatch, patched_settings
):
    from app.services import host_net
    from app.services.runtime.iol import IolRecord

    image_dir = patched_settings.IMAGES_DIR / "iol" / "i86bi-linux-l3"
    image_dir.mkdir(parents=True)
    image_path = image_dir / "i86bi-linux-l3.bin"
    image_path.write_text("fake-iol")

    lab_data = {
        "schema": 2,
        "id": "lab-iol-runtime",
        "meta": {"name": "iol"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "7": {
                "id": 7,
                "name": "iol-7",
                "type": "iol",
                "image": "i86bi-linux-l3",
                "console": "telnet",
                "ram": 512,
                "ethernet": 2,
                "interfaces": [
                    {"index": 0, "name": "e0/0", "network_id": 1},
                    {"index": 1, "name": "e0/1", "network_id": 2},
                ],
            }
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "net-a",
                "type": "linux_bridge",
                "runtime": {"bridge_name": "br-a", "driver": "linux_bridge"},
            },
            "2": {
                "id": 2,
                "name": "net-b",
                "type": "linux_bridge",
                "runtime": {"bridge_name": "br-b", "driver": "linux_bridge"},
            },
        },
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    calls: dict[str, list] = {
        "bridge_exists": [],
        "tap_add": [],
        "link_master_any": [],
        "link_up": [],
        "runtime_pids": [],
    }
    monkeypatch.setattr(
        host_net,
        "bridge_exists",
        lambda bridge: calls["bridge_exists"].append(bridge) or True,
    )
    monkeypatch.setattr(
        host_net, "tap_name", lambda lab_id, node_id, iface: f"tap-{node_id}-{iface}"
    )
    monkeypatch.setattr(host_net, "tap_exists", lambda tap: False)
    monkeypatch.setattr(host_net, "tap_add", lambda tap: calls["tap_add"].append(tap))
    monkeypatch.setattr(
        host_net,
        "link_master_any",
        lambda tap, bridge, driver=None: calls["link_master_any"].append(
            (tap, bridge, driver)
        ),
    )
    monkeypatch.setattr(host_net, "link_up", lambda tap: calls["link_up"].append(tap))
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 777.0,
            cpu_percent=lambda interval=0.0: 0.0,
            memory_info=lambda: SimpleNamespace(rss=0),
            is_running=lambda: True,
            status=lambda: "sleeping",
        ),
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.runtime_pids.register",
        lambda pid, kind, lab_id, node_id: calls["runtime_pids"].append(
            (pid, kind, lab_id, node_id)
        ),
    )

    captured: dict[str, object] = {}

    def fake_start_node(**kwargs):
        kwargs["prepare_attachments"]()
        captured.update(kwargs)
        for attachment in kwargs["attachments"]:
            kwargs["tap_factory"](
                int(attachment["interface_index"]),
                attachment["bridge_name"],
                attachment.get("driver"),
            )
        return IolRecord(
            lab_id=kwargs["lab_id"],
            node_id=kwargs["node_id"],
            application_id=101,
            bridge_id=613,
            iol_bridge_name="nve-iol-test",
            image_path=image_path,
            work_dir=kwargs["work_dir"],
            console_port=kwargs["console_port"],
            pid=9007,
            pid_create_time=777.0,
            command=[str(image_path), "101"],
            stdout_log=kwargs["work_dir"] / "stdout.log",
            stderr_log=kwargs["work_dir"] / "stderr.log",
            tap_names=["tap-7-0", "tap-7-1"],
            ubridge_pid=9008,
            ubridge_port=19008,
            ubridge_bridges=["nve-iol-test", "nve-iolp-test-0", "nve-iolp-test-1"],
            udp_ports=[20000, 20001, 20002, 20003],
        )

    monkeypatch.setattr(
        "app.services.runtime.iol.IolLauncher.start_node",
        staticmethod(fake_start_node),
    )

    runtime = NodeRuntimeService().start_node(lab_data, 7)

    assert runtime["kind"] == "iol"
    assert runtime["application_id"] == 101
    assert runtime["bridge_id"] == 613
    assert runtime["tap_names"] == ["tap-7-0", "tap-7-1"]
    assert captured["images_root"] == patched_settings.IMAGES_DIR / "iol"
    assert [a["bridge_name"] for a in captured["attachments"]] == ["br-a", "br-b"]
    assert calls["bridge_exists"] == ["br-a", "br-b"]
    assert calls["tap_add"] == ["tap-7-0", "tap-7-1"]
    assert calls["link_master_any"] == [
        ("tap-7-0", "br-a", "linux_bridge"),
        ("tap-7-1", "br-b", "linux_bridge"),
    ]
    assert calls["runtime_pids"] == [(9007, "iol", "lab-iol-runtime", 7)]


def _direct_link_iol_lab(network: dict) -> dict:
    """An IOL node whose e0/0 is wired to network 3 (a direct link's network)."""
    return {
        "schema": 2,
        "id": "lab-direct-link",
        "meta": {"name": "direct"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "4": {
                "id": 4,
                "name": "IOL-2",
                "type": "iol",
                "image": "i86bi-linux-l3",
                "console": "telnet",
                "ram": 512,
                "ethernet": 1,
                "interfaces": [{"index": 0, "name": "e0/0"}],
            },
            "1": {
                "id": 1,
                "name": "alpine-n1",
                "type": "docker",
                "image": "alpine:latest",
                "interfaces": [{"index": 0, "name": "eth0"}],
            },
        },
        "networks": {"3": {"id": 3, **network}},
        "links": [
            {"id": "lnk_008", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 3}},
            {"id": "lnk_009", "from": {"node_id": 4, "interface_index": 0}, "to": {"network_id": 3}},
        ],
        "defaults": {"link_style": "orthogonal"},
    }


# Shape create_link writes for a node-to-node link whose endpoints are both
# stopped: implicit, hidden, and no ``runtime`` block because no bridge was made.
_IMPLICIT_NETWORK_NO_RUNTIME = {
    "name": "",
    "type": "linux_bridge",
    "visibility": False,
    "implicit": True,
    "config": {},
}


def _patch_iol_start(
    monkeypatch,
    patched_settings,
    present: set[str],
    bridge_add=None,
    up: set[str] | None = None,
    fingerprint: str = "absent",
):
    """Stub host_net and the IOL launcher; return the recorded helper calls.

    ``present`` holds bridges that exist, ``up`` those that are admin-up and
    ``fingerprint`` is what ``bridge_fingerprint_check`` reports.
    """
    from app.services import host_net
    from app.services.runtime.iol import IolRecord

    image_dir = patched_settings.IMAGES_DIR / "iol" / "i86bi-linux-l3"
    image_dir.mkdir(parents=True)
    image_path = image_dir / "i86bi-linux-l3.bin"
    image_path.write_text("fake-iol")

    up = set() if up is None else up
    calls: dict[str, list] = {
        "bridge_add": [],
        "fingerprint": [],
        "link_up": [],
        "link_master_any": [],
        "launched": [],
    }

    def fake_link_up(name):
        calls["link_up"].append(name)
        up.add(name)

    def fake_bridge_add(name):
        calls["bridge_add"].append(name)
        if bridge_add is not None:
            bridge_add(name)
        present.add(name)

    monkeypatch.setattr(host_net, "bridge_exists", lambda name: name in present)
    monkeypatch.setattr(host_net, "bridge_add", fake_bridge_add)
    monkeypatch.setattr(
        host_net,
        "bridge_fingerprint_write",
        lambda name, lab_id, network_id: calls["fingerprint"].append((name, lab_id, network_id)),
    )
    monkeypatch.setattr(
        host_net, "bridge_fingerprint_check", lambda name, lab_id, network_id: fingerprint
    )
    monkeypatch.setattr(
        host_net, "link_state", lambda name: (name in present, None, name in up)
    )
    monkeypatch.setattr(host_net, "link_up", fake_link_up)
    monkeypatch.setattr(host_net, "tap_name", lambda lab_id, node_id, iface: f"tap-{node_id}-{iface}")
    monkeypatch.setattr(host_net, "tap_exists", lambda tap: False)
    monkeypatch.setattr(host_net, "tap_add", lambda tap: None)
    monkeypatch.setattr(
        host_net,
        "link_master_any",
        lambda tap, bridge, driver=None: calls["link_master_any"].append((tap, bridge)),
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 777.0,
            cpu_percent=lambda interval=0.0: 0.0,
            memory_info=lambda: SimpleNamespace(rss=0),
            is_running=lambda: True,
            status=lambda: "sleeping",
        ),
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.runtime_pids.register",
        lambda pid, kind, lab_id, node_id: None,
    )

    def fake_start_node(**kwargs):
        kwargs["prepare_attachments"]()
        calls["launched"].append([a["bridge_name"] for a in kwargs["attachments"]])
        for attachment in kwargs["attachments"]:
            kwargs["tap_factory"](
                int(attachment["interface_index"]),
                attachment["bridge_name"],
                attachment.get("driver"),
            )
        return IolRecord(
            lab_id=kwargs["lab_id"],
            node_id=kwargs["node_id"],
            application_id=101,
            bridge_id=613,
            iol_bridge_name="nve-iol-test",
            image_path=image_path,
            work_dir=kwargs["work_dir"],
            console_port=kwargs["console_port"],
            pid=9007,
            pid_create_time=777.0,
            command=[str(image_path), "101"],
            stdout_log=kwargs["work_dir"] / "stdout.log",
            stderr_log=kwargs["work_dir"] / "stderr.log",
            tap_names=["tap-4-0"],
            ubridge_pid=9008,
            ubridge_port=19008,
            ubridge_bridges=["nve-iol-test", "nve-iolp-test-0"],
            udp_ports=[20000, 20001],
        )

    monkeypatch.setattr(
        "app.services.runtime.iol.IolLauncher.start_node",
        staticmethod(fake_start_node),
    )
    return calls


def test_start_creates_missing_bridge_for_direct_link_between_stopped_nodes(
    monkeypatch, patched_settings, _us203_instance_id
):
    """A node-to-node link drawn while both endpoints were stopped has no
    bridge yet; starting either endpoint must create it instead of failing."""
    from app.services import host_net

    lab_data = _direct_link_iol_lab(dict(_IMPLICIT_NETWORK_NO_RUNTIME))
    bridge = host_net.bridge_name("lab-direct-link", 3)
    calls = _patch_iol_start(monkeypatch, patched_settings, present=set())

    runtime = NodeRuntimeService().start_node(lab_data, 4)

    assert runtime["kind"] == "iol"
    assert calls["bridge_add"] == [bridge]
    assert calls["fingerprint"] == [(bridge, "lab-direct-link", 3)]
    assert bridge in calls["link_up"]
    assert calls["launched"] == [[bridge]]
    assert calls["link_master_any"] == [("tap-4-0", bridge)]


def _already_exists(name):
    from app.services import host_net

    raise host_net.HostNetEEXIST(f"{name} exists")


@pytest.mark.parametrize("fingerprint, writes", [("match", 0), ("absent", 1)])
def test_start_adopts_direct_link_bridge_that_appeared_unclaimed_or_ours(
    monkeypatch, patched_settings, _us203_instance_id, fingerprint, writes
):
    """bridge_add hitting EEXIST reuses the bridge when its fingerprint is
    ours or missing, claiming it in the missing case."""
    from app.services import host_net

    lab_data = _direct_link_iol_lab(dict(_IMPLICIT_NETWORK_NO_RUNTIME))
    bridge = host_net.bridge_name("lab-direct-link", 3)
    calls = _patch_iol_start(
        monkeypatch,
        patched_settings,
        present=set(),
        bridge_add=_already_exists,
        fingerprint=fingerprint,
    )

    NodeRuntimeService().start_node(lab_data, 4)

    assert calls["bridge_add"] == [bridge]
    assert len(calls["fingerprint"]) == writes
    assert bridge in calls["link_up"]
    assert calls["launched"] == [[bridge]]


def test_start_refuses_direct_link_bridge_owned_by_another_lab(
    monkeypatch, patched_settings, _us203_instance_id
):
    lab_data = _direct_link_iol_lab(dict(_IMPLICIT_NETWORK_NO_RUNTIME))
    calls = _patch_iol_start(
        monkeypatch,
        patched_settings,
        present=set(),
        bridge_add=_already_exists,
        fingerprint="mismatch",
    )

    with pytest.raises(NodeRuntimeError, match="belongs to another lab"):
        NodeRuntimeService().start_node(lab_data, 4)

    assert calls["fingerprint"] == []
    assert calls["launched"] == []


def test_start_raises_admin_down_direct_link_bridge(
    monkeypatch, patched_settings, _us203_instance_id
):
    """An implicit bridge left down by an earlier partial failure is brought
    up rather than skipped, so its ports forward."""
    from app.services import host_net

    lab_data = _direct_link_iol_lab(dict(_IMPLICIT_NETWORK_NO_RUNTIME))
    bridge = host_net.bridge_name("lab-direct-link", 3)
    calls = _patch_iol_start(monkeypatch, patched_settings, present={bridge})

    NodeRuntimeService().start_node(lab_data, 4)

    assert calls["bridge_add"] == []
    assert calls["link_up"][0] == bridge
    assert calls["launched"] == [[bridge]]


def test_start_wraps_direct_link_bridge_failure(
    monkeypatch, patched_settings, _us203_instance_id
):
    from app.services import host_net

    def refused(name):
        raise host_net.HostNetError("helper refused")

    lab_data = _direct_link_iol_lab(dict(_IMPLICIT_NETWORK_NO_RUNTIME))
    calls = _patch_iol_start(
        monkeypatch, patched_settings, present=set(), bridge_add=refused
    )

    with pytest.raises(NodeRuntimeError, match="helper refused"):
        NodeRuntimeService().start_node(lab_data, 4)

    assert calls["launched"] == []


def test_start_creates_missing_bridge_for_promoted_direct_link_network(
    monkeypatch, patched_settings, _us203_instance_id
):
    """A third endpoint or a rename promotes an implicit network without
    creating its bridge; a plain bridge with no DHCP is still rebuilt."""
    from app.services import host_net

    lab_data = _direct_link_iol_lab(
        {
            "name": "bridge-3",
            "type": "linux_bridge",
            "visibility": True,
            "implicit": False,
            "config": {},
        }
    )
    bridge = host_net.bridge_name("lab-direct-link", 3)
    calls = _patch_iol_start(monkeypatch, patched_settings, present=set())

    NodeRuntimeService().start_node(lab_data, 4)

    assert calls["bridge_add"] == [bridge]
    assert calls["fingerprint"] == [(bridge, "lab-direct-link", 3)]
    assert calls["launched"] == [[bridge]]


@pytest.mark.parametrize(
    "network",
    [
        {
            "name": "nat",
            "type": "nat_cloud",
            "config": {"cidr": "10.255.0.0/24", "gateway": "10.255.0.1"},
            "runtime": {"driver": "nat_cloud"},
        },
        {
            "name": "lan",
            "type": "linux_bridge",
            "config": {
                "cidr": "10.9.0.0/24",
                "gateway": "10.9.0.1",
                "dhcp": True,
                "dhcp_server": "10.9.0.2",
                "dhcp_start": "10.9.0.100",
                "dhcp_end": "10.9.0.200",
            },
        },
        {"name": "shared", "type": "linux_bridge", "shared": True, "config": {}},
    ],
    ids=["nat-cloud", "dhcp-bridge", "shared-bridge"],
)
def test_start_does_not_create_missing_bridge_with_more_host_state(
    monkeypatch, patched_settings, _us203_instance_id, network
):
    """Networks with DHCP, NAT or cross-lab state are owned by the lab-open
    reconciliation, so a missing bridge is an error, never a bridge_add."""
    from app.services.cloud_inventory_service import bridge_dhcp_enabled
    from app.services.node_runtime_service import _bridge_only_network

    record = {"id": 3, "visibility": True, "implicit": False, **network}
    assert not _bridge_only_network(record)
    if network["name"] == "lan":
        assert bridge_dhcp_enabled(record)
    lab_data = _direct_link_iol_lab({"visibility": True, "implicit": False, **network})
    calls = _patch_iol_start(monkeypatch, patched_settings, present=set())

    with pytest.raises(NodeRuntimeError, match="reopen the lab"):
        NodeRuntimeService().start_node(lab_data, 4)

    assert calls["bridge_add"] == []
    assert calls["launched"] == []


# ---------------------------------------------------------------------------
# US-204: hot-attach Docker on links[] create
# ---------------------------------------------------------------------------


def _us204_lab_data() -> dict:
    """Two-network lab: alpine-a starts with one interface on net 1; the
    hot-attach tests add a second interface on net 2.

    Bridge names are derived from ``host_net.bridge_name`` so they match
    what the runtime computes under the active ``_us203_instance_id``
    fixture (instance_id=test-instance-203 → blake2b → 16-bit suffix).
    """
    from app.services import host_net as host_net_module

    bridge_one = host_net_module.bridge_name("lab-204", 1)
    bridge_two = host_net_module.bridge_name("lab-204", 2)
    return {
        "schema": 2,
        "id": "lab-204",
        "meta": {"name": "us204"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-a",
                "type": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 2,
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None},
                    {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None},
                ],
            }
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lab-link",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": bridge_one},
            },
            "2": {
                "id": 2,
                "name": "lab-mgmt",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": bridge_two},
            },
        },
        "links": [
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            }
        ],
        "defaults": {"link_style": "orthogonal"},
    }


def _us204_docker_run_factory(containers: dict[str, dict[str, object]]):
    """Returns a fake ``subprocess.run`` that mimics the docker daemon:
    handles ``docker run``, ``docker inspect``, ``docker stop``, ``docker rm``.

    All four hot-attach tests start one container then mutate that container
    map across calls.
    """

    def fake_run(cmd, capture_output=False, text=False, **_kwargs):
        if os.path.basename(cmd[0]) != "docker":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        args = cmd[3:] if len(cmd) > 2 and cmd[1] == "--host" else cmd[1:]
        if args[0] == "run":
            container_name = args[args.index("--name") + 1]
            containers[container_name] = {
                "running": True,
                "pid": 7000 + len(containers),
            }
            return SimpleNamespace(returncode=0, stdout=f"{container_name}-cid\n", stderr="")
        if args[:2] == ["inspect", "-f"]:
            template = args[2]
            container_name = args[3]
            container = containers.get(container_name)
            if not container:
                return SimpleNamespace(returncode=1, stdout="", stderr="missing")
            if template == "{{.State.Pid}}":
                return SimpleNamespace(returncode=0, stdout=f"{container['pid']}\n", stderr="")
            if template == "{{.State.Running}}":
                return SimpleNamespace(
                    returncode=0,
                    stdout=("true" if container["running"] else "false") + "\n",
                    stderr="",
                )
            if template == "{{json .}}":
                return SimpleNamespace(returncode=0, stdout=json.dumps({"State": {"Running": container["running"], "Pid": container["pid"]}, "HostConfig": {"NetworkMode": "none"}}), stderr="")
            if template == "{{.Id}}":
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"{container_name}-cid\n",
                    stderr="",
                )
        if args[0] == "stop":
            container_name = args[-1]
            if container_name in containers:
                containers[container_name]["running"] = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "rm":
            container_name = args[-1]
            containers.pop(container_name, None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run


def test_docker_start_removes_stale_exited_same_name_container(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    lab = _us204_lab_data()
    container_name = "nova-ve-lab204-1"
    containers: dict[str, dict[str, object]] = {
        container_name: {"running": False, "pid": 7000}
    }
    recorded: list[list[str]] = []
    fake_run = _us204_docker_run_factory(containers)

    def recording_run(cmd, capture_output=False, text=False, **kwargs):
        recorded.append(list(cmd))
        return fake_run(cmd, capture_output=capture_output, text=text, **kwargs)

    _mock_runtime_binaries(monkeypatch)
    _us203_helper_mock(
        monkeypatch,
        present_bridges={lab["networks"]["1"]["runtime"]["bridge_name"]},
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.sweep_node_host_ifaces",
        lambda _lab_id, _node_id: None,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **_kwargs: 8123,
    )
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", recording_run)

    runtime = NodeRuntimeService().start_node(lab, 1)

    docker_ops = [
        call[3] for call in recorded
        if len(call) > 3 and call[0] == "docker" and call[1] == "--host"
    ]
    assert "rm" in docker_ops
    assert "run" in docker_ops
    assert docker_ops.index("rm") < docker_ops.index("run")
    assert containers[container_name]["running"] is True
    assert runtime["container_name"] == container_name


def test_docker_start_reconciles_running_same_name_container(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    lab = _us204_lab_data()
    container_name = "nova-ve-lab204-1"
    containers: dict[str, dict[str, object]] = {
        container_name: {"running": True, "pid": 7000}
    }
    recorded: list[list[str]] = []
    fake_run = _us204_docker_run_factory(containers)

    def recording_run(cmd, capture_output=False, text=False, **kwargs):
        recorded.append(list(cmd))
        return fake_run(cmd, capture_output=capture_output, text=text, **kwargs)

    _mock_runtime_binaries(monkeypatch)
    _us203_helper_mock(
        monkeypatch,
        present_bridges={lab["networks"]["1"]["runtime"]["bridge_name"]},
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **_kwargs: 8123,
    )
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", recording_run)

    runtime = NodeRuntimeService().start_node(lab, 1)

    docker_ops = [
        call[3] for call in recorded
        if len(call) > 3 and call[0] == "docker" and call[1] == "--host"
    ]
    assert "run" not in docker_ops
    assert runtime["container_name"] == container_name
    assert runtime["pid"] == 7000
    assert runtime["container_id"] == f"{container_name}-cid"
    assert runtime["console_proxy_pid"] == 8123
    assert runtime["reconciled_from_host"] is True
    assert NodeRuntimeService().start_node(lab, 1)["container_name"] == container_name


# ---------------------------------------------------------------------------
# US-287: opt-in per-lab management attachment (mgmt0)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("output,expected", [
    ('{"State":{"Running":true,"Pid":123},"HostConfig":{"NetworkMode":"bridge"}}', "bridge"),
    ('{"State":{"Running":true,"Pid":123},"HostConfig":{"NetworkMode":"none"}}', "none"),
    ('{"State":{"Running":false}}', None),
])
def test_docker_network_state_inspects_host_mode(monkeypatch, patched_settings, output, expected):
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", lambda self, name: "docker")
    calls = []
    def inspect(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=output, stderr="")
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", inspect)
    state = NodeRuntimeService().docker_network_state("lab", 1)
    assert (state["network_mode"] if state else None) == expected
    assert calls[0][-1] == "nova-ve-lab-1"
    assert all("State.Pid" not in arg for arg in calls[0])


def test_docker_inspection_distinguishes_missing_from_errors(monkeypatch, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeError
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", lambda self, name: "docker")
    service = NodeRuntimeService()
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="Error: No such object: test"))
    assert service.docker_network_state("lab", 1) is None
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="Cannot connect to daemon"))
    with pytest.raises(NodeRuntimeError, match="Could not inspect"):
        service.docker_network_state("lab", 1)
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("docker", 5)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", timeout)
    with pytest.raises(NodeRuntimeError, match="Could not inspect"):
        service.docker_network_state("lab", 1)


def test_unregistered_legacy_stop_does_not_mutate_candidate(monkeypatch, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeError
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_runtime_record", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "docker_network_state", lambda *args, **kwargs: {"container_name": "nova-ve-lab-1", "network_mode": "bridge"})
    monkeypatch.setattr(service, "_stop_docker_runtime", lambda *args: pytest.fail("must not stop unverified container"))
    with pytest.raises(NodeRuntimeError, match="Verify its ownership"):
        service.stop_node({"id": "lab", "nodes": {"1": {"id": 1, "name": "old", "type": "docker"}}}, 1)


def test_legacy_container_is_not_adopted_or_given_a_proxy(monkeypatch, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeError
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_resolve_binary", lambda name: "docker")
    monkeypatch.setattr(service, "_docker_container_running_by_name", lambda *args: True)
    monkeypatch.setattr(service, "docker_network_state", lambda *args: {"container_name": "nova-ve-lab-1", "network_mode": "bridge", "pid": 456})
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.register", lambda *args: pytest.fail("must not register legacy container"))
    monkeypatch.setattr("app.services.host_net.console_proxy_start", lambda **kwargs: pytest.fail("must not start proxy"))
    lab = {"id": "lab", "nodes": {"1": {"id": 1, "name": "old", "type": "docker"}}}
    with pytest.raises(NodeRuntimeError, match="legacy networking"):
        service.start_node(lab, 1)


def _us287_mgmt_lab() -> dict:
    """``_us204_lab_data`` with ``mgmt_access`` opted in on alpine-a."""
    lab = _us204_lab_data()
    lab["nodes"]["1"]["extras"] = {"mgmt_access": "true"}
    return lab


def _us287_start(
    monkeypatch,
    patched_settings,
    *,
    lab: dict,
    present_bridges: set[str],
    ipv4_addrs: "list[tuple[str, str]] | None" = None,
    containers: "dict[str, dict[str, object]] | None" = None,
) -> "tuple[dict, dict, dict[str, dict[str, object]]]":
    """Boot alpine-a via the US-203 path with the shared helper mock.

    Returns ``(runtime, helper_calls, containers)``.
    """
    containers = containers if containers is not None else {}
    helper_calls = _us203_helper_mock(
        monkeypatch,
        present_bridges=present_bridges,
        ipv4_addrs=ipv4_addrs,
    )
    _mock_runtime_binaries(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.sweep_node_host_ifaces",
        lambda _lab_id, _node_id: None,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **_kwargs: 8123,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _us204_docker_run_factory(containers),
    )

    runtime = NodeRuntimeService().start_node(lab, 1)
    return runtime, helper_calls, containers


def test_docker_start_mgmt_access_off_by_default(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    """Without ``mgmt_access`` the start path is byte-identical to US-203:
    no mgmt bridge, no extra veth, no runtime-record mgmt block."""
    from app.services import host_net as host_net_module

    lab = _us204_lab_data()
    bridge_one = lab["networks"]["1"]["runtime"]["bridge_name"]

    runtime, helper_calls, _containers = _us287_start(
        monkeypatch,
        patched_settings,
        lab=lab,
        present_bridges={bridge_one},
        ipv4_addrs=[("eth0", "10.0.0.15/24")],
    )

    assert runtime["mgmt"] is None
    assert helper_calls["bridge_add"] == []
    assert helper_calls["bridge_addr_add"] == []
    assert helper_calls["addr_add_in_netns"] == []
    mgmt_host_end = host_net_module.mgmt_veth_host_name("lab-204", 1)
    assert mgmt_host_end not in runtime["veth_host_ends"]


def test_docker_start_mgmt_access_attaches_mgmt0(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    """Opt-in: per-lab mgmt bridge created + addressed, mgmt0 attached with
    a host-assigned static IP, and the runtime record carries the block."""
    from app.services import host_net as host_net_module

    lab = _us287_mgmt_lab()
    bridge_one = lab["networks"]["1"]["runtime"]["bridge_name"]
    mgmt_bridge = host_net_module.mgmt_bridge_name("lab-204")
    host_end = host_net_module.mgmt_veth_host_name("lab-204", 1)
    peer_end = host_net_module.mgmt_veth_peer_name("lab-204", 1)
    subnet_octet = host_net_module.mgmt_subnet_candidates("lab-204")[0]

    runtime, helper_calls, _containers = _us287_start(
        monkeypatch,
        patched_settings,
        lab=lab,
        present_bridges={bridge_one},
        ipv4_addrs=[("eth0", "10.0.0.15/24")],
    )

    assert helper_calls["bridge_add"] == [mgmt_bridge]
    assert helper_calls["bridge_addr_add"] == [
        (mgmt_bridge, f"172.16.{subnet_octet}.1/24")
    ]
    assert (host_end, peer_end) in helper_calls["veth_pair_add"]
    assert (host_end, mgmt_bridge) in helper_calls["link_master"]
    assert (runtime["pid"], peer_end, "mgmt0") in helper_calls["link_set_name_in_netns"]
    assert (runtime["pid"], "mgmt0", f"172.16.{subnet_octet}.2/24") in helper_calls["addr_add_in_netns"]
    assert (runtime["pid"], "mgmt0") in helper_calls["addr_up_in_netns"]
    assert runtime["mgmt"] == {
        "iface": "mgmt0",
        "bridge_name": mgmt_bridge,
        "gateway_cidr": f"172.16.{subnet_octet}.1/24",
        "container_ip": f"172.16.{subnet_octet}.2/24",
        "host_end": host_end,
    }
    assert host_end in runtime["veth_host_ends"]
    # Lab interface naming is untouched: eth0 stays interface slot 0.
    eth0_end = host_net_module.veth_host_name("lab-204", 1, 0)
    assert eth0_end in runtime["veth_host_ends"]


def test_docker_start_mgmt_bridge_reuses_existing_subnet(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    """An existing mgmt bridge keeps its already-assigned gateway — subnet
    stays stable across restarts, no bridge_add/addr churn."""
    from app.services import host_net as host_net_module

    lab = _us287_mgmt_lab()
    bridge_one = lab["networks"]["1"]["runtime"]["bridge_name"]
    mgmt_bridge = host_net_module.mgmt_bridge_name("lab-204")

    runtime, helper_calls, _containers = _us287_start(
        monkeypatch,
        patched_settings,
        lab=lab,
        present_bridges={bridge_one, mgmt_bridge},
        ipv4_addrs=[("eth0", "10.0.0.15/24"), (mgmt_bridge, "172.16.9.1/24")],
    )

    assert helper_calls["bridge_add"] == []
    assert helper_calls["bridge_addr_add"] == []
    assert runtime["mgmt"]["gateway_cidr"] == "172.16.9.1/24"
    assert runtime["mgmt"]["container_ip"] == "172.16.9.2/24"


def test_docker_start_mgmt_subnet_collision_picks_next_candidate(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    """If another host interface already owns the derived /24, the next
    candidate octet is used instead."""
    from app.services import host_net as host_net_module

    lab = _us287_mgmt_lab()
    bridge_one = lab["networks"]["1"]["runtime"]["bridge_name"]
    mgmt_bridge = host_net_module.mgmt_bridge_name("lab-204")
    subnet_octet = host_net_module.mgmt_subnet_candidates("lab-204")[0]
    clash_cidr = f"172.16.{subnet_octet}.77/24"

    runtime, helper_calls, _containers = _us287_start(
        monkeypatch,
        patched_settings,
        lab=lab,
        present_bridges={bridge_one},
        ipv4_addrs=[("eth0", "10.0.0.15/24"), ("br-host", clash_cidr)],
    )

    assert helper_calls["bridge_addr_add"] == [
        (mgmt_bridge, f"172.16.{(subnet_octet + 1) % 256}.1/24")
    ]
    assert runtime["mgmt"]["gateway_cidr"] == f"172.16.{(subnet_octet + 1) % 256}.1/24"
    assert runtime["mgmt"]["container_ip"] == f"172.16.{(subnet_octet + 1) % 256}.2/24"


def test_docker_start_mgmt_attach_failure_rolls_back(
    monkeypatch,
    patched_settings,
    _us203_instance_id,
):
    """A failure mid-mgmt-attach rolls back exactly like a lab-interface
    failure: container removed, mgmt host end swept."""
    from app.services import host_net as host_net_module

    lab = _us287_mgmt_lab()
    bridge_one = lab["networks"]["1"]["runtime"]["bridge_name"]
    mgmt_bridge = host_net_module.mgmt_bridge_name("lab-204")
    host_end = host_net_module.mgmt_veth_host_name("lab-204", 1)
    container_name = "nova-ve-lab204-1"

    def failing_addr_add(_pid: int, _iface: str, _cidr: str) -> None:
        raise host_net_module.HostNetError("addr-add-in-netns failed")

    containers: dict[str, dict[str, object]] = {}
    helper_calls = _us203_helper_mock(
        monkeypatch,
        present_bridges={bridge_one},
        ipv4_addrs=[("eth0", "10.0.0.15/24")],
    )
    _mock_runtime_binaries(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.sweep_node_host_ifaces",
        lambda _lab_id, _node_id: None,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.addr_add_in_netns",
        failing_addr_add,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **_kwargs: 8123,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _us204_docker_run_factory(containers),
    )

    with pytest.raises(host_net_module.HostNetError):
        NodeRuntimeService().start_node(lab, 1)

    # Container torn down and the mgmt host end swept by the rollback path.
    assert container_name not in containers
    swept = {call["name"] for call in helper_calls["link_del"]}
    assert host_end in swept
    # The mgmt bridge (created in step 1b) intentionally survives so the
    # next start reuses its subnet — same lifecycle as network bridges.


# #332: ids are never reused, so two nodes of a lab can fold to one mgmt0 octet


def _us332_mgmt_lab(*node_ids: int) -> dict:
    """Docker nodes with ``mgmt_access`` on, each with one interface on net 1."""
    from app.services import host_net as host_net_module

    bridge = host_net_module.bridge_name("lab-204", 1)
    return {
        "schema": 2,
        "id": "lab-204",
        "meta": {"name": "us332"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            str(node_id): {
                "id": node_id,
                "name": f"mgmt-{node_id}",
                "type": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "extras": {"mgmt_access": "true"},
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None},
                ],
            }
            for node_id in node_ids
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lab-link",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": bridge},
            }
        },
        "links": [
            {
                "id": f"lnk_{index + 1:03d}",
                "from": {"node_id": node_id, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            }
            for index, node_id in enumerate(node_ids)
        ],
        "defaults": {"link_style": "orthogonal"},
    }


def _us332_mgmt_network() -> str:
    """The /24 the mgmt bridge of ``lab-204`` is given on a host with no clash."""
    from app.services import host_net as host_net_module

    return f"172.16.{host_net_module.mgmt_subnet_candidates('lab-204')[0]}"


def _us332_mgmt_start_io(monkeypatch, lab: dict, containers: dict) -> None:
    """Everything a docker start touches; ``containers`` is the fake daemon."""
    _us203_helper_mock(
        monkeypatch, present_bridges={lab["networks"]["1"]["runtime"]["bridge_name"]}
    )
    _mock_runtime_binaries(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.sweep_node_host_ifaces",
        lambda _lab_id, _node_id: None,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **_kwargs: 8123,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run", _us204_docker_run_factory(containers)
    )


def test_mgmt_inventory_refuses_orphan_with_same_address(monkeypatch, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeError
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_resolve_binary", lambda _: "docker")
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", lambda *a, **k:
                        SimpleNamespace(returncode=0, stdout="nova-ve-lab204-253\n", stderr=""))
    with pytest.raises(NodeRuntimeError, match="management address"):
        service._check_mgmt_address_available("lab-204", 3)
    service._check_mgmt_address_available("lab-204", 4)


def test_mgmt_inventory_failure_refuses_start(monkeypatch, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeError
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_resolve_binary", lambda _: "docker")
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", lambda *a, **k:
                        SimpleNamespace(returncode=1, stdout="", stderr="unavailable"))
    with pytest.raises(NodeRuntimeError, match="inspect running containers"):
        service._check_mgmt_address_available("lab-204", 3)


def test_management_starts_serialize_inventory_and_launch(monkeypatch, patched_settings, _us203_instance_id):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    service = NodeRuntimeService()
    lab = _us332_mgmt_lab(3, 253)
    for node in lab["nodes"].values():
        node["interfaces"] = []
    monkeypatch.setattr(service, "_runtime_record", lambda *a, **kw: None)
    monkeypatch.setattr(service, "_reconcile_docker_node_runtime", lambda *a: None)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.sandbox_mode", lambda: False)
    monkeypatch.setattr(service, "_persist_runtime", lambda *a: None)
    first_entered = threading.Event()
    release = threading.Event()
    second_checked = threading.Event()
    def check(_lab, node_id):
        if node_id == 253:
            second_checked.set()
    def launch(_lab, node):
        if node["id"] == 3:
            first_entered.set()
            assert release.wait(3)
        return {"id": node["id"]}
    monkeypatch.setattr(service, "_check_mgmt_address_available", check)
    monkeypatch.setattr(service, "_start_docker_node", launch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.start_node, lab, 3)
        assert first_entered.wait(3)
        second = pool.submit(service.start_node, lab, 253)
        try:
            assert not second_checked.wait(0.2)
        finally:
            release.set()
        first.result(timeout=3)
        second.result(timeout=3)
    assert second_checked.is_set()


def _us204_start_alpine_a(
    monkeypatch,
    patched_settings,
    *,
    include_net2_bridge: bool = True,
):
    """Boot alpine-a (node 1) via the US-203 path so we have a live runtime
    record to hot-attach to. Returns ``(service, lab_data, helper_calls,
    containers, recorded_calls)``.

    ``include_net2_bridge`` toggles whether net 2's bridge is reported as
    present on the host — used by the bridge-missing test to drive the
    pre-flight rejection branch.
    """
    from app.services import host_net as host_net_module

    lab_data = _us204_lab_data()
    bridge_one = host_net_module.bridge_name("lab-204", 1)
    bridge_two = host_net_module.bridge_name("lab-204", 2)
    present_bridges = {bridge_one}
    if include_net2_bridge:
        present_bridges.add(bridge_two)

    containers: dict[str, dict[str, object]] = {}
    helper_calls = _us203_helper_mock(monkeypatch, present_bridges=present_bridges)

    _mock_runtime_binaries(monkeypatch)
    recorded_calls: list[list[str]] = []

    docker_fake = _us204_docker_run_factory(containers)

    def fake_run(cmd, capture_output=False, text=False, **kwargs):
        recorded_calls.append(cmd)
        return docker_fake(cmd, capture_output=capture_output, text=text, **kwargs)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(create_time=lambda: float(pid)),
    )

    service = NodeRuntimeService()
    service.start_node(lab_data, 1)
    # Reset helper-call recording so tests only see hot-attach activity.
    for key in helper_calls:
        helper_calls[key].clear()
    return service, lab_data, helper_calls, containers, recorded_calls


def test_us204_hot_attach_docker_happy_path(monkeypatch, patched_settings, _us203_instance_id):
    """Hot-attaching a new link to a running container creates a veth pair,
    masters the host end on the bridge, moves the peer into the container's
    netns, and renames it to ``eth{interface_index}``. The runtime record
    is updated so stop-time cleanup sweeps the new host-end veth.
    """
    from app.services import host_net as host_net_module

    service, lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )
    bridge_two = host_net_module.bridge_name("lab-204", 2)

    attachment = service.attach_docker_interface(
        "lab-204", 1, network_id=2, interface_index=1
    )

    # The 6-step sequence ran (same one used by initial-attach in US-203).
    assert helper_calls["veth_pair_add"], "veth pair was not created"
    host_end, peer_end = helper_calls["veth_pair_add"][0]
    assert host_end.endswith("h"), f"host-end suffix is wrong: {host_end!r}"
    assert peer_end.endswith("p"), f"peer-end suffix is wrong: {peer_end!r}"
    assert helper_calls["link_master"] == [(host_end, bridge_two)]
    assert helper_calls["link_up"] == [host_end]
    assert len(helper_calls["link_netns"]) == 1
    assert helper_calls["link_netns"][0][0] == peer_end
    assert helper_calls["link_set_name_in_netns"] == [
        (helper_calls["link_netns"][0][1], peer_end, "eth1"),
    ]
    assert helper_calls["addr_up_in_netns"] == [
        (helper_calls["link_netns"][0][1], "eth1"),
    ]

    # Returned attachment record carries the new host_end + bridge.
    assert attachment["interface_index"] == 1
    assert attachment["network_id"] == 2
    assert attachment["bridge_name"] == bridge_two
    assert attachment["host_end"] == host_end

    # The runtime record now lists both attachments and both host-ends so
    # stop-time cleanup will sweep them.
    runtime = service._runtime_record("lab-204", 1)
    assert runtime is not None
    indices = sorted(int(a["interface_index"]) for a in runtime["interface_attachments"])
    assert indices == [0, 1]
    assert host_end in runtime["veth_host_ends"]


def test_us204_hot_attach_rejects_when_container_stopped(monkeypatch, patched_settings, _us203_instance_id):
    """Hot-attach must reject when the target container is not running —
    no runtime record means no container to attach into.
    """
    service, lab_data, helper_calls, containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )

    # Stop the container so its runtime record is purged.
    service.stop_node(lab_data, 1)
    helper_calls["veth_pair_add"].clear()

    from app.services.node_runtime_service import NodeRuntimeError

    with pytest.raises(NodeRuntimeError) as exc_info:
        service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)

    assert "not running" in str(exc_info.value).lower() or "no runtime" in str(exc_info.value).lower()
    # No helper-side state was touched.
    assert not helper_calls["veth_pair_add"]
    assert not helper_calls["link_master"]


def test_us204_hot_attach_rejects_when_bridge_missing(monkeypatch, patched_settings, _us203_instance_id):
    """When the target network's bridge is not yet provisioned on the host,
    hot-attach must surface a typed ``NodeRuntimeError`` instead of failing
    deeper in the helper sequence.
    """
    from app.services import host_net as host_net_module

    # Only network 1's bridge is present; we'll attempt to attach to
    # network 2 — its bridge is missing.
    service, _lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings, include_net2_bridge=False
    )
    bridge_two = host_net_module.bridge_name("lab-204", 2)

    from app.services.node_runtime_service import NodeRuntimeError

    with pytest.raises(NodeRuntimeError) as exc_info:
        service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)

    assert bridge_two in str(exc_info.value)
    assert "not present" in str(exc_info.value).lower()
    # No veth was created — the pre-flight bridge check must run BEFORE
    # any helper call.
    assert not helper_calls["veth_pair_add"]


def test_us204_hot_attach_rolls_back_on_helper_failure(monkeypatch, patched_settings, _us203_instance_id):
    """If a helper step fails mid-sequence (e.g. ``link_set_name_in_netns``
    blows up), the partially-created host-end veth is swept and the runtime
    record is NOT mutated to include the failed attachment.
    """
    service, _lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )

    from app.services import host_net as host_net_module

    def fake_link_set_name_in_netns(_pid, _old, _new):
        raise host_net_module.HostNetEINVAL(
            "kernel rejected rename", returncode=1, stderr="kernel rejected"
        )

    monkeypatch.setattr(host_net_module, "link_set_name_in_netns", fake_link_set_name_in_netns)

    with pytest.raises(host_net_module.HostNetEINVAL):
        service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)

    # The partially-created host-end veth was swept by ``try_link_del``.
    swept = {entry["name"] for entry in helper_calls["link_del"] if entry["fn"] == "try_link_del"}
    expected_host_end = host_net_module.veth_host_name("lab-204", 1, 1)
    assert expected_host_end in swept, (
        f"rollback did not sweep the partial host-end veth {expected_host_end!r}; "
        f"swept set was {swept!r}"
    )

    # The runtime record only carries the original (interface_index=0)
    # attachment; the failed (interface_index=1) attachment was NOT added.
    runtime = service._runtime_record("lab-204", 1)
    assert runtime is not None
    indices = sorted(int(a["interface_index"]) for a in runtime["interface_attachments"])
    assert indices == [0]
    assert expected_host_end not in runtime.get("veth_host_ends", [])


def test_us204_hot_attach_symmetric_with_initial_attach(monkeypatch, patched_settings, _us203_instance_id):
    """Both initial and hot attachments must drive the SAME 6-step sequence
    against the privileged helper, with identical host-end naming. This is
    the plan's "no special-case for the first NIC" property.
    """
    service, _lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )

    # Capture the initial-attach sequence (interface 0 was attached during
    # ``_us204_start_alpine_a`` BEFORE the helper-call lists were cleared,
    # so we re-run an attach on a fresh interface and compare verb shapes).
    service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)

    # Verb counts MUST match the initial-attach 6-step sequence exactly.
    assert len(helper_calls["veth_pair_add"]) == 1
    assert len(helper_calls["link_master"]) == 1
    assert len(helper_calls["link_up"]) == 1
    assert len(helper_calls["link_netns"]) == 1
    assert len(helper_calls["link_set_name_in_netns"]) == 1
    assert len(helper_calls["addr_up_in_netns"]) == 1

    # Naming pattern is the same regex shape as initial attach (see US-203
    # ``_us203_helper_mock`` assertions): host-end suffix ``h``, peer-end
    # suffix ``p``, renamed in-netns to ``eth{interface_index}``.
    host_end, peer_end = helper_calls["veth_pair_add"][0]
    from app.services import host_net as host_net_module

    assert host_end == host_net_module.veth_host_name("lab-204", 1, 1)
    assert peer_end == host_net_module.veth_peer_name("lab-204", 1, 1)
    assert host_end.endswith("h")
    assert peer_end.endswith("p")

    # Verb invocation ORDER matters: the 6-step sequence must run in the
    # documented order. The mock records each verb in invocation order, so
    # we can reconstruct the order by comparing list lengths captured
    # before / after each conceptual step. The simpler check below asserts
    # the rename uses the renamed-into-netns peer name.
    assert helper_calls["link_set_name_in_netns"][0][2] == "eth1"


def test_docker_interface_mac_is_stable_and_distinct():
    mac = NodeRuntimeService.docker_interface_mac("lab-a", 1, 0)

    # Pinned: a changed derivation would give every existing node a new lease.
    assert mac == "02:58:bd:bb:66:da"
    assert mac == NodeRuntimeService.docker_interface_mac("lab-a", 1, 0)
    others = {
        NodeRuntimeService.docker_interface_mac("lab-b", 1, 0),
        NodeRuntimeService.docker_interface_mac("lab-a", 2, 0),
        NodeRuntimeService.docker_interface_mac("lab-a", 1, 1),
    }
    assert len(others | {mac}) == 4
    # Locally administered unicast.
    assert all(value.startswith("02:") for value in others)


@pytest.mark.parametrize(
    "planned", ["", None, "not-a-mac", "01:00:5e:00:00:01", "00:00:00:00:00:00"]
)
def test_docker_interface_mac_ignores_unusable_planned_mac(planned):
    assert NodeRuntimeService.docker_interface_mac(
        "lab-a", 1, 0, planned
    ) == NodeRuntimeService.docker_interface_mac("lab-a", 1, 0)


def test_docker_interface_mac_prefers_planned_mac():
    assert (
        NodeRuntimeService.docker_interface_mac("lab-a", 1, 0, " AA:BB:CC:00:00:01 ")
        == "aa:bb:cc:00:00:01"
    )


def test_docker_attach_sets_the_same_mac_every_time(monkeypatch, patched_settings, _us203_instance_id):
    """A re-plugged interface gets the MAC it had, before the link comes up."""
    service, _lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )
    expected = NodeRuntimeService.docker_interface_mac("lab-204", 1, 1)

    service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)
    service.detach_docker_interface("lab-204", 1, 1)
    service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)

    calls = helper_calls["link_set_mac_in_netns"]
    assert [(iface, mac, ups) for _pid, iface, mac, ups in calls] == [
        ("eth1", expected, 0),
        ("eth1", expected, 1),
    ]


def test_docker_hot_attach_uses_planned_mac(monkeypatch, patched_settings, _us203_instance_id):
    service, _lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )

    service.attach_docker_interface(
        "lab-204", 1, network_id=2, interface_index=1, planned_mac="aa:bb:cc:00:00:01"
    )

    assert [call[2] for call in helper_calls["link_set_mac_in_netns"]] == ["aa:bb:cc:00:00:01"]


def test_docker_attach_survives_a_helper_without_mac_support(
    monkeypatch, patched_settings, _us203_instance_id, caplog
):
    """An older installed helper rejects the verb; the interface still attaches."""
    service, _lab_data, helper_calls, _containers, _recorded = _us204_start_alpine_a(
        monkeypatch, patched_settings
    )
    from app.services import host_net as host_net_module

    def rejected(_pid, _iface, _mac):
        raise host_net_module.HostNetValidationError(
            "invalid choice: 'link-mac-in-netns'", returncode=2, stderr="invalid choice"
        )

    monkeypatch.setattr(host_net_module, "link_set_mac_in_netns", rejected)

    attachment = service.attach_docker_interface("lab-204", 1, network_id=2, interface_index=1)

    assert attachment["interface_index"] == 1
    assert len(helper_calls["addr_up_in_netns"]) == 1
    assert "keeping a random one" in caplog.text


def test_docker_start_sets_each_interface_mac(monkeypatch, patched_settings, _us203_instance_id):
    from app.services import host_net as host_net_module

    lab_data = _us204_lab_data()
    helper_calls = _us203_helper_mock(
        monkeypatch, present_bridges={host_net_module.bridge_name("lab-204", 1)}
    )
    _mock_runtime_binaries(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run", _us204_docker_run_factory({})
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(create_time=lambda: float(pid)),
    )

    NodeRuntimeService().start_node(lab_data, 1)

    assert [(iface, mac, ups) for _pid, iface, mac, ups in helper_calls["link_set_mac_in_netns"]] == [
        ("eth0", NodeRuntimeService.docker_interface_mac("lab-204", 1, 0), 0)
    ]


def test_docker_live_mac_confirms_the_derived_mac(monkeypatch, patched_settings):
    _mock_runtime_binaries(monkeypatch)
    service = NodeRuntimeService()
    _seed_docker_runtime(service)
    monkeypatch.setattr(service, "_docker_container_pid", lambda _b, _n: 8888)
    expected = NodeRuntimeService.docker_interface_mac("lab-live-docker", 5, 0)
    service._read_iface_mac = lambda _pid, _iface: expected
    lab_data = copy.deepcopy(_DOCKER_LAB_DATA)
    for interface in lab_data["nodes"]["5"]["interfaces"]:
        interface.pop("planned_mac", None)

    result = service.read_live_mac("lab-live-docker", 5, 0, lab_data=lab_data)

    assert result["state"] == "confirmed"
    assert result["planned_mac"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("lab_filename", ["live-mac.json", "team/project/live-mac.json"])
async def test_live_mac_endpoint_publishes_ws_event(monkeypatch, patched_settings, lab_filename):
    lab_path = patched_settings.LABS_DIR / lab_filename
    lab_path.parent.mkdir(parents=True, exist_ok=True)
    lab_data = {
        "schema": 2,
        "id": "lab-live-qemu",
        "meta": {"name": "qemu-live"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "router-1",
                "type": "qemu",
                "image": "router-image",
                "console": "telnet",
                "cpu": 1,
                "ram": 1024,
                "ethernet": 1,
                "interfaces": [
                    {
                        "index": 0,
                        "name": "Gi1",
                        "planned_mac": "aa:bb:cc:dd:ee:01",
                        "port_position": None,
                        "network_id": 0,
                    }
                ],
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    lab_path.write_text(json.dumps(lab_data))

    from app.services.ws_hub import WsHub

    hub = WsHub()
    monkeypatch.setattr(labs, "ws_hub", hub)

    fixed_result = {
        "state": "confirmed",
        "planned_mac": "aa:bb:cc:dd:ee:01",
        "live_mac": "aa:bb:cc:dd:ee:01",
        "runtime_type": "qemu",
        "reason": None,
    }
    monkeypatch.setattr(
        "app.routers.labs.NodeRuntimeService",
        lambda: SimpleNamespace(read_live_mac=lambda *_args, **_kwargs: fixed_result),
    )

    response = await labs.get_interface_live_mac(
        lab_filename,
        1,
        0,
        current_user=SimpleNamespace(username="admin"),
    )

    assert response == fixed_result
    events, _ = hub.replay_since(lab_filename, 0, identity=lab_data["id"])
    assert len(events) == 1
    event = events[0]
    assert event.rev == lab_data["id"]
    assert event.type == "interface_live_mac"
    assert event.payload["node_id"] == 1
    assert event.payload["interface_index"] == 0
    assert event.payload["state"] == "confirmed"
    assert event.payload["planned_mac"] == "aa:bb:cc:dd:ee:01"
    assert event.payload["live_mac"] == "aa:bb:cc:dd:ee:01"


# ---------------------------------------------------------------------------
# US-302 — per-NIC TAP + bridge attach at QEMU start (replaces SLIRP)
# ---------------------------------------------------------------------------


def _us302_helper_mock(
    monkeypatch,
    *,
    present_bridges: set[str] | None = None,
    fail_on: tuple[str, str] | None = None,
):
    """Capture every privileged-helper call relevant to US-302.

    ``fail_on`` is ``(verb, name)`` — when the verb is invoked with the
    matching iface name, the fake raises ``HostNetEINVAL`` so the start
    path can exercise its rollback.
    """
    from app.services import host_net

    if present_bridges is None:
        present_bridges = set()

    calls: dict[str, list] = {
        "bridge_exists": [],
        "tap_exists": [],
        "tap_add": [],
        "tap_del": [],
        "link_master": [],
        "link_up": [],
        "try_link_del": [],
    }

    def _maybe_fail(verb: str, name: str) -> None:
        if fail_on and fail_on == (verb, name):
            raise host_net.HostNetEINVAL(
                f"injected failure: {verb} {name}",
                returncode=1,
                stderr="injected",
            )

    def fake_bridge_exists(name: str) -> bool:
        calls["bridge_exists"].append(name)
        return name in present_bridges

    def fake_tap_exists(name: str) -> bool:
        calls["tap_exists"].append(name)
        return False  # normal case: TAP does not pre-exist

    def fake_tap_add(name: str) -> None:
        calls["tap_add"].append(name)
        _maybe_fail("tap_add", name)

    def fake_tap_del(name: str) -> None:
        calls["tap_del"].append(name)

    def fake_link_master(iface: str, bridge: str) -> None:
        calls["link_master"].append((iface, bridge))
        _maybe_fail("link_master", iface)

    def fake_link_up(iface: str) -> None:
        calls["link_up"].append(iface)
        _maybe_fail("link_up", iface)

    def fake_try_link_del(name: str) -> None:
        calls["try_link_del"].append(name)

    monkeypatch.setattr(host_net, "bridge_exists", fake_bridge_exists)
    # Present bridges are admin-up, so the start pre-flight leaves them alone.
    monkeypatch.setattr(
        host_net, "link_state", lambda name: (name in present_bridges, None, name in present_bridges)
    )
    monkeypatch.setattr(host_net, "tap_exists", fake_tap_exists)
    monkeypatch.setattr(host_net, "tap_add", fake_tap_add)
    monkeypatch.setattr(host_net, "tap_del", fake_tap_del)
    monkeypatch.setattr(host_net, "link_master", fake_link_master)
    monkeypatch.setattr(host_net, "link_up", fake_link_up)
    monkeypatch.setattr(host_net, "try_link_del", fake_try_link_del)
    return calls


def _us302_names() -> dict:
    """Compute the canonical bridge/tap names for the US-302 fixture."""
    from app.services import host_net

    lab_id = "lab-302"
    return {
        "lab_id": lab_id,
        "bridge1": host_net.bridge_name(lab_id, 1),
        "bridge2": host_net.bridge_name(lab_id, 2),
        "tap0": host_net.tap_name(lab_id, 1, 0),
        "tap1": host_net.tap_name(lab_id, 1, 1),
    }


def _us302_lab_data() -> dict:
    """Two-NIC QEMU node attached to a single linux_bridge network."""
    names = _us302_names()
    return {
        "schema": 2,
        "id": names["lab_id"],
        "meta": {"name": "us302"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "vyos-1",
                "type": "qemu",
                "image": "router-image",
                "console": "telnet",
                "cpu": 1,
                "ram": 1024,
                "ethernet": 2,
                "firstmac": "50:00:00:01:00:00",
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None},
                    {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None},
                ],
            }
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lab-link",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": names["bridge1"]},
            },
            "2": {
                "id": 2,
                "name": "mgmt",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": names["bridge2"]},
            },
        },
        "links": [
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 0},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            },
            {
                "id": "lnk_002",
                "from": {"node_id": 1, "interface_index": 1},
                "to": {"network_id": 2},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            },
        ],
        "defaults": {"link_style": "orthogonal"},
    }


def _setup_us302_qemu_runtime(monkeypatch, runtime_settings):
    """Stage shared mocks for the QEMU start path: image dir, popen, psutil."""
    image_dir = runtime_settings.IMAGES_DIR / "qemu" / "router-image"
    image_dir.mkdir(parents=True, exist_ok=True)
    (image_dir / "hda.qcow2").write_text("base-image")

    _mock_runtime_binaries(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _fake_subprocess_run_factory([]),
    )
    recorded_popen: list[dict] = []

    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded_popen.append({"cmd": list(cmd), "cwd": str(cwd)})
        return _FakeProcess(7777)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr(
        "app.services.node_runtime_service.time.sleep", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 222.0,
            cpu_percent=lambda interval=0.0: 1.0,
            memory_info=lambda: SimpleNamespace(rss=1024),
            wait=lambda timeout=5: None,
            is_running=lambda: True,
            status=lambda: "sleeping",
        ),
    )
    return recorded_popen


def test_us302_qemu_start_creates_per_nic_tap_and_no_slirp(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Each declared interface gets its own TAP, attached to the right
    bridge. No `-netdev user` (SLIRP) is in the QEMU argv when every NIC
    has a network attachment.
    """
    names = _us302_names()
    bridges = {names["bridge1"], names["bridge2"]}
    helper = _us302_helper_mock(monkeypatch, present_bridges=bridges)
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)

    service = NodeRuntimeService()
    runtime = service.start_node(_us302_lab_data(), 1)

    cmd = recorded_popen[0]["cmd"]
    netdev_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-netdev"]

    # Two NICs => two -netdev tap entries, no -netdev user.
    tap_args = [a for a in netdev_args if a.startswith("tap,")]
    user_args = [a for a in netdev_args if a.startswith("user,")]
    assert len(tap_args) == 2, f"expected 2 -netdev tap entries, got {netdev_args}"
    assert user_args == [], f"SLIRP must not be used when bridges exist: {user_args}"

    # Each tap arg references the canonical TAP name and the no-script flags.
    for arg in tap_args:
        assert "ifname=" in arg
        assert ",script=no" in arg
        assert ",downscript=no" in arg

    # Helper sequence: bridge_exists pre-flight, tap_add → link_master → link_up.
    assert set(helper["bridge_exists"]) == bridges
    assert len(helper["tap_add"]) == 2
    assert len(helper["link_master"]) == 2
    assert len(helper["link_up"]) == 2
    # link_master pairs each TAP with its declared bridge.
    masters = dict(helper["link_master"])
    assert set(masters.values()) == bridges

    # Runtime record carries the TAP names so stop-path can sweep them.
    assert len(runtime["tap_names"]) == 2
    assert all(name.startswith("nve") for name in runtime["tap_names"])
    assert len(runtime["interface_attachments"]) == 2


def test_us302_qemu_start_aborts_when_bridge_missing(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Pre-flight bridge presence check raises before QEMU spawns.

    Shared bridges belong to the lab-open reconciliation, so the start path
    refuses rather than rebuilding them.
    """
    helper = _us302_helper_mock(monkeypatch, present_bridges=set())
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)
    lab_data = _us302_lab_data()
    for network in lab_data["networks"].values():
        network["shared"] = True

    service = NodeRuntimeService()
    with pytest.raises(Exception) as excinfo:
        service.start_node(lab_data, 1)

    assert "bridge" in str(excinfo.value).lower()
    # QEMU never started.
    assert recorded_popen == []
    # No TAP work happened.
    assert helper["tap_add"] == []
    assert helper["link_master"] == []


def test_us302_qemu_start_rebuilds_missing_plain_bridges(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Plain bridges with no DHCP, NAT or sharing are rebuilt and brought up
    by the QEMU start path, then the VM is spawned onto them."""
    from app.services import host_net

    names = _us302_names()
    present: set[str] = set()
    helper = _us302_helper_mock(monkeypatch, present_bridges=present)
    added: list[str] = []
    monkeypatch.setattr(
        host_net, "bridge_add", lambda name: added.append(name) or present.add(name)
    )
    monkeypatch.setattr(host_net, "bridge_fingerprint_write", lambda *args: None)
    monkeypatch.setattr(host_net, "link_state", lambda name: (name in present, None, False))
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)

    NodeRuntimeService().start_node(_us302_lab_data(), 1)

    assert sorted(added) == sorted([names["bridge1"], names["bridge2"]])
    assert {names["bridge1"], names["bridge2"]} <= set(helper["link_up"])
    assert recorded_popen


def test_us302_qemu_start_rolls_back_taps_on_helper_failure(
    monkeypatch, patched_settings, _us203_instance_id
):
    """A mid-loop helper failure sweeps already-created TAPs.

    With ``link_master`` failing on the second NIC, the first TAP must
    be deleted (try_link_del), the second TAP appended via tap_add must
    also be deleted, QEMU must NOT have spawned, and the runtime PID
    registry must stay empty (no register call survives rollback).
    """
    from app.services import runtime_pids

    names = _us302_names()
    bridges = {names["bridge1"], names["bridge2"]}
    helper = _us302_helper_mock(
        monkeypatch,
        present_bridges=bridges,
        fail_on=("link_master", names["tap1"]),
    )
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)

    service = NodeRuntimeService()
    with pytest.raises(Exception):
        service.start_node(_us302_lab_data(), 1)

    # Both TAPs got an add attempt — first succeeded, second failed at link_master.
    assert helper["tap_add"] == [names["tap0"], names["tap1"]]
    # Both TAPs are swept on rollback.
    assert set(helper["try_link_del"]) == {names["tap0"], names["tap1"]}
    # QEMU never spawned and no PID was registered.
    assert recorded_popen == []
    assert runtime_pids.list_entries() == []


def test_us302_qemu_argv_contains_netdev_tap_not_user(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Sanity assertion isolated from helper choreography: the assembled
    QEMU argv uses ``-netdev tap,ifname=...`` and never ``-netdev user``
    when networks resolve."""
    names = _us302_names()
    _us302_helper_mock(
        monkeypatch, present_bridges={names["bridge1"], names["bridge2"]}
    )
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)

    service = NodeRuntimeService()
    runtime = service.start_node(_us302_lab_data(), 1)

    flat = " ".join(recorded_popen[0]["cmd"])
    assert "-netdev tap," in flat
    assert ",ifname=nve" in flat
    assert "-netdev user," not in flat
    assert "virtserialport,chardev=nova_ve_qga,name=org.qemu.guest_agent.0" in flat
    assert runtime["qga_socket"].endswith("/qga.sock")


def test_us302_rollback_symmetry_with_docker_start(
    monkeypatch, patched_settings, _us203_instance_id
):
    """When the registry write fails AFTER QEMU spawned, we kill the
    process and sweep TAPs (mirrors docker step-4 rollback)."""
    from app.services import runtime_pids

    names = _us302_names()
    _us302_helper_mock(
        monkeypatch, present_bridges={names["bridge1"], names["bridge2"]}
    )
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)

    killed: list = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.os.killpg",
        lambda pid, sig: killed.append((pid, sig)),
    )

    def boom(*_a, **_kw):
        raise RuntimeError("registry write blocked")

    monkeypatch.setattr(runtime_pids, "register", boom)

    service = NodeRuntimeService()
    with pytest.raises(Exception) as excinfo:
        service.start_node(_us302_lab_data(), 1)

    assert "registry" in str(excinfo.value).lower()
    # QEMU spawned exactly once and was killed during rollback.
    assert len(recorded_popen) == 1
    assert killed and killed[0][0] == 7777
    # No leaked entry in the registry (register raised, unregister noop).
    assert runtime_pids.list_entries() == []


def test_us302_qemu_stop_sweeps_tap_names(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Stop path must call ``host_net.try_link_del`` for every TAP the
    start path created (parity with US-203 veth sweep)."""
    names = _us302_names()
    helper = _us302_helper_mock(
        monkeypatch, present_bridges={names["bridge1"], names["bridge2"]}
    )
    _setup_us302_qemu_runtime(monkeypatch, patched_settings)
    monkeypatch.setattr(
        "app.services.node_runtime_service.os.killpg",
        lambda pid, sig: None,
    )

    service = NodeRuntimeService()
    lab_data = _us302_lab_data()
    runtime = service.start_node(lab_data, 1)
    expected_taps = set(runtime["tap_names"])
    assert expected_taps  # sanity

    helper["try_link_del"].clear()
    service.stop_node(lab_data, 1)
    assert set(helper["try_link_del"]) == expected_taps


def test_qemu_stop_requests_graceful_shutdown_and_waits_300_seconds(
    monkeypatch, patched_settings
):
    service = NodeRuntimeService()
    runtime = {
        "kind": "qemu", "pid": 9001, "pid_create_time": 1.0,
        "qmp_socket": "/tmp/qmp.sock",
        "lab_id": "lab-1", "node_id": 1,
    }
    graceful: list[dict] = []
    waited: list[float] = []
    swept: list[dict] = []
    unregistered: list[int] = []
    killed: list[tuple[int, int]] = []
    service._request_qemu_graceful_shutdown = lambda value, **_kwargs: graceful.append(value)
    service._stop_port_forward_proxies = lambda *_a, **_kw: None
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda _pid: SimpleNamespace(
            create_time=lambda: 1.0,
            status=lambda: "sleeping",
            wait=lambda timeout: waited.append(timeout),
        ),
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.os.killpg",
        lambda pid, sig: killed.append((pid, sig)),
    )
    monkeypatch.setattr(service, "_sweep_qemu_taps", lambda value: swept.append(value))
    monkeypatch.setattr(
        service, "_unregister_pid", lambda pid, *_args: unregistered.append(pid)
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.sweep_node_host_ifaces",
        lambda *_args: None,
    )

    service._terminate_qemu_runtime(runtime)

    assert graceful == [runtime]
    assert node_runtime_module.QEMU_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS == 300
    assert waited == [1.0]
    assert killed == []
    assert swept == [runtime]
    assert unregistered == [9001]


def test_qemu_stop_forces_off_after_graceful_timeout(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    runtime = {
        "kind": "qemu", "pid": 9002, "pid_create_time": 1.0,
        "qmp_socket": "/tmp/qmp.sock",
        "lab_id": "lab-1", "node_id": 1,
    }
    graceful: list[dict] = []
    helper_signals: list[tuple[int, str]] = []
    killed_process = False
    service._request_qemu_graceful_shutdown = lambda value, **_kwargs: graceful.append(value)
    service._stop_port_forward_proxies = lambda *_a, **_kw: None
    monkeypatch.setattr(node_runtime_module, "QEMU_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS", 0.0)

    def wait(timeout):
        raise psutil.TimeoutExpired(timeout, pid=9002)

    def fake_process(_pid):
        def kill():
            raise psutil.AccessDenied(pid=9002)

        return SimpleNamespace(
            create_time=lambda: 1.0,
            status=lambda: psutil.STATUS_ZOMBIE if killed_process else "sleeping",
            wait=wait,
            kill=kill,
        )

    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", fake_process)

    def helper_signal(pid, signal_name, **_kwargs):
        nonlocal killed_process
        killed_process = True
        helper_signals.append((pid, signal_name))

    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.qemu_process_signal",
        helper_signal,
    )
    monkeypatch.setattr(service, "_sweep_qemu_taps", lambda _runtime: None)
    monkeypatch.setattr(service, "_unregister_pid", lambda *_args: None)
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.sweep_node_host_ifaces",
        lambda *_args: None,
    )

    service._terminate_qemu_runtime(runtime)

    assert graceful == [runtime]
    assert helper_signals == [(9002, "kill")]


@pytest.mark.parametrize(
    "command",
    [
        ["-no-shutdown"],
        ["--no-shutdown"],
        ["-action", "shutdown=pause"],
        ["--action=shutdown=pause"],
    ],
)
def test_qemu_no_shutdown_guest_state_quits_qemu_without_forcing(
    monkeypatch, patched_settings, command
):
    service = NodeRuntimeService()
    commands: list[str] = []
    waits = 0

    def wait(timeout):
        nonlocal waits
        waits += 1
        if waits == 1:
            raise psutil.TimeoutExpired(timeout, pid=9003)
        return 0

    process = SimpleNamespace(wait=wait)
    monkeypatch.setattr(service, "_cleanup_process", lambda _pid, _created: process)
    monkeypatch.setattr(
        service,
        "_qmp_command",
        lambda _path, command, **_kwargs: commands.append(command)
        or {"return": {"status": "shutdown"} if command == "query-status" else {}},
    )

    service._wait_for_qemu_shutdown(
        {"qmp_socket": "/tmp/qmp.sock", "command": command},
        9003,
        1.0,
        time.monotonic() + 2,
    )

    assert commands[:2] == ["query-status", "quit"]
    assert waits == 2


def test_qemu_force_stop_does_not_signal_a_recycled_pid(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    helper_signals: list[tuple[int, str]] = []
    monkeypatch.setattr(service, "_cleanup_process", lambda _pid, _created: None)
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.qemu_process_signal",
        lambda pid, kind, **_kwargs: helper_signals.append((pid, kind)),
    )

    service._force_qemu_process(9004, 1.0, {"lab_id": "lab-1", "node_id": 1})

    assert helper_signals == []


def test_qemu_stop_refuses_a_runtime_without_recorded_process_identity(
    monkeypatch, patched_settings
):
    service = NodeRuntimeService()
    proxy_stops: list[dict] = []
    service._stop_port_forward_proxies = lambda runtime, **_kwargs: proxy_stops.append(runtime)

    with pytest.raises(NodeRuntimeError, match="recorded process start time"):
        service._terminate_qemu_runtime(
            {"kind": "qemu", "pid": 9005, "lab_id": "lab-1", "node_id": 1}
        )

    assert proxy_stops == []


def test_qemu_wipe_preserves_disk_when_runtime_identity_is_unverified(
    patched_settings,
):
    service = NodeRuntimeService()
    work_dir = patched_settings.TMP_DIR / "lab-live-qemu" / "1"
    work_dir.mkdir(parents=True)
    disk = work_dir / "virtioa.qcow2"
    disk.write_text("keep-until-stop-is-confirmed")
    service._registry[service._key("lab-live-qemu", 1)] = {
        "lab_id": "lab-live-qemu",
        "node_id": 1,
        "kind": "qemu",
        "pid": 9999,
        "work_dir": str(work_dir),
        "qmp_socket": str(work_dir / "qmp.sock"),
    }

    with pytest.raises(NodeRuntimeError, match="recorded process start time"):
        service.wipe_node(_QEMU_LAB_DATA, 1, purge=True)

    assert disk.read_text() == "keep-until-stop-is-confirmed"


def test_qemu_graceful_shutdown_uses_acpi_when_guest_agent_is_unavailable(
    monkeypatch, patched_settings
):
    service = NodeRuntimeService()
    requests: list[tuple[str, str]] = []
    monkeypatch.setattr(service, "_qga_agent_responding", lambda _runtime: False)
    monkeypatch.setattr(
        service,
        "_qmp_command",
        lambda path, command, **_kwargs: requests.append((path, command)) or {"return": {}}
    )

    service._request_qemu_graceful_shutdown({"qmp_socket": "/tmp/qmp.sock"})

    assert requests == [("/tmp/qmp.sock", "system_powerdown")]


def test_guest_agent_disconnect_falls_back_to_acpi(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    requests: list[str] = []
    commands: list[str] = []

    def disconnected(_path, command, **_kwargs):
        commands.append(command)
        if command == "guest-ping":
            return {"return": {}}
        raise EOFError("guest agent disconnected during synchronization")

    monkeypatch.setattr(service, "_qga_command", disconnected)
    monkeypatch.setattr(
        service,
        "_qmp_command",
        lambda _path, command, **_kwargs: requests.append(command) or {"return": {}},
    )

    service._request_qemu_graceful_shutdown(
        {
            "pid": 9008,
            "pid_create_time": 1.0,
            "qga_socket": "/tmp/qga.sock",
            "qmp_socket": "/tmp/qmp.sock",
        }
    )

    assert commands == ["guest-ping", "guest-shutdown"]
    assert requests == ["system_powerdown"]


def test_qemu_guest_agent_channel_supports_stock_vga_and_usb_tablet_layouts():
    command = ["qemu-system-x86_64", "-machine", "type=pc,accel=kvm", "-vga", "virtio", "-usbdevice", "tablet"]
    for index in range(8):
        command += ["-device", f"virtio-net-pci,netdev=net{index}"]
    args = NodeRuntimeService._qemu_guest_agent_args("/tmp/qga.sock", "pc", command)
    assert any("org.qemu.guest_agent.0" in arg for arg in args)

    q35_usb = [
        "qemu-system-x86_64", "-machine", "q35,usb=true",
        "-device", "pcie-root-port,chassis=30,bus=pcie.0,addr=0x1e",
    ]
    assert NodeRuntimeService._qemu_guest_agent_args("/tmp/qga.sock", "q35", q35_usb) == []

    near_full = ["qemu-system-x86_64", "-M", "pc", "-nic", "none"]
    for index in range(28):
        near_full += ["-device", f"virtio-net-pci,id=net{index}"]
    near_full += ["-virtfs", "local,path=/tmp/share,mount_tag=hostshare"]
    assert NodeRuntimeService._qemu_guest_agent_args("/tmp/qga.sock", "pc", near_full) == []


def test_existing_qga_channel_accepts_long_options_and_true_boolean():
    command = [
        "qemu-system-x86_64", "--chardev",
        "socket,id=qga,path=/tmp/qga.sock,server=true,wait=false",
        "--device", "virtserialport,chardev=qga,name=org.qemu.guest_agent.0",
    ]
    assert NodeRuntimeService._qga_guest_port(command) == (True, "/tmp/qga.sock")


def test_orphan_qemu_match_requires_its_canonical_working_directory(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    service.settings.QEMU_BINARY = "/usr/bin/kvm"
    work_dir = service._work_dir("lab-owner", 3)
    node = {"uuid": "copied-custom-uuid", "type": "qemu"}

    class Process:
        info = {
            "pid": 8765, "name": "kvm",
            "cmdline": ["/usr/bin/kvm", "-uuid", "copied-custom-uuid",
                        "-qmp", f"unix:{work_dir / 'qmp.sock'},server,nowait"],
            "create_time": 42.0,
        }

        def cwd(self):
            return str(work_dir)

    monkeypatch.setattr("app.services.node_runtime_service.psutil.process_iter", lambda *_a, **_kw: iter([Process()]))
    found = service._find_orphan_qemu_runtime("lab-owner", 3, node)
    assert found and found["pid"] == 8765

    Process.cwd = lambda self: str(work_dir.parent / "another-node")
    assert service._find_orphan_qemu_runtime("lab-owner", 3, node) is None


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux Unix peer credentials required")
def test_qga_peer_credentials_must_match_the_recorded_qemu_process():
    class PeerSocket:
        def getsockopt(self, *_args):
            return struct.pack("3i", os.getpid(), os.geteuid(), os.getegid())

    create_time = psutil.Process(os.getpid()).create_time()
    NodeRuntimeService._verify_qga_peer(PeerSocket(), os.getpid(), create_time)

    with pytest.raises(OSError, match="another process"):
        NodeRuntimeService._verify_qga_peer(PeerSocket(), os.getpid() + 1, create_time)


def test_qemu_graceful_shutdown_uses_guest_agent_when_it_responds(
    monkeypatch, patched_settings
):
    service = NodeRuntimeService()
    commands: list[str] = []
    qmp_requests: list[str] = []
    monkeypatch.setattr(service, "_qga_agent_responding", lambda _runtime: True)
    monkeypatch.setattr(
        service,
        "_qga_command",
        lambda _path, command, **_kwargs: commands.append(command) or None,
    )
    monkeypatch.setattr(
        service,
        "_qmp_command",
        lambda _path, command, **_kwargs: qmp_requests.append(command) or {"return": {}},
    )

    service._request_qemu_graceful_shutdown(
        {"qga_socket": "/tmp/qga.sock", "qmp_socket": "/tmp/qmp.sock"}
    )

    assert commands == ["guest-shutdown"]
    assert qmp_requests == []


def test_qemu_guest_agent_rejection_falls_back_to_acpi(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    requests: list[str] = []
    monkeypatch.setattr(service, "_qga_agent_responding", lambda _runtime: True)
    monkeypatch.setattr(
        service,
        "_qga_command",
        lambda *_a, **_kw: {"error": {"class": "CommandNotFound", "desc": "rejected"}},
    )
    monkeypatch.setattr(
        service,
        "_qmp_command",
        lambda _path, command, **_kwargs: requests.append(command) or {"return": {}},
    )

    assert service._request_qemu_graceful_shutdown(
        {"qga_socket": "/tmp/qga.sock", "qmp_socket": "/tmp/qmp.sock"}
    ) is False
    assert requests == ["system_powerdown"]


def test_qemu_malformed_guest_agent_reply_falls_back_to_acpi(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    requests: list[str] = []
    monkeypatch.setattr(service, "_qga_agent_responding", lambda _runtime: True)
    monkeypatch.setattr(
        service,
        "_qga_command",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("malformed guest-agent response")
        ),
    )
    monkeypatch.setattr(
        service,
        "_qmp_command",
        lambda _path, command, **_kwargs: requests.append(command) or {"return": {}},
    )

    service._request_qemu_graceful_shutdown(
        {"pid": 9009, "pid_create_time": 1.0, "qga_socket": "/tmp/qga.sock", "qmp_socket": "/tmp/qmp.sock"}
    )

    assert requests == ["system_powerdown"]


def test_qemu_guest_agent_probe_synchronizes_and_ignores_stale_reply(tmp_path, patched_settings):
    socket_path = Path("/tmp") / f"nve-qga-{os.getpid()}-{id(tmp_path)}.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.listen(1)
    listener.settimeout(2)
    server_errors: list[Exception] = []

    def read_line(client):
        data = bytearray()
        while b"\n" not in data:
            chunk = client.recv(4096)
            if not chunk:
                raise OSError("guest-agent client disconnected")
            data.extend(chunk)
        return bytes(data).split(b"\n", 1)[0].lstrip(b"\xff")

    def serve():
        try:
            client, _ = listener.accept()
            with client:
                sync = json.loads(read_line(client))
                sync_id = sync["arguments"]["id"]
                client.sendall(
                    b'\xff{"return":{"stale":true}}\r\n\xff{"retur\xff'
                    + json.dumps({"return": sync_id}).encode()
                    + b"\r\n"
                )
                ping = json.loads(read_line(client))
                assert ping["execute"] == "guest-ping"
                client.sendall(b'{"return":{}}\r\n')
        except Exception as exc:  # pragma: no cover - assertion relay for the test thread
            server_errors.append(exc)
        finally:
            listener.close()
            socket_path.unlink(missing_ok=True)

    thread = threading.Thread(target=serve)
    thread.start()
    peer_identity = (
        {"expected_pid": os.getpid(), "expected_create_time": psutil.Process(os.getpid()).create_time()}
        if hasattr(socket, "SO_PEERCRED")
        else {}
    )
    response = NodeRuntimeService()._qga_command(
        str(socket_path), "guest-ping", **peer_identity
    )
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert server_errors == []
    assert response == {"return": {}}


def test_qemu_extended_info_marks_guest_agent_only_when_probe_succeeds(
    monkeypatch, patched_settings
):
    service = NodeRuntimeService()
    _seed_qemu_runtime(service)
    monkeypatch.setattr(service, "_is_runtime_alive", lambda _runtime: True)
    monkeypatch.setattr(service, "_qga_agent_responding", lambda _runtime: True)

    assert service.qemu_guest_agent_status_for_node(_QEMU_LAB_DATA, 1) is True


def test_qemu_graceful_stop_does_not_signal_process_when_it_exits(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Migrated installs may re-adopt QEMU pids still owned by the old service user."""
    names = _us302_names()
    _us302_helper_mock(monkeypatch, present_bridges={names["bridge1"], names["bridge2"]})
    _setup_us302_qemu_runtime(monkeypatch, patched_settings)

    helper_signals: list[tuple[int, str]] = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.qemu_process_signal",
        lambda pid, signal_name: helper_signals.append((pid, signal_name)),
    )

    service = NodeRuntimeService()
    lab_data = _us302_lab_data()
    service.start_node(lab_data, 1)
    service.stop_node(lab_data, 1)

    assert helper_signals == []


# ---------------------------------------------------------------------------
# Boot-time NIC link state: connected NICs default link=on, unconnected NICs
# get link=off so the guest does not see phantom carrier on hubport-backed
# devices.
# ---------------------------------------------------------------------------


def _qemu_link_state_lab() -> dict:
    """4-NIC QEMU node with only ``Gi3`` (interface_index=2) linked."""
    from app.services import host_net

    lab_id = "lab-link-state"
    bridge1 = host_net.bridge_name(lab_id, 1)
    return {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "link-state"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "vyos-1",
                "type": "qemu",
                "image": "router-image",
                "console": "telnet",
                "cpu": 1,
                "ram": 1024,
                "ethernet": 4,
                "firstmac": "50:00:00:01:00:00",
                "interfaces": [
                    {"index": 0, "name": "Gi1"},
                    {"index": 1, "name": "Gi2"},
                    {"index": 2, "name": "Gi3"},
                    {"index": 3, "name": "Gi4"},
                ],
            }
        },
        "networks": {
            "1": {
                "id": 1,
                "name": "lan",
                "type": "linux_bridge",
                "visibility": True,
                "implicit": False,
                "config": {},
                "runtime": {"bridge_name": bridge1},
            }
        },
        "links": [
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 2},
                "to": {"network_id": 1},
                "style_override": None,
                "label": "",
                "color": "",
                "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            }
        ],
        "defaults": {"link_style": "orthogonal"},
    }


def _device_args_by_index(cmd: list[str]) -> dict[int, str]:
    """Return ``{index: device_arg}`` for every ``-device <nic_model>,...``
    that targets ``netdev=net{index}``."""
    out: dict[int, str] = {}
    for i, tok in enumerate(cmd):
        if tok != "-device":
            continue
        arg = cmd[i + 1] if i + 1 < len(cmd) else ""
        if "netdev=net" not in arg:
            continue
        for piece in arg.split(","):
            if piece.startswith("netdev=net"):
                try:
                    idx = int(piece[len("netdev=net"):])
                except ValueError:
                    continue
                out[idx] = arg
                break
    return out


def _patch_qmp_capture(monkeypatch) -> list[tuple]:
    """Patch ``NodeRuntimeService._qmp_command`` to capture set_link calls."""
    captured: list[tuple] = []

    def fake_qmp(self, socket_path, command, arguments=None):
        captured.append((command, arguments))
        return {"return": {}}

    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._qmp_command",
        fake_qmp,
    )
    return captured


def test_qemu_unconnected_nics_get_set_link_off_after_spawn(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Connected NIC keeps the QEMU default (no link=); unconnected NICs
    have ``set_link {up: False}`` issued via QMP right after spawn.
    Boot-time argv must NOT carry ``link=off`` because e1000 (and most
    NIC models) reject it as a device property."""
    from app.services import host_net

    lab_id = "lab-link-state"
    bridge = host_net.bridge_name(lab_id, 1)
    _us302_helper_mock(monkeypatch, present_bridges={bridge})
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)
    set_link_calls = _patch_qmp_capture(monkeypatch)

    NodeRuntimeService().start_node(_qemu_link_state_lab(), 1)
    cmd = recorded_popen[0]["cmd"]
    by_index = _device_args_by_index(cmd)

    assert set(by_index.keys()) == {0, 1, 2, 3}
    # No NIC carries ``link=`` on the device line — that property does
    # not exist on e1000 and would crash QEMU at boot.
    for idx, arg in by_index.items():
        assert "link=" not in arg, f"unexpected link= on idx {idx}: {arg!r}"
    # Issue #174: every non-uplink iface (connected OR not) is tap-backed
    # so the e1000 ↔ TAP peer is permanent. No hubport placeholders.
    flat = " ".join(cmd)
    assert "-netdev tap," in flat
    assert "-netdev hubport," not in flat
    tap_count = flat.count("-netdev tap,")
    assert tap_count == 4, f"expected 4 tap netdevs (one per iface), got {tap_count}"

    # Post-spawn set_link issued for the three unconnected indices only.
    set_link_args = [
        args for cmd_name, args in set_link_calls if cmd_name == "set_link"
    ]
    assert {a["name"] for a in set_link_args} == {"net0", "net1", "net3"}
    assert all(a["up"] is False for a in set_link_args)


def test_qemu_all_unconnected_nics_get_set_link_off_after_spawn(
    monkeypatch, patched_settings, _us203_instance_id
):
    """Sample lab (no networks, no links) — both NICs unconnected →
    set_link issued for net0 and net1 with ``up=False``."""
    _us302_helper_mock(monkeypatch, present_bridges=set())
    recorded_popen = _setup_us302_qemu_runtime(monkeypatch, patched_settings)
    set_link_calls = _patch_qmp_capture(monkeypatch)

    lab_data = {
        "schema": 2,
        "id": "lab-empty",
        "meta": {"name": "empty"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "router",
                "type": "qemu",
                "image": "router-image",
                "console": "telnet",
                "cpu": 1,
                "ram": 512,
                "ethernet": 2,
                "firstmac": "50:00:00:01:00:00",
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }

    NodeRuntimeService().start_node(lab_data, 1)
    by_index = _device_args_by_index(recorded_popen[0]["cmd"])
    assert set(by_index.keys()) == {0, 1}
    for idx, arg in by_index.items():
        assert "link=" not in arg, f"unexpected link= on idx {idx}: {arg!r}"

    set_link_args = [
        args for cmd_name, args in set_link_calls if cmd_name == "set_link"
    ]
    assert {a["name"] for a in set_link_args} == {"net0", "net1"}
    assert all(a["up"] is False for a in set_link_args)


# ── Unit tests: _parse_qemu_tokens ────────────────────────────────────────────


def test_parse_qemu_tokens_empty():
    assert _parse_qemu_tokens([]) == []


def test_parse_qemu_tokens_binary_only():
    assert _parse_qemu_tokens(["qemu-system-x86_64"]) == [("qemu-system-x86_64", [])]


def test_parse_qemu_tokens_valueless_flag():
    assert _parse_qemu_tokens(["-nographic"]) == [("-nographic", [])]


def test_parse_qemu_tokens_flag_with_one_value():
    assert _parse_qemu_tokens(["-display", "none"]) == [("-display", ["none"])]


def test_parse_qemu_tokens_flag_with_multi_value_tokens():
    # Each token is already split; multiple non-flag tokens after a flag are all values.
    result = _parse_qemu_tokens(["-machine", "type=q35", "-smp", "2"])
    assert result == [("-machine", ["type=q35"]), ("-smp", ["2"])]


def test_parse_qemu_tokens_duplicate_flag_preserved():
    # Two -drive entries must appear as two separate groups in order.
    tokens = ["-drive", "file=a.qcow2", "-drive", "file=b.iso"]
    result = _parse_qemu_tokens(tokens)
    assert result == [("-drive", ["file=a.qcow2"]), ("-drive", ["file=b.iso"])]


def test_parse_qemu_tokens_binary_then_flags():
    tokens = ["qemu-system-x86_64", "-display", "none", "-m", "1024"]
    result = _parse_qemu_tokens(tokens)
    assert result == [
        ("qemu-system-x86_64", []),
        ("-display", ["none"]),
        ("-m", ["1024"]),
    ]


# ── Unit tests: _merge_qemu_args ──────────────────────────────────────────────


def test_merge_qemu_args_empty_extra_is_passthrough():
    base = ["qemu-system-x86_64", "-display", "none", "-m", "1024"]
    # Empty string → identity return (same object).
    assert _merge_qemu_args(base, "") is base
    # Whitespace-only: shlex.split returns [] → no overrides, result equals base.
    assert _merge_qemu_args(base, "   ") == base


def test_merge_qemu_args_new_flag_appended():
    base = ["qemu-system-x86_64", "-display", "none"]
    result = _merge_qemu_args(base, "-snapshot")
    assert result == ["qemu-system-x86_64", "-display", "none", "-snapshot"]


def test_merge_qemu_args_single_flag_override():
    base = ["qemu-system-x86_64", "-display", "none", "-m", "1024"]
    result = _merge_qemu_args(base, "-display gtk")
    # Exactly one -display; user's value replaces the default.
    assert result.count("-display") == 1
    assert result[result.index("-display") + 1] == "gtk"
    # -display is moved to the end (after -m).
    assert result.index("-display") > result.index("-m")


def test_merge_qemu_args_multi_instance_flag_all_removed():
    # Base has two -drive entries; user supplies one -drive → both base entries replaced.
    base = [
        "qemu-system-x86_64",
        "-drive", "file=overlay.qcow2,if=virtio",
        "-drive", "file=cdrom.iso,media=cdrom",
        "-m", "1024",
    ]
    result = _merge_qemu_args(base, "-drive file=custom.img,if=ide")
    assert result.count("-drive") == 1
    assert result[result.index("-drive") + 1] == "file=custom.img,if=ide"


def test_merge_qemu_args_valueless_flag_appended_without_touching_others():
    # User adds a valueless flag (-snapshot); -display in base is untouched.
    base = ["qemu-system-x86_64", "-display", "none"]
    result = _merge_qemu_args(base, "-snapshot")
    assert "-snapshot" in result
    assert "-display" in result  # different flag — not removed
    assert result[result.index("-display") + 1] == "none"


def test_merge_qemu_args_valueless_flag_overrides_same_valueless_flag():
    # User re-specifies a valueless flag already in base; it replaces the base copy.
    base = ["qemu-system-x86_64", "-no-acpi", "-m", "1024"]
    result = _merge_qemu_args(base, "-no-acpi")
    assert result.count("-no-acpi") == 1


def test_merge_qemu_args_multiple_overrides_in_one_extra_str():
    base = ["qemu-system-x86_64", "-display", "none", "-boot", "order=cd"]
    result = _merge_qemu_args(base, "-display sdl -boot order=n")
    assert result.count("-display") == 1
    assert result[result.index("-display") + 1] == "sdl"
    assert result.count("-boot") == 1
    assert result[result.index("-boot") + 1] == "order=n"


def test_merge_qemu_args_malformed_extra_raises_value_error():
    base = ["qemu-system-x86_64", "-display", "none"]
    with pytest.raises(ValueError):
        _merge_qemu_args(base, "-name 'unclosed")


def test_merge_qemu_args_rejects_equals_joined_option():
    # #698 — QEMU rejects -accel=kvm outright ("invalid option"); refuse it at
    # merge time so the start error names the option (and the template).
    base = ["qemu-system-x86_64", "-display", "none"]
    with pytest.raises(ValueError, match="-accel=kvm"):
        _merge_qemu_args(base, "-accel=kvm -rtc base=utc -cpu host")
    # The separate-argument spelling used by the Panorama template merges fine.
    merged = _merge_qemu_args(base, "-rtc base=utc -cpu host")
    assert merged[merged.index("-rtc") + 1] == "base=utc"


# ---------------------------------------------------------------------------
# Fixed console port ranges (#276): allocation is first-free from the mode's
# per-protocol range, probed on the wildcard (listeners are wildcard-bound in
# every mode — the HTML5 guacd path and native clients share the surface).
# The range no longer depends on EXTERNAL_CONSOLE_HOST; that setting gates
# link advertisement only.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_concurrent_starts_reserve_primary_and_secondary_console_ports(monkeypatch, patched_settings):
    from threading import Barrier

    service = NodeRuntimeService()
    barrier = Barrier(2, timeout=3)
    monkeypatch.setattr("app.services.host_net.sandbox_mode", lambda: False)
    monkeypatch.setattr("app.services.node_runtime_service._console_port_range", lambda mode: (19500, 19503))
    monkeypatch.setattr(service, "_port_available", lambda port, bind_host, protocol="tcp": True)
    monkeypatch.setattr(service, "_reconcile_docker_node_runtime", lambda *_: None)

    def start_fixture(data, node):
        primary = service._allocate_console_port("telnet")
        secondary = service._allocate_console_port("vnc") if node["id"] == 1 else None
        # Neither listener has bound yet, so an OS-only probe sees the same
        # first port from either worker.
        barrier.wait()
        return {
            "lab_id": data["id"], "node_id": node["id"], "kind": node["type"],
            "console_port": primary, "second_console_port": secondary,
        }

    monkeypatch.setattr(service, "_start_qemu_node", start_fixture)
    monkeypatch.setattr(service, "_start_docker_node", start_fixture)
    lab = {"id": "fixture-console", "nodes": {"1": {"id": 1, "type": "qemu"}, "2": {"id": 2, "type": "docker"}}}

    qemu, docker = await asyncio.gather(
        asyncio.to_thread(service.start_node, lab, 1),
        asyncio.to_thread(service.start_node, lab, 2),
    )

    assert sorted([qemu["console_port"], qemu["second_console_port"], docker["console_port"]]) == [19500, 19501, 19502]
    assert service._allocate_console_port("telnet") == 19503


def test_failed_start_releases_its_console_port_reservation(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    chosen = []
    monkeypatch.setattr("app.services.host_net.sandbox_mode", lambda: False)
    monkeypatch.setattr("app.services.node_runtime_service._console_port_range", lambda mode: (19500, 19501))
    monkeypatch.setattr(service, "_port_available", lambda port, bind_host, protocol="tcp": True)

    def start_fixture(data, node):
        port = service._allocate_console_port("telnet")
        chosen.append(port)
        if len(chosen) == 1:
            raise NodeRuntimeError("fixture launch failed before binding")
        return {"lab_id": data["id"], "node_id": node["id"], "kind": node["type"], "console_port": port}

    monkeypatch.setattr(service, "_start_qemu_node", start_fixture)
    lab = {"id": "fixture-console", "nodes": {"1": {"id": 1, "type": "qemu"}}}
    with pytest.raises(NodeRuntimeError, match="fixture launch failed"):
        service.start_node(lab, 1)
    assert service.start_node(lab, 1)["console_port"] == 19500
    assert chosen == [19500, 19500]


def test_docker_adoption_reserves_both_ports_before_opening_either_proxy(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    monkeypatch.setattr("app.services.node_runtime_service._console_port_range", lambda mode: (19500, 19500))
    monkeypatch.setattr(service, "_port_available", lambda port, bind_host, protocol="tcp": True)
    monkeypatch.setattr(service, "_resolve_binary", lambda *_: "/fixture/docker")
    monkeypatch.setattr(service, "_docker_container_running_by_name", lambda *_: True)
    monkeypatch.setattr(service, "docker_network_state", lambda *_: {"network_mode": "none", "pid": 123})
    monkeypatch.setattr("app.services.runtime_pids.register", lambda *_: pytest.fail("unexpected PID registration"))
    monkeypatch.setattr("app.services.host_net.console_proxy_start", lambda **_: pytest.fail("unexpected proxy"))
    node = {"id": 1, "type": "docker", "console": "telnet", "second_console": "vnc"}
    lab = {"id": "fixture-adopt", "nodes": {"1": node}}

    with pytest.raises(NodeRuntimeError, match="No vnc console ports available"):
        service.start_node(lab, 1)

    assert service._allocate_console_port("telnet") == 19500
    assert service._runtime_record("fixture-adopt", 1) is None


def test_allocate_console_port_returns_range_start_per_mode(monkeypatch, patched_settings):
    probed = []

    def fake_port_available(port, bind_host="127.0.0.1", protocol="tcp"):
        probed.append((port, bind_host))
        return True

    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(fake_port_available))
    service = NodeRuntimeService()
    assert service._allocate_console_port("telnet") == 15000
    assert service._allocate_console_port("vnc") == 25000
    assert service._allocate_console_port("rdp") == 35000
    # "serial" shares the telnet range — it exposes a telnet server too.
    assert service._allocate_console_port("serial") == 15000
    assert probed and {host for _port, host in probed} == {"0.0.0.0"}


def test_allocate_console_port_ignores_external_host_setting(monkeypatch, patched_settings):
    # #276: binding no longer switches on EXTERNAL_CONSOLE_HOST — the same
    # range port is allocated whether or not external links are advertised.
    probed = []

    def fake_port_available(port, bind_host="127.0.0.1", protocol="tcp"):
        probed.append((port, bind_host))
        return True

    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(fake_port_available))
    for external_host in ("192.168.7.9", ""):
        monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", external_host, raising=False)
        probed.clear()
        assert NodeRuntimeService()._allocate_console_port("telnet") == 15000
        assert probed[0] == (15000, "0.0.0.0")


def test_ssh_and_http_consoles_take_ports_from_their_own_ranges(monkeypatch, patched_settings):
    monkeypatch.setattr(
        patched_settings, "CONSOLE_PORT_RANGE_SSH", "20005-20010", raising=False
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "_port_available",
        staticmethod(lambda port, bind_host="127.0.0.1", protocol="tcp": True),
    )
    service = NodeRuntimeService()

    with service._reserve_console_ports():
        assert service._allocate_console_port("ssh") == 20005
        assert service._allocate_console_port("http") == 30001
        assert service._allocate_console_port("https") == 30002


def test_forward_ports_are_allocated_per_protocol(monkeypatch, patched_settings):
    monkeypatch.setattr(patched_settings, "PORT_FORWARD_RANGE", "41000-41003", raising=False)
    monkeypatch.setattr(
        NodeRuntimeService,
        "_port_available",
        staticmethod(lambda port, bind_host="127.0.0.1", protocol="tcp": port != 41001),
    )
    service = NodeRuntimeService()

    with service._reserve_console_ports():
        assert service._allocate_forward_port("tcp") == 41000
        assert service._allocate_forward_port("tcp") == 41002
        assert service._allocate_forward_port("udp") == 41000


def test_requested_forward_port_is_kept_once_per_protocol(monkeypatch, patched_settings):
    monkeypatch.setattr(
        NodeRuntimeService,
        "_port_available",
        staticmethod(lambda port, bind_host="127.0.0.1", protocol="tcp": port != 21501),
    )
    service = NodeRuntimeService()

    with service._reserve_console_ports():
        assert service._allocate_forward_port("tcp", requested_port=21500) == 21500
        assert service._allocate_forward_port("udp", requested_port=21500) == 21500
        with pytest.raises(NodeRuntimeError, match="already in use"):
            service._allocate_forward_port("tcp", requested_port=21500)
    with pytest.raises(NodeRuntimeError, match="already in use"):
        service._allocate_forward_port("tcp", requested_port=21501)


def test_allocate_console_port_skips_occupied_ports(monkeypatch, patched_settings):
    monkeypatch.setattr(
        patched_settings, "CONSOLE_PORT_RANGE_TELNET", "15123-15125", raising=False
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "_port_available",
        staticmethod(lambda port, bind_host="127.0.0.1", protocol="tcp": port != 15123),
    )
    assert NodeRuntimeService()._allocate_console_port("telnet") == 15124


def test_allocate_console_port_raises_when_range_exhausted(monkeypatch, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeError

    monkeypatch.setattr(
        patched_settings, "CONSOLE_PORT_RANGE_TELNET", "15123-15125", raising=False
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "_port_available",
        staticmethod(lambda port, bind_host="127.0.0.1", protocol="tcp": False),
    )
    with pytest.raises(NodeRuntimeError) as exc_info:
        NodeRuntimeService()._allocate_console_port("telnet")
    assert "15123-15125" in str(exc_info.value)


@pytest.mark.asyncio
async def test_qemu_start_binds_telnet_wildcard_when_external_host_set(
    monkeypatch, patched_settings, sample_lab
):
    recorded_popen = []
    _mock_runtime_binaries(monkeypatch)
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _fake_subprocess_run_factory([]),
    )

    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded_popen.append({"cmd": cmd})
        if stdout is not None:
            stdout.write(b"boot ok\n")
        return _FakeProcess(4321)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", lambda pid: SimpleNamespace(
        create_time=lambda: 111.0,
        cpu_percent=lambda interval=0.0: 7.2,
        memory_info=lambda: SimpleNamespace(rss=2048),
        wait=lambda timeout=5: None,
        is_running=lambda: True,
        status=lambda: "sleeping",
    ))
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "192.168.7.9", raising=False)

    response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )
    assert response["code"] == 200

    serial_args = [
        value
        for flag, value in zip(recorded_popen[0]["cmd"], recorded_popen[0]["cmd"][1:])
        if flag == "-serial"
        for value in [value]
    ]
    assert serial_args, "expected a -serial console argument"
    assert any(
        arg.startswith("telnet:0.0.0.0:") and arg.endswith(",server,nowait")
        for arg in serial_args
    )
    assert not any(arg.startswith("telnet::") for arg in serial_args)

    # The runtime record keeps reporting the same port the endpoint will
    # advertise externally.
    console = NodeRuntimeService().console_info(sample_lab, 1)
    port = console["port"]
    assert f"telnet:0.0.0.0:{port},server,nowait" in serial_args


@pytest.mark.asyncio
async def test_qemu_start_forwards_an_uplink_port_through_user_mode_networking(
    monkeypatch, patched_settings, sample_lab
):
    lab_path = patched_settings.LABS_DIR / "sample.json"
    lab = json.loads(lab_path.read_text())
    node = lab["nodes"]["1"]
    node["interfaces"] = [{"index": 0, "extras": {"uplink": True}}]
    node["extras"] = {
        "port_forwards": [{"protocol": "tcp", "host_port": 0, "target_port": 8080, "interface_index": 0}]
    }
    lab_path.write_text(json.dumps(lab))
    recorded_popen = []
    _mock_runtime_binaries(monkeypatch)
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _fake_subprocess_run_factory([]),
    )

    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded_popen.append({"cmd": cmd})
        if stdout is not None:
            stdout.write(b"boot ok\n")
        return _FakeProcess(4321)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", lambda pid: SimpleNamespace(
        create_time=lambda: 111.0,
        cpu_percent=lambda interval=0.0: 7.2,
        memory_info=lambda: SimpleNamespace(rss=2048),
        wait=lambda timeout=5: None,
        is_running=lambda: True,
        status=lambda: "sleeping",
    ))

    response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )
    assert response["code"] == 200

    runtime = NodeRuntimeService()._runtime_record(lab["id"], 1)
    assert runtime["port_forwards"] == [{
        "id": "rule-0", "protocol": "tcp", "host_port": 40001, "target_port": 8080,
        "interface_index": 0, "target_ip": "", "bind_bridge": None, "console_role": None,
        "proxy_pid": None, "mode": "slirp",
    }]
    assert "user,id=net0,hostfwd=tcp:0.0.0.0:40001-:8080" in runtime["command"]
    assert f"telnet:0.0.0.0:{runtime['console_port']},server,nowait" in runtime["command"]


@pytest.mark.asyncio
async def test_qemu_start_binds_range_port_wildcard_without_external_host(
    monkeypatch, patched_settings, sample_lab
):
    """#276: EXTERNAL_CONSOLE_HOST no longer switches the bind — a telnet
    console binds the explicit wildcard on its fixed-range port even with
    external launching disabled."""
    recorded_popen = []
    _mock_runtime_binaries(monkeypatch)
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _fake_subprocess_run_factory([]),
    )

    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded_popen.append({"cmd": cmd})
        if stdout is not None:
            stdout.write(b"boot ok\n")
        return _FakeProcess(4321)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", lambda pid: SimpleNamespace(
        create_time=lambda: 111.0,
        cpu_percent=lambda interval=0.0: 7.2,
        memory_info=lambda: SimpleNamespace(rss=2048),
        wait=lambda timeout=5: None,
        is_running=lambda: True,
        status=lambda: "sleeping",
    ))
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "", raising=False)

    response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )
    assert response["code"] == 200

    cmd = recorded_popen[0]["cmd"]
    serial_values = [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "-serial"]
    assert any(
        arg.startswith("telnet:0.0.0.0:") and arg.endswith(",server,nowait")
        for arg in serial_values
    )
    assert not any(arg.startswith("telnet::") for arg in serial_values)

    sample_lab_data = json.loads((patched_settings.LABS_DIR / "sample.json").read_text())
    console = NodeRuntimeService().console_info(sample_lab_data, 1)
    port = console["port"]
    assert 15000 <= port <= 20000
    assert f"telnet:0.0.0.0:{port},server,nowait" in serial_values


@pytest.mark.asyncio
async def test_qemu_start_vnc_binds_range_port_via_display_arithmetic(
    monkeypatch, patched_settings, sample_lab
):
    """#276: VNC consoles listen on their fixed-range port through display
    arithmetic — display = port - 5900 — so 5900 + display lands exactly on
    the allocated TCP port and the legacy 5900-5999 pool is gone."""
    recorded_popen = []
    _mock_runtime_binaries(monkeypatch)
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        _fake_subprocess_run_factory([]),
    )

    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded_popen.append({"cmd": cmd})
        if stdout is not None:
            stdout.write(b"boot ok\n")
        return _FakeProcess(4321)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", lambda pid: SimpleNamespace(
        create_time=lambda: 111.0,
        cpu_percent=lambda interval=0.0: 7.2,
        memory_info=lambda: SimpleNamespace(rss=2048),
        wait=lambda timeout=5: None,
        is_running=lambda: True,
        status=lambda: "sleeping",
    ))
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "192.168.7.9", raising=False)

    vnc_lab = dict(sample_lab)
    vnc_lab["nodes"] = {
        "1": {
            **sample_lab["nodes"]["1"],
            "console": "vnc",
        }
    }
    (patched_settings.LABS_DIR / "sample.json").write_text(json.dumps(vnc_lab))

    response = await labs.start_node(
        "sample.json", 1, current_user=SimpleNamespace(username="admin"), db=_unregistered_lab_db()
    )
    assert response["code"] == 200

    vnc_lab_data = json.loads((patched_settings.LABS_DIR / "sample.json").read_text())
    console = NodeRuntimeService().console_info(vnc_lab_data, 1)
    port = console["port"]
    assert 25000 <= port <= 30000

    cmd = recorded_popen[0]["cmd"]
    vnc_values = [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "-vnc"]
    assert vnc_values == [f"0.0.0.0:{port - 5900}"], vnc_values
    # Display arithmetic round-trip: the TCP listener sits on the port the
    # endpoint advertises.
    assert 5900 + int(vnc_values[0].rsplit(":", 1)[1]) == port


# ---------------------------------------------------------------------------
# External console endpoint (#269): GET /api/labs/{lab}/nodes/{id}/external-console
# ---------------------------------------------------------------------------
def _seed_runtime(settings, lab_id: str, node_id: int, **extra) -> None:
    """Inject a live runtime record for the external-console endpoint tests."""
    runtime_dir = Path(settings.TMP_DIR) / "node-runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    runtime = {
        "lab_id": lab_id,
        "node_id": node_id,
        "pid": 999999,
        "pid_create_time": 111.0,
        **extra,
    }
    with NodeRuntimeService._lock:
        NodeRuntimeService._registry[f"{lab_id}:{node_id}"] = runtime
        NodeRuntimeService._loaded = True
    (runtime_dir / f"{lab_id}-{node_id}.json").write_text(json.dumps(runtime))


def _enable_external_console(monkeypatch, settings, host: str = "192.168.7.9") -> None:
    monkeypatch.setattr(settings, "EXTERNAL_CONSOLE_HOST", host, raising=False)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: settings)


def _live_runtime(monkeypatch) -> None:
    monkeypatch.setattr(
        NodeRuntimeService, "_is_runtime_alive", lambda self, runtime: True
    )


@pytest.mark.asyncio
async def test_external_console_endpoint_emits_telnet_link(
    monkeypatch, patched_settings, sample_lab
):
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="telnet", console_port=47501)

    response = await labs.node_external_console(
        "sample.json",
        1,
        mode="primary",
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 200
    data = response["data"]
    assert data == {
        "mode": "primary",
        "scheme": "telnet",
        "host": "192.168.7.9",
        "port": 47501,
        "console": "telnet",
    }
    # host:port only — the URL surface must never embed credentials.
    assert "password" not in json.dumps(response).lower()
    assert "@" not in json.dumps(data)


@pytest.mark.parametrize(("mode", "scheme"), [("ssh", "ssh"), ("http", "http"), ("https", "https")])
@pytest.mark.asyncio
async def test_external_console_endpoint_advertises_network_consoles(
    monkeypatch, patched_settings, sample_lab, mode, scheme
):
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console=mode, console_port=30001)

    response = await labs.node_external_console(
        "sample.json",
        1,
        mode="primary",
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["data"] == {
        "mode": "primary", "scheme": scheme, "host": "192.168.7.9", "port": 30001, "console": mode,
    }


@pytest.mark.asyncio
async def test_external_console_endpoint_emits_vnc_link(
    monkeypatch, patched_settings, sample_lab
):
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="vnc", console_port=5902)

    response = await labs.node_external_console(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 200
    assert response["data"]["scheme"] == "vnc"
    assert response["data"]["port"] == 5902


@pytest.mark.asyncio
async def test_external_console_endpoint_emits_rdp_link_for_proxy_backed_docker_node(
    monkeypatch, patched_settings, sample_lab
):
    """Running rdp-mode nodes are docker-backed and proxy-fronted: the
    endpoint advertises the proxy's externally reachable host:port."""
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_alive", lambda pid: True
    )
    _seed_runtime(
        patched_settings,
        "lab-123",
        1,
        kind="docker",
        console="rdp",
        console_port=47530,
        console_proxy_pid=12345,
        container_name="nova-ve-lab-123-1",
    )

    response = await labs.node_external_console(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 200
    assert response["data"]["scheme"] == "rdp"
    assert response["data"]["host"] == "192.168.7.9"
    assert response["data"]["port"] == 47530


@pytest.mark.asyncio
async def test_external_console_endpoint_disabled_without_external_host(
    monkeypatch, patched_settings, sample_lab
):
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "", raising=False)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="telnet", console_port=47501)

    response = await labs.node_external_console(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 400
    assert "disabled" in response["message"].lower()


@pytest.mark.asyncio
async def test_external_console_endpoint_requires_registry_liveness(
    monkeypatch, patched_settings, sample_lab
):
    """A stale persisted status=2 must not yield a link — the runtime
    registry is the authority."""
    _enable_external_console(monkeypatch, patched_settings)

    response = await labs.node_external_console(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 400
    assert "not running" in response["message"].lower()


@pytest.mark.asyncio
async def test_external_console_endpoint_rejects_secondary_and_unknown_modes(
    monkeypatch, patched_settings, sample_lab
):
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="telnet", console_port=47501)
    user = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")

    response = await labs.node_external_console("sample.json", 1, mode="second", current_user=user)
    assert response["code"] == 400
    assert "secondary console" in response["message"].lower()

    response = await labs.node_external_console("sample.json", 1, mode="tertiary", current_user=user)
    assert response["code"] == 422


@pytest.mark.asyncio
async def test_external_console_endpoint_advertises_secondary_console(
    monkeypatch, patched_settings, sample_lab
):
    """#268 + #269 union: a node with a declared secondary console gets a
    native-launch link for it — scheme and port come from the secondary
    session, not the primary."""
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    lab_path = patched_settings.LABS_DIR / "sample.json"
    lab_data = json.loads(lab_path.read_text())
    lab_data["nodes"]["1"]["second_console"] = "vnc"
    lab_path.write_text(json.dumps(lab_data))
    _seed_runtime(
        patched_settings,
        "lab-123",
        1,
        kind="qemu",
        console="telnet",
        console_port=47501,
        second_console="vnc",
        second_console_port=5910,
    )
    user = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")

    response = await labs.node_external_console("sample.json", 1, mode="second", current_user=user)

    assert response["code"] == 200
    assert response["data"]["mode"] == "second"
    assert response["data"]["scheme"] == "vnc"
    assert response["data"]["host"] == "192.168.7.9"
    assert response["data"]["port"] == 5910
    assert response["data"]["console"] == "vnc"


@pytest.mark.asyncio
async def test_console_endpoint_resolves_secondary_mode(monkeypatch, patched_settings, sample_lab):
    """#788: the console-details endpoint resolves the secondary session on
    request, so the Node Info widget can show its mapped port."""
    _live_runtime(monkeypatch)
    lab_path = patched_settings.LABS_DIR / "sample.json"
    lab_data = json.loads(lab_path.read_text())
    lab_data["nodes"]["1"]["second_console"] = "vnc"
    lab_path.write_text(json.dumps(lab_data))
    _seed_runtime(
        patched_settings,
        "lab-123",
        1,
        kind="qemu",
        console="telnet",
        console_port=47501,
        second_console="vnc",
        second_console_port=5910,
    )
    user = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")

    response = await labs.node_console("sample.json", 1, mode="second", current_user=user)

    assert response["code"] == 200
    assert response["data"]["mode"] == "second"
    assert response["data"]["console"] == "vnc"
    assert response["data"]["port"] == 5910
    assert response["data"]["url"] == ""


@pytest.mark.asyncio
async def test_console_endpoint_defaults_to_primary_and_rejects_unknown_modes(
    monkeypatch, patched_settings, sample_lab
):
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="telnet", console_port=47501)
    user = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")

    response = await labs.node_console("sample.json", 1, current_user=user)
    assert response["code"] == 200
    assert response["data"]["console"] == "telnet"
    assert response["data"]["port"] == 47501

    response = await labs.node_console("sample.json", 1, mode="tertiary", current_user=user)
    assert response["code"] == 422


@pytest.mark.asyncio
async def test_external_console_endpoint_scopes_access_and_missing_lab(
    monkeypatch, patched_settings, sample_lab
):
    _enable_external_console(monkeypatch, patched_settings)
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="telnet", console_port=47501)

    async def find_lab(_service, path):
        return SimpleNamespace(owner="owner", id="lab-123") if path == "sample.json" else None

    monkeypatch.setattr(LabService, "get_lab_by_filename", find_lab)
    application = FastAPI()
    application.include_router(labs.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    application.dependency_overrides[labs.get_db] = lambda: None
    account = SimpleNamespace(username="trainee", role="user", html5=True, folder="/")
    application.dependency_overrides[labs.get_current_user] = lambda: account
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/labs/sample.json/nodes/1/external-console")
        assert response.status_code == 403
        account.role = "admin"
        response = await client.get("/api/labs/missing.json/nodes/1/external-console")
        assert response.json()["code"] == 404


def _serve_web_console(sample_lab, patched_settings) -> None:
    """Node 1 runs with an https console; the lab file and the runtime record agree."""
    sample_lab["nodes"]["1"]["console"] = "https"
    (patched_settings.LABS_DIR / "sample.json").write_text(json.dumps(sample_lab))
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="https", console_port=30443)


def _external_console_request(host_header: str) -> SimpleNamespace:
    return SimpleNamespace(
        url=SimpleNamespace(hostname="poisoned-by-proxy.invalid"),
        headers={"host": host_header, "x-forwarded-host": "evil.invalid"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host_header,expected_host",
    [
        ("lab.example.internal:8443", "lab.example.internal"),
        ("192.0.2.10:8000", "192.0.2.10"),
    ],
)
async def test_web_console_falls_back_to_the_browsing_address_when_external_host_unset(
    monkeypatch, patched_settings, sample_lab, host_header, expected_host
):
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "", raising=False)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    _live_runtime(monkeypatch)
    _serve_web_console(sample_lab, patched_settings)

    response = await labs.node_external_console(
        "sample.json",
        1,
        request=_external_console_request(host_header),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert response["code"] == 200
    assert response["data"] == {
        "mode": "primary", "scheme": "https", "host": expected_host, "port": 30443, "console": "https",
    }


@pytest.mark.asyncio
async def test_external_console_keeps_the_configured_host_over_the_browsing_address(
    monkeypatch, patched_settings, sample_lab
):
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "public.lab.example", raising=False)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    _live_runtime(monkeypatch)
    _serve_web_console(sample_lab, patched_settings)

    response = await labs.node_external_console(
        "sample.json",
        1,
        request=_external_console_request("10.0.0.5:5173"),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert response["code"] == 200
    assert response["data"]["host"] == "public.lab.example"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_host",
    [
        "evil.com@attacker",
        "bad host",
        "a/b",
        "127.0.0.1\r\n",
        "[2001:db8::1",
        "host:99999",
        "[fe80::1%2f?x=1#y]:8443",
        "fe80::1%eth0",
        "lab.example:²",
        "[2001:db8::1]:²",
        "lab.example:٨٠",
        "[2001:db8::1]:8443",
        "2001:db8::1",
    ],
)
async def test_web_console_rejects_a_malformed_browsing_address_and_ignores_x_forwarded_host(
    monkeypatch, patched_settings, sample_lab, bad_host
):
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "", raising=False)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    _live_runtime(monkeypatch)
    _serve_web_console(sample_lab, patched_settings)

    response = await labs.node_external_console(
        "sample.json",
        1,
        request=_external_console_request(bad_host),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert response["code"] == 400
    assert "no externally reachable console host" in response["message"].lower()


@pytest.mark.asyncio
async def test_web_console_on_another_host_needs_the_configured_host(
    monkeypatch, patched_settings, sample_lab
):
    monkeypatch.setattr(patched_settings, "EXTERNAL_CONSOLE_HOST", "", raising=False)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    _live_runtime(monkeypatch)
    _serve_web_console(sample_lab, patched_settings)
    monkeypatch.setattr(
        NodeRuntimeService,
        "console_info",
        lambda self, data, node_id, mode="primary": {"host": "127.0.0.1", "port": 30443, "console": "https"},
    )
    monkeypatch.setattr(labs.cluster_registry, "remote", lambda lab_id, node_id: {"host_id": "other", "state": "running"})

    response = await labs.node_external_console(
        "sample.json",
        1,
        request=_external_console_request("console.local:8443"),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert response["code"] == 400
    assert "no externally reachable console host" in response["message"].lower()


@pytest.mark.asyncio
async def test_node_console_clears_url_for_http_and_https(
    monkeypatch, patched_settings, sample_lab
):
    _live_runtime(monkeypatch)
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="https", console_port=30443)

    response = await labs.node_console(
        "sample.json",
        1,
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert response["code"] == 200
    assert response["data"]["console"] == "https"
    assert response["data"]["url"] == ""


@pytest.mark.asyncio
async def test_list_nodes_clears_url_for_http_and_https(
    monkeypatch, patched_settings, sample_lab
):
    _live_runtime(monkeypatch)
    sample_lab["nodes"]["1"]["console"] = "https"
    (patched_settings.LABS_DIR / "sample.json").write_text(json.dumps(sample_lab))
    _seed_runtime(patched_settings, "lab-123", 1, kind="qemu", console="https", console_port=30443)

    response = await labs.list_nodes(
        "sample.json",
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert response["code"] == 200
    assert response["data"]["1"]["console"] == "https"
    assert response["data"]["1"]["url"] == ""


def test_guacamole_telnet_font_params_follow_settings(monkeypatch):
    """#283: font-name rides the operator-configurable default; an empty
    setting omits the parameter entirely instead of sending an invalid
    empty font name to guacd."""
    settings = SimpleNamespace(GUACAMOLE_TERMINAL_FONT_NAME="", GUACAMOLE_TERMINAL_FONT_SIZE=12)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: settings)

    settings.GUACAMOLE_TERMINAL_FONT_NAME = "JetBrainsMono Nerd Font Mono"
    params = guacamole_connection_parameters("h", 1, "telnet", {}, disable_auth=True, rdp_options={})
    assert params["font-name"] == "JetBrainsMono Nerd Font Mono"
    assert params["font-size"] == "12"

    settings.GUACAMOLE_TERMINAL_FONT_NAME = ""
    params = guacamole_connection_parameters("h", 1, "telnet", {}, disable_auth=True, rdp_options={})
    assert "font-name" not in params

    # Non-terminal protocols never carry font parameters.
    params = guacamole_connection_parameters("h", 1, "vnc", {}, disable_auth=True, rdp_options={})
    assert "font-name" not in params


@pytest.mark.parametrize(
    "state, expected",
    [
        ((True, "novebridge", True), True),  # on this link's bridge → unplugged
        ((True, "other-bridge", True), False),  # on another bridge → untouched
        ((True, None, True), False),  # already unplugged
        ((False, None, False), False),  # TAP gone (node stopped)
    ],
)
def test_detach_tap_interface_only_unplugs_from_the_links_bridge(
    monkeypatch, patched_settings, _us203_instance_id, state, expected
):
    from app.services import host_net

    tap = host_net.tap_name("lab-tap", 4, 1)
    seen: list[str] = []
    unplugged: list[str] = []
    monkeypatch.setattr(host_net, "link_state", lambda name: seen.append(name) or state)
    monkeypatch.setattr(host_net, "link_set_nomaster", lambda name: unplugged.append(name))

    result = NodeRuntimeService().detach_tap_interface("lab-tap", 4, 1, "novebridge")

    assert result is expected
    assert seen == [tap]
    assert unplugged == ([tap] if expected else [])


def test_detach_tap_interface_tolerates_concurrent_removal(
    monkeypatch, patched_settings, _us203_instance_id
):
    from app.services import host_net

    def gone(name):
        raise host_net.HostNetEINVAL("no such device", returncode=1, stderr="")

    monkeypatch.setattr(host_net, "link_state", lambda name: (True, "novebridge", True))
    monkeypatch.setattr(host_net, "link_set_nomaster", gone)

    assert NodeRuntimeService().detach_tap_interface("lab-tap", 4, 1, "novebridge") is False


@pytest.mark.parametrize(
    "state, expect_master, expected",
    [
        ((True, None, False), True, True),  # unplugged TAP → plugged + up
        ((True, "novebridge", False), False, True),  # already on it → just up
        ((True, "other-bridge", True), True, True),  # moved to this bridge
        ((False, None, False), False, False),  # no TAP → wait for restart
    ],
)
def test_attach_tap_interface_plugs_boot_time_tap(
    monkeypatch, patched_settings, _us203_instance_id, state, expect_master, expected
):
    from app.services import host_net

    tap = host_net.tap_name("lab-tap", 4, 1)
    mastered: list[tuple] = []
    raised: list[str] = []
    monkeypatch.setattr(host_net, "link_state", lambda name: state)
    monkeypatch.setattr(
        host_net,
        "link_master_any",
        lambda name, bridge, *, driver=None: mastered.append((name, bridge, driver)),
    )
    monkeypatch.setattr(host_net, "link_up", lambda name: raised.append(name))

    result = NodeRuntimeService().attach_tap_interface(
        "lab-tap", 4, 1, "novebridge", driver="linux_bridge"
    )

    assert result is expected
    assert mastered == ([(tap, "novebridge", "linux_bridge")] if expect_master else [])
    assert raised == ([tap] if expected else [])


def test_dynamips_console_proxy_watches_the_hypervisor_of_the_node(monkeypatch) -> None:
    """The loopback console proxy is tied to the hypervisor that owns the console port."""
    from app.services import host_net
    from app.services.runtime import dynamips

    launcher_record = {
        "console_internal_port": 21001,
        "hypervisor_pid": 4242,
        "vm_name": "nv_lab-dynamips_n1",
        "vm_id": 1,
        "platform": "c7200",
        "hypervisor_port": 17200,
        "work_dir": "/tmp/fixture",
        "image": "/images/c7200.image",
        "idle_pc": "0x1",
        "tap_names": [],
    }
    launcher = SimpleNamespace(
        start_node=lambda **kwargs: launcher_record, stop_node=lambda record: None
    )
    monkeypatch.setattr(dynamips.DynamipsLauncher, "instance", classmethod(lambda cls: launcher))
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_qemu_attachments", lambda lab_data, node: [])
    monkeypatch.setattr(service, "_ensure_attachment_bridges", lambda lab_data, attachments: None)
    monkeypatch.setattr(service, "_dynamips_template_for_node", lambda node: {"platform": "c7200"})
    monkeypatch.setattr(service, "_allocate_console_port", lambda mode: 21000)
    started: list[dict] = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **kwargs: started.append(kwargs) or 9002,
    )

    runtime = service._start_dynamips_node({"id": "lab-dynamips"}, {"id": 1})

    assert started == [
        {
            "node_pid": 0,
            "listen_port": 21000,
            "target_port": 21001,
            "log_id": host_net.console_proxy_log_id("lab-dynamips", 1),
            "watch_pid": 4242,
        }
    ]
    assert runtime["console_proxy_pid"] == 9002
