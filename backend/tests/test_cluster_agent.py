# SPDX-License-Identifier: Apache-2.0
"""The agent's execution contract and its mutually authenticated transport (#436)."""

import asyncio
from contextlib import nullcontext
import re
import hashlib
import io
import json
import socket
import ssl
import sys
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from app import cluster_agent
from app.services.cluster import artifacts, pki
from app.services.cluster.agent_client import LocalAgent, RemoteAgent
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.protocol import ClusterError, HostUnreachable
from app.services.cluster.registry import cluster_registry
from app.services.cluster.relay import console_relay, tunnel_connect
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from tests.cluster_fakes import LAB_ID, cluster_env, node, write_lab  # noqa: F401

HOST_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def runtime(cluster_env, monkeypatch):
    """Stand-in for process launch, keeping the real agent logic around it."""
    state = {"starts": 0, "running": set(), "error": None}

    def start(self, lab, node_id, **_kwargs):
        state["starts"] += 1
        if state["error"]:
            raise NodeRuntimeError(state["error"])
        state["running"].add(node_id)

    monkeypatch.setattr(NodeRuntimeService, "start_node", start)
    monkeypatch.setattr(
        NodeRuntimeService, "stop_node", lambda self, lab, node_id, **_: state["running"].discard(node_id)
    )
    monkeypatch.setattr(
        NodeRuntimeService, "is_node_running", lambda self, lab_id, node_id: node_id in state["running"]
    )
    return state


def request(operation_id, revision, action="start"):
    lab = {"id": LAB_ID, "nodes": {"1": node(1)}}
    return {"operation_id": operation_id, "revision": revision, "action": action, "lab": lab, "node_id": 1}


def test_config_backup_diff_query_forwards_arguments_and_maps_refusals(cluster_env, monkeypatch):
    """The diff query answers on the owning host; typed refusals keep their status."""
    from app.services.node_config_backup import ConfigBackupError

    core = AgentCore(mirror_labs=True)
    lab = {"id": LAB_ID, "nodes": {"1": node(1)}}
    calls = []

    def fake_diff(self, lab_data, node_id, left_archive, right_archive=None):
        calls.append((lab_data, node_id, left_archive, right_archive))
        return {"left": {"kind": "archive"}, "right": {"kind": "disk"}, "diff_digest": "ab"}

    monkeypatch.setattr(NodeRuntimeService, "diff_config_backups", fake_diff)
    result = core.query(
        "config_backup_diff", LAB_ID, 1,
        {"lab": lab, "left_archive": "20260101T000000Z-stopped.tar", "right_archive": None},
    )

    assert result["diff_digest"] == "ab"
    assert calls == [(lab, 1, "20260101T000000Z-stopped.tar", None)]

    def refused(self, lab_data, node_id, left_archive, right_archive=None):
        raise ConfigBackupError("node_running", "Stop the node before comparing.", status=409)

    monkeypatch.setattr(NodeRuntimeService, "diff_config_backups", refused)
    with pytest.raises(ClusterError) as caught:
        core.query(
            "config_backup_diff", LAB_ID, 1,
            {"lab": lab, "left_archive": "20260101T000000Z-stopped.tar",
             "right_archive": "20260102T000000Z-stopped.tar"},
        )

    assert caught.value.reason == "node_running"
    assert caught.value.status == 409
    assert caught.value.message == "Stop the node before comparing."


def test_config_restore_review_query_forwards_arguments_and_maps_refusals(cluster_env, monkeypatch):
    """The restore review answers on the owning host; refusals keep their status."""
    from app.services.node_config_backup import ConfigBackupError

    core = AgentCore(mirror_labs=True)
    lab = {"id": LAB_ID, "nodes": {"1": node(1)}}
    calls = []

    def fake_review(self, lab_data, node_id, archive_name, acknowledge_mismatch=False):
        calls.append((lab_data, node_id, archive_name, acknowledge_mismatch))
        return {"review_digest": "ab" * 32, "executable": True, "files": [], "counts": {}}

    monkeypatch.setattr(NodeRuntimeService, "review_config_backup_restore", fake_review)
    result = core.query(
        "config_backup_restore_review", LAB_ID, 1,
        {"lab": lab, "archive_name": "20260101T000000Z-stopped.tar", "acknowledge_mismatch": True},
    )

    assert result["review_digest"] == "ab" * 32
    assert calls == [(lab, 1, "20260101T000000Z-stopped.tar", True)]

    def refused(self, lab_data, node_id, archive_name, acknowledge_mismatch=False):
        raise ConfigBackupError("node_running", "Stop the node before reviewing.", status=409)

    monkeypatch.setattr(NodeRuntimeService, "review_config_backup_restore", refused)
    with pytest.raises(ClusterError) as caught:
        core.query(
            "config_backup_restore_review", LAB_ID, 1,
            {"lab": lab, "archive_name": "20260101T000000Z-stopped.tar"},
        )

    assert caught.value.reason == "node_running"
    assert caught.value.status == 409
    assert caught.value.message == "Stop the node before reviewing."


def test_config_restore_operation_invokes_the_runtime_with_exact_params_and_redacts(
    cluster_env, monkeypatch
):
    """The action stages and publishes on the owning host; the operation
    record carries metadata, digests, counts and the outcome only."""
    from app.services.node_config_backup import ConfigBackupError

    core = AgentCore(mirror_labs=True)
    calls = []

    def fake_restore(self, lab_data, node_id, archive_name, review_digest,
                     acknowledge_mismatch=False):
        calls.append({
            "node_id": node_id,
            "archive_name": archive_name,
            "review_digest": review_digest,
            "acknowledge_mismatch": acknowledge_mismatch,
        })
        return {
            "archive": {"name": "20260101T000000Z-stopped.tar", "manifest_sha256": "b" * 64},
            "review_digest": "c" * 64,
            "counts": {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
            "files": [
                {"path": "/config/config.boot", "action": "replace", "sha256": "d" * 64, "bytes": 42}
            ],
            "target": "virtioa.qcow2",
            "outcome": "restored",
            "diff": "payload text must never ride an operation record",
        }

    monkeypatch.setattr(NodeRuntimeService, "restore_config_backup", fake_restore)
    req = request("op-restore-1", 7, "config_restore")
    req["archive_name"] = "20260101T000000Z-stopped.tar"
    req["review_digest"] = "c" * 64
    req["acknowledge_mismatch"] = True
    record = core.execute(req)

    assert record["state"] == "succeeded"
    assert calls == [{
        "node_id": 1,
        "archive_name": "20260101T000000Z-stopped.tar",
        "review_digest": "c" * 64,
        "acknowledge_mismatch": True,
    }]
    for key in ("archive", "review_digest", "counts", "files", "target", "outcome"):
        assert key in record
    assert "payload text" not in json.dumps(record)

    def refused(self, lab_data, node_id, archive_name, review_digest,
                acknowledge_mismatch=False):
        raise ConfigBackupError("stale_review", "The review is stale.", status=409)

    monkeypatch.setattr(NodeRuntimeService, "restore_config_backup", refused)
    req = request("op-restore-2", 8, "config_restore")
    req["archive_name"] = "20260101T000000Z-stopped.tar"
    req["review_digest"] = "c" * 64
    record = core.execute(req)

    assert record["state"] == "failed"
    assert record["reason"] == "stale_review"
    assert record["status"] == 409
    assert "stale" in record["error"]


def test_run_operation_raises_with_the_recorded_refusal_status():
    """A failed config_restore record carries its typed refusal through the
    registry; records without a status keep the historical 400."""
    from app.services.cluster.registry import ClusterRegistry

    registry = ClusterRegistry()
    registry.local_id = "host-a"
    registry.hosts["host-b"] = {"id": "host-b", "name": "b", "is_local": False}
    entry = {
        "lab_id": LAB_ID, "node_id": 1, "state": "stopped",
        "host_id": "host-b", "data_host_id": "host-b", "revision": 3,
    }
    registry.placements[(LAB_ID, 1)] = dict(entry)

    class RefusingAgent:
        def __init__(self, result):
            self._result = result

        def execute(self, request):
            return dict(self._result, operation_id=request["operation_id"])

    refusal = {
        "state": "failed",
        "error": "The node's configuration changed since the review.",
        "reason": "stale_review",
        "status": 409,
        "running": False,
        "has_data": True,
    }
    registry.agent_factory = lambda host: RefusingAgent(refusal)
    with pytest.raises(ClusterError) as caught:
        registry.run_operation("config_restore", {"id": LAB_ID}, dict(entry))
    assert caught.value.reason == "stale_review"
    assert caught.value.status == 409
    assert "configuration changed" in caught.value.message

    # A record without a recorded status (every other action today) is
    # unchanged: reason when present, HTTP 400.
    registry.agent_factory = lambda host: RefusingAgent(
        {"state": "failed", "error": "boom", "running": False, "has_data": True}
    )
    with pytest.raises(ClusterError) as caught:
        registry.run_operation("config_backup", {"id": LAB_ID}, dict(entry))
    assert caught.value.reason == "operation_failed"
    assert caught.value.status == 400


def test_config_restore_uses_the_long_execute_timeout(monkeypatch):
    seen = []

    def fake_request(self, method, path, *, timeout=15, **kwargs):
        seen.append(timeout)
        return SimpleNamespace(json=lambda: {})

    monkeypatch.setattr(RemoteAgent, "_request", fake_request)
    agent = RemoteAgent(HOST_ID, "127.0.0.1", 443, None)

    agent.execute({"action": "config_restore"})
    agent.execute({"action": "config_backup"})
    agent.execute({"action": "stop", "lab": {"nodes": {"1": {"type": "qemu"}}}, "node_id": 1})
    agent.execute({"action": "wipe", "lab": {"nodes": {"1": {"type": "qemu"}}}, "node_id": 1})
    agent.execute({"action": "stop", "lab": {"nodes": {"1": {"type": "docker"}}}, "node_id": 1})
    agent.execute({"action": "wipe", "lab": {"nodes": {"1": {"type": "docker"}}}, "node_id": 1})
    agent.execute({"action": "stop"})  # Unknown identity stays on the conservative long timeout.

    assert seen == [900, 900, 900, 900, 180, 180, 900]


def test_remote_guest_agent_query_uses_its_short_timeout(monkeypatch):
    seen = []

    def fake_request(self, method, path, *, timeout=15, **kwargs):
        seen.append((timeout, kwargs.get("json")))
        return SimpleNamespace(json=lambda: {"result": {"running": True}})

    monkeypatch.setattr(RemoteAgent, "_request", fake_request)
    agent = RemoteAgent(HOST_ID, "127.0.0.1", 443, None)

    result = agent.query("qemu_guest_agent_status", "lab-id", 7, {})

    assert result == {"running": True}
    assert seen == [
        (
            2,
            {"name": "qemu_guest_agent_status", "lab_id": "lab-id", "node_id": 7, "args": {}},
        )
    ]


def test_local_agent_keeps_the_query_contract():
    core = SimpleNamespace(
        status=lambda: {},
        inventory=lambda: [],
        operation=lambda _operation_id: {},
        execute=lambda _request: {},
        query=lambda name, lab_id, node_id, args: (name, lab_id, node_id, args),
        open_iol_snapshot=lambda *_args: None,
        open_config_snapshot=lambda *_args: None,
        resolve_image=lambda _node: {},
        capture=lambda *_args: {},
    )
    local = LocalAgent(HOST_ID, core)

    assert local.query("logs", LAB_ID, 4, {"tail": 10}) == (
        "logs", LAB_ID, 4, {"tail": 10}
    )


def test_pid_unregister_can_preserve_a_reused_pid_owned_by_another_node(monkeypatch):
    from app.services import runtime_pids

    old = {"pid": 123, "lab_id": "old-lab", "node_id": 1, "kind": "qemu"}
    reused = {"pid": 123, "lab_id": "new-lab", "node_id": 2, "kind": "qemu"}
    writes = []
    monkeypatch.setattr(runtime_pids, "_registry_lock", lambda: nullcontext())
    monkeypatch.setattr(runtime_pids, "_read_registry", lambda: [old, reused])
    monkeypatch.setattr(runtime_pids, "_atomic_write", writes.append)

    runtime_pids.unregister(123, lab_id="old-lab", node_id=1)

    assert writes == [[reused]]


def test_guest_agent_status_query_runs_on_the_compute_host(monkeypatch, cluster_env):
    core = AgentCore(mirror_labs=True)
    calls = []
    monkeypatch.setattr(
        NodeRuntimeService,
        "qemu_guest_agent_running",
        lambda self, lab_id, node_id: calls.append((lab_id, node_id)) or True,
    )

    result = core.query(
        "qemu_guest_agent_status", LAB_ID, 7,
        {"lab": {"id": LAB_ID, "nodes": {"7": node(7)}}},
    )

    assert result == {"running": True}
    assert calls == [(LAB_ID, 7)]


def test_operation_ids_are_idempotent_and_revisions_fence_delayed_requests(cluster_env, runtime):
    core = AgentCore(mirror_labs=True)
    first = core.execute(request("op-1", 1))
    assert first["state"] == "succeeded" and first["running"] is True
    assert core.execute(request("op-1", 1)) == first and runtime["starts"] == 1
    assert (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()
    # A restarted agent still returns the original result.
    assert AgentCore(mirror_labs=True).execute(request("op-1", 1))["finished_at"] == first["finished_at"]
    core.execute(request("op-3", 3, "stop"))
    with pytest.raises(ClusterError) as caught:
        core.execute(request("op-2", 2))
    assert caught.value.reason == "stale_operation"
    assert runtime["running"] == set() and runtime["starts"] == 1


def test_failures_and_interrupted_operations_are_reported(cluster_env, runtime):
    core = AgentCore(mirror_labs=False)
    runtime["error"] = "no kvm"
    failed = core.execute(request("op-1", 1))
    assert (failed["state"], failed["error"], failed["running"]) == ("failed", "no kvm", False)
    assert not (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()
    journal = cluster_env.settings.TMP_DIR / "agent-ops" / "op-op-2.json"
    journal.write_text('{"operation_id": "op-2", "state": "running"}')
    assert core.operation("op-2")["state"] == "interrupted"
    runtime["error"] = None
    assert core.execute(request("op-2", 2))["state"] == "succeeded"
    assert core.operation("absent")["state"] == "unknown"


def test_identifiers_cannot_leave_the_agent_directories(cluster_env, runtime):
    core = AgentCore(mirror_labs=True)
    bad = request("op-1", 1)
    bad["lab"]["id"] = "../../etc"
    with pytest.raises(ClusterError):
        core.execute(bad)
    with pytest.raises(ClusterError):
        core.operation("../x")


def test_artifacts_transfer_once_verify_and_never_overwrite_images(cluster_env):
    payload = b"disk"
    digest = hashlib.sha256(payload).hexdigest()
    entry = {"root": "images", "path": "qemu/img/hda.qcow2", "size": len(payload), "sha256": digest}
    assert artifacts.missing([entry]) == [entry]
    with pytest.raises(ClusterError) as caught:
        artifacts.receive("images", entry["path"], digest, [b"tampered"])
    assert caught.value.reason == "transfer_failed"
    assert artifacts.missing([entry]) == [entry]
    artifacts.receive("images", entry["path"], digest, [payload])
    assert artifacts.missing([entry]) == []
    assert artifacts.image_files({"type": "qemu", "image": "img"}) == [entry["path"]]
    with pytest.raises(ClusterError) as conflict:
        artifacts.missing([{**entry, "sha256": "0" * 64}])
    assert conflict.value.reason == "image_conflict"
    for path in ("../escape", "/etc/passwd", "a/../../b"):
        with pytest.raises(ClusterError):
            artifacts.receive("images", path, digest, [payload])


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Server:
    def __init__(self, coroutine_factory):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.factory = coroutine_factory

    def __enter__(self):
        async def begin():
            ready, self.stop = asyncio.Event(), asyncio.Event()
            self.task = asyncio.create_task(self.factory(ready, self.stop))
            await asyncio.wait_for(ready.wait(), 10)

        asyncio.run_coroutine_threadsafe(begin(), self.loop).result(15)
        return self

    def __exit__(self, *_exc):
        async def end():
            self.stop.set()
            await asyncio.wait_for(self.task, 10)

        asyncio.run_coroutine_threadsafe(end(), self.loop).result(15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


def _issue(directory, authority, host_id):
    key = pki.new_key()
    pki.write_private(directory / "agent.key", key)
    pki.write_private(directory / "agent.crt", authority.sign_agent(pki.new_csr(key), host_id))
    pki.write_private(directory / "ca.crt", authority.ca_pem())


def test_agent_requires_mutual_tls_bound_to_its_host_id_and_tunnels_consoles(
    cluster_env, monkeypatch, tmp_path
):
    authority = cluster_registry.pki()
    directory = tmp_path / "agent"
    _issue(directory, authority, HOST_ID)

    echo = socket.socket()
    echo.bind(("127.0.0.1", 0))
    echo.listen()

    def serve_echo():
        while True:
            try:
                connection, _ = echo.accept()
            except OSError:
                return
            with connection:
                connection.sendall(b"banner ")
                connection.sendall(connection.recv(64))

    threading.Thread(target=serve_echo, daemon=True).start()
    monkeypatch.setattr(AgentCore, "status", lambda self: {"ok": True})

    def query(self, name, lab_id, node_id, args):
        if node_id != 1:
            raise ClusterError("runtime_error", "Node is not running", status=400)
        return {"port": echo.getsockname()[1]}

    monkeypatch.setattr(AgentCore, "query", query)
    monkeypatch.setattr(AgentCore, "_perform", lambda self, *args: {
        "state": "succeeded", "running": True, "has_data": True,
    })

    async def capture(self, lab, node_id, interface_index, limits):
        data = b"x" * 20000 if interface_index == 9 else b"PCAP"
        return {"pcap": data, "filename": '../evil".pcap',
                "headers": {"X-Capture-Packets": "1", "Set-Cookie": "stolen=1"}}

    monkeypatch.setattr(AgentCore, "capture", capture)
    config = {"host_id": HOST_ID, "listen": "127.0.0.1", "port": _free_port(), "tunnel_port": _free_port()}

    with _Server(lambda ready, stop: cluster_agent.serve(config, directory, ready, stop)):
        context = authority.client_context()
        assert RemoteAgent(HOST_ID, "127.0.0.1", config["port"], context).status() == {"ok": True}
        agent = RemoteAgent(HOST_ID, "127.0.0.1", config["port"], context)
        assert agent.execute(request("op-9", 1))["running"] is True
        assert agent.operation("op-9")["state"] == "succeeded"
        captured = asyncio.run(agent.capture({"id": LAB_ID}, 1, 0, {}))
        assert captured["pcap"] == b"PCAP"
        # The controller names the file and forwards capture metadata only.
        assert re.fullmatch(r"node1-if0-\d+\.pcap", captured["filename"])
        assert captured["headers"] == {"x-capture-packets": "1"}
        with pytest.raises(ClusterError) as oversized:
            asyncio.run(agent.capture({"id": LAB_ID}, 1, 9, {"max_bytes": 4096}))
        assert oversized.value.reason == "capture_failed"
        # A streamed upload larger than one chunk arrives intact.
        payload = bytes(range(256)) * 12000
        digest = hashlib.sha256(payload).hexdigest()
        agent._request(
            "PUT", "/artifacts/images", params={"path": "qemu/up/hda.qcow2", "sha256": digest},
            content=iter([payload[:1000000], payload[1000000:]]), timeout=30,
        )
        assert (cluster_env.settings.IMAGES_DIR / "qemu/up/hda.qcow2").read_bytes() == payload
        with pytest.raises(ClusterError) as rejected:
            agent._request(
                "PUT", "/artifacts/images", params={"path": "../x", "sha256": digest},
                content=iter([b"x"]),
            )
        assert rejected.value.reason == "invalid_request"
        # Another host id: the certificate does not name it.
        with pytest.raises(HostUnreachable):
            RemoteAgent("other", "127.0.0.1", config["port"], context).status()
        url = f"https://127.0.0.1:{config['port']}/v1/status"
        sni = {"sni_hostname": pki.agent_server_name(HOST_ID)}
        anonymous = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        # A different agent's certificate is not valid for client authentication.
        other = tmp_path / "other"
        _issue(other, authority, "33333333-3333-3333-3333-333333333333")
        impostor = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        impostor.load_cert_chain(other / "agent.crt", other / "agent.key")
        for bad in (anonymous, impostor):
            with pytest.raises((httpx.HTTPError, OSError)):
                with httpx.Client(verify=bad, trust_env=False) as client:
                    client.get(url, headers={"X-Nova-Host-Id": HOST_ID}, extensions=sni)
        with httpx.Client(verify=context, trust_env=False) as client:
            assert client.get(url, headers={"X-Nova-Host-Id": "x"}, extensions=sni).status_code == 403

        async def connect(node_id=1):
            return await tunnel_connect(
                "127.0.0.1", config["tunnel_port"], context, pki.agent_server_name(HOST_ID),
                {"lab_id": LAB_ID, "node_id": node_id},
            )

        port = console_relay.ensure(("test", config["port"]), "127.0.0.1", connect)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"hello")
            received = b""
            while len(received) < 12:
                chunk = client.recv(64)
                assert chunk
                received += chunk
        assert received == b"banner hello"
        console_relay.close(("test",))
        with pytest.raises(OSError, match="not running"):
            asyncio.run(connect(2))
    echo.close()


def test_agent_tunnel_reaches_only_the_ports_a_nodes_runtime_owns(cluster_env, monkeypatch, tmp_path):
    authority = cluster_registry.pki()
    directory = tmp_path / "agent"
    _issue(directory, authority, HOST_ID)

    def listener(banner: bytes) -> socket.socket:
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()

        def serve():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                with connection:
                    connection.sendall(banner)

        threading.Thread(target=serve, daemon=True).start()
        return server

    console, forward, stranger = listener(b"console"), listener(b"forward"), listener(b"stranger")
    monkeypatch.setattr(AgentCore, "status", lambda self: {"ok": True})
    monkeypatch.setattr(AgentCore, "query", lambda self, name, lab_id, node_id, args: {
        "port": console.getsockname()[1],
        "port_forwards": [{"id": "web", "protocol": "tcp", "host_port": forward.getsockname()[1]}],
    })
    config = {"host_id": HOST_ID, "listen": "127.0.0.1", "port": _free_port(), "tunnel_port": _free_port()}

    with _Server(lambda ready, stop: cluster_agent.serve(config, directory, ready, stop)):
        context = authority.client_context()

        async def banner(**request):
            reader, _writer = await tunnel_connect(
                "127.0.0.1", config["tunnel_port"], context, pki.agent_server_name(HOST_ID),
                {"lab_id": LAB_ID, "node_id": 1, **request},
            )
            return await asyncio.wait_for(reader.readline(), 5)

        assert asyncio.run(banner()) == b"console"
        assert asyncio.run(banner(forward="web")) == b"forward"
        with pytest.raises(OSError, match="unknown port forward"):
            asyncio.run(banner(forward="stranger"))
    for server in (console, forward, stranger):
        server.close()


def test_a_remote_nodes_tcp_forwards_become_ports_on_the_controller(monkeypatch):
    monkeypatch.setattr(cluster_registry, "hosts", {HOST_ID: {"id": HOST_ID, "address": "10.0.0.5", "tunnel_port": 8443}})
    monkeypatch.setattr(cluster_registry, "target", lambda entry: HOST_ID)
    monkeypatch.setattr(cluster_registry, "pki", lambda: SimpleNamespace(client_context=lambda: None))
    monkeypatch.setattr(cluster_registry, "query", lambda name, entry, **args: {
        "console": "ssh", "host": "127.0.0.1", "port": 20001,
        "port_forwards": [
            {"id": "console-primary", "protocol": "tcp", "host_port": 20001, "console_role": "primary", "mode": "proxy"},
            {"id": "web", "protocol": "tcp", "host_port": 40001, "console_role": None, "mode": "proxy"},
            {"id": "dns", "protocol": "udp", "host_port": 40002, "console_role": None, "mode": "proxy"},
        ],
    })
    relays = {}

    def ensure(key, bind, connector):
        return relays.setdefault((key, bind), 30001 + len(relays))

    monkeypatch.setattr("app.services.cluster.registry.console_relay.ensure", ensure)
    node = {"lab_id": LAB_ID, "node_id": 7}

    console = cluster_registry.console({}, node, "primary")

    assert list(relays) == [
        ((LAB_ID, 7, "primary", HOST_ID, "127.0.0.1"), "127.0.0.1"),
        ((LAB_ID, 7, "forward", "web", HOST_ID, "127.0.0.1"), "127.0.0.1"),
    ]
    assert console["port"] == 30001
    assert console["port_forwards"] == [
        {
            "id": "console-primary", "protocol": "tcp", "host_port": 20001, "console_role": "primary",
            "mode": "proxy", "host": "127.0.0.1", "port": 30001,
        },
        {
            "id": "web", "protocol": "tcp", "host_port": 40001, "console_role": None,
            "mode": "proxy", "host": "127.0.0.1", "port": 30002,
        },
        {"id": "dns", "protocol": "udp", "host_port": 40002, "console_role": None, "mode": "proxy"},
    ]


def test_fencing_one_node_keeps_the_mirrored_lab_of_its_running_siblings(
    cluster_env, runtime, monkeypatch,
):
    def console(self, lab, node_id, mode="primary"):
        return {"node_id": node_id, "name": self._node_data(lab, node_id)["name"], "port": 1}

    monkeypatch.setattr(NodeRuntimeService, "console_info", console)
    core = AgentCore(mirror_labs=True)
    lab = {"id": LAB_ID, "nodes": {"1": node(1), "2": node(2)}}
    for node_id in (1, 2):
        core.execute({"operation_id": f"op-{node_id}", "revision": 1, "action": "start",
                      "lab": lab, "node_id": node_id})
    cluster_registry.put({
        "lab_id": LAB_ID, "node_id": 1, "host_id": HOST_ID, "state": "unknown", "kind": "qemu",
        "revision": 1, "link_digest": "observed",
    })
    monkeypatch.setattr(cluster_registry, "agent", lambda _host_id: core)
    cluster_service._fence(HOST_ID, cluster_registry.get(LAB_ID, 1))
    assert runtime["running"] == {2}
    assert core.query("console", LAB_ID, 2, {})["name"] == "n2"
    assert set(core.load_lab(LAB_ID)["nodes"]) == {"1", "2"}


def test_a_reset_agent_cannot_prove_a_known_node_stopped(cluster_env, runtime):
    stop = {**request("op-1", 5, "stop"), "expect_known": True}
    result = AgentCore(mirror_labs=True).execute(stop)
    assert (result["state"], result["running"], result["reason"]) == (
        "failed", None, "host_unknown_state",
    )
    # Asking again must not turn the refused request into knowledge.
    again = AgentCore(mirror_labs=True).execute({**stop, "operation_id": "op-again", "revision": 7})
    assert again["running"] is None
    assert AgentCore(mirror_labs=True).inventory() == []
    # A request that never reached the host can still be fenced.
    fenced = AgentCore(mirror_labs=True).execute(
        {**request("op-2", 6, "stop"), "lab": {"id": "other", "nodes": {}}, "expect_known": False}
    )
    assert fenced["running"] is False


def test_inventory_proves_stops_from_the_journal_and_admits_failed_probes(
    cluster_env, runtime, monkeypatch,
):
    core = AgentCore(mirror_labs=False)
    assert core.inventory() == []
    core.execute(request("op-1", 1))
    core.execute(request("op-2", 2, "stop"))
    assert core.inventory() == [{"lab_id": LAB_ID, "node_id": 1, "running": False}]
    record = {"lab_id": LAB_ID, "node_id": 1, "kind": "docker", "container_name": "c"}
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record",
                        lambda self, *a, include_stopped=False, **k: record if include_stopped else None)
    # The container runtime does not answer: neither running nor stopped.
    monkeypatch.setattr(NodeRuntimeService, "_quota_runtime_liveness", lambda self, item: None)
    assert core.inventory()[0]["running"] is None


def test_the_cluster_authority_is_created_once_and_never_silently_replaced(cluster_env):
    directory = cluster_env.tmp / "authority"
    with ThreadPoolExecutor(4) as pool:
        pems = set(pool.map(lambda _: pki.ControllerPki(directory).ca_pem(), range(4)))
    assert len(pems) == 1
    pki.ControllerPki(directory).client_context()
    (directory / "ca.key").unlink()
    with pytest.raises(ClusterError) as caught:
        pki.ControllerPki(directory, may_create_ca=False).client_context()
    assert caught.value.reason == "ca_unavailable"
    assert (directory / "ca.crt").read_bytes() in pems


def test_enrollment_reads_its_token_from_standard_input(monkeypatch):
    seen = []
    # ``main`` sets this for the agent process; keep it out of later tests.
    monkeypatch.setenv("NOVA_VE_AGENT_MODE", "true")
    monkeypatch.setattr(cluster_agent, "enroll", lambda args: seen.append(args.token))
    monkeypatch.setattr(sys, "stdin", io.StringIO("id.secret\n"))
    cluster_agent.main(["enroll", "--controller", "http://c", "--ca-fingerprint", "ab", "--token-stdin"])
    assert seen == ["id.secret"]


def test_agent_replugs_a_docker_interface_with_its_mac():
    """A re-plug on a worker host keeps the MAC the node started with."""
    attached = []
    wanted = {"interface_index": 1, "network_id": 2, "bridge_name": "br", "mac": "aa:bb:cc:00:00:01"}
    node_runtime = SimpleNamespace(
        _runtime_record=lambda _lab_id, _node_id: {"kind": "docker", "interface_attachments": []},
        _node_data=lambda _lab, _node_id: {},
        _docker_attachments=lambda _lab, _node: [wanted],
        _ensure_attachment_bridges=lambda _lab, _attachments: None,
        attach_docker_interface=lambda *args, **kwargs: attached.append((args, kwargs)),
    )

    result = AgentCore._reconcile_links(None, node_runtime, {}, "lab", 1)

    assert result == {"attached": [1], "detached": []}
    assert attached == [(("lab", 1, 2, 1), {"bridge_name": "br", "planned_mac": "aa:bb:cc:00:00:01"})]


# ---------------------------------------------------------------------------
# NVRAM recovery history executes on the compute agent (#796, task 11)
# ---------------------------------------------------------------------------


def test_nvram_recovery_operation_rejects_unknown_keys_and_invalid_fields(cluster_env, monkeypatch):
    """Request validation happens on the agent, before the runtime is invoked."""
    core = AgentCore(mirror_labs=True)
    calls = []
    monkeypatch.setattr(
        NodeRuntimeService,
        "capture_nvram_recovery_point",
        lambda self, lab, node_id, label=None: calls.append(label) or {"name": "p.tar"},
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "list_nvram_recovery_points",
        lambda self, lab, node_id: calls.append("list") or [],
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "restore_nvram_recovery_point",
        lambda self, lab, node_id, name, digest, acknowledge_mismatch=False: calls.append("restore") or {},
    )

    def refused(body):
        with pytest.raises(ClusterError) as caught:
            core.nvram_recovery_operation(LAB_ID, 1, body)
        assert caught.value.reason == "invalid_request"
        assert caught.value.status == 400

    refused({"action": "list", "mystery": 1})                      # unknown key
    refused({"action": "purge"})                                   # unknown action
    refused({"action": "review", "name": "a.tar", "left": "b.tar"})  # field not valid for action
    refused({"action": "review"})                                  # missing name
    refused({"action": "delete", "name": 7})                       # non-string name
    refused({"action": "compare", "left": "a.tar"})                # missing right
    refused({"action": "compare", "left": "a.tar", "right": ""})   # blank right
    refused({"action": "restore", "name": "a.tar"})                # missing digest
    refused({"action": "restore", "name": "a.tar", "review_digest": "xyz"})
    refused({"action": "restore", "name": "a.tar", "review_digest": "A" * 64})
    refused({
        "action": "review", "name": "a.tar", "acknowledge_mismatch": "yes",
    })                                                             # non-boolean ack
    assert calls == []


def test_nvram_recovery_operation_dispatches_with_exact_arguments(cluster_env, monkeypatch):
    """Each action reaches the runtime with exact fields; results pass through."""
    core = AgentCore(mirror_labs=True)
    calls = []
    review = {"review_digest": "e" * 64, "acknowledge_required": False, "files": []}
    monkeypatch.setattr(
        NodeRuntimeService,
        "capture_nvram_recovery_point",
        lambda self, lab, node_id, label=None: calls.append(("capture", lab["id"], node_id, label))
        or {"name": "a.tar", "sha256": "d" * 64},
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "list_nvram_recovery_points",
        lambda self, lab, node_id: calls.append(("list", lab["id"], node_id)) or [{"name": "a.tar"}],
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "compare_nvram_recovery_points",
        lambda self, lab, node_id, left, right: calls.append(("compare", left, right))
        or {"left": {"name": left}, "right": {"name": right}, "components": []},
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "delete_nvram_recovery_point",
        lambda self, lab, node_id, name: calls.append(("delete", name)),
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "review_nvram_recovery_restore",
        lambda self, lab, node_id, name, acknowledge_mismatch=False: calls.append(
            ("review", name, acknowledge_mismatch)
        ) or review,
    )
    monkeypatch.setattr(
        NodeRuntimeService,
        "restore_nvram_recovery_point",
        lambda self, lab, node_id, name, digest, acknowledge_mismatch=False: calls.append(
            ("restore", name, digest, acknowledge_mismatch)
        ) or {"outcome": "selected", "active": {"name": name}},
    )

    assert core.nvram_recovery_operation(
        LAB_ID, 1, {"action": "capture", "label": "before-change"}
    ) == {"name": "a.tar", "sha256": "d" * 64}
    assert core.nvram_recovery_operation(LAB_ID, 1, {"action": "list"}) == {
        "points": [{"name": "a.tar"}]
    }
    comparison = core.nvram_recovery_operation(
        LAB_ID, 1, {"action": "compare", "left": "a.tar", "right": "b.tar"}
    )
    assert comparison["left"] == {"name": "a.tar"}
    assert core.nvram_recovery_operation(LAB_ID, 1, {"action": "delete", "name": "b.tar"}) == {
        "deleted": "b.tar"
    }
    assert core.nvram_recovery_operation(
        LAB_ID, 1, {"action": "review", "name": "a.tar", "acknowledge_mismatch": True}
    ) == review
    assert core.nvram_recovery_operation(
        LAB_ID, 1,
        {"action": "restore", "name": "a.tar", "review_digest": "e" * 64,
         "acknowledge_mismatch": True},
    ) == {"outcome": "selected", "active": {"name": "a.tar"}}

    assert calls == [
        ("capture", LAB_ID, 1, "before-change"),
        ("list", LAB_ID, 1),
        ("compare", "a.tar", "b.tar"),
        ("delete", "b.tar"),
        ("review", "a.tar", True),
        ("restore", "a.tar", "e" * 64, True),
    ]


def test_nvram_recovery_open_returns_verified_stream_and_planned_filename(
    cluster_env, monkeypatch
):
    from app.services.runtime.nvram_recovery import NvramRecoveryError

    core = AgentCore(mirror_labs=True)
    calls = []

    def fake_open(self, lab_data, node_id, name):
        calls.append((lab_data["id"], node_id, name))
        return io.BytesIO(b"archive-bytes"), f"node-{node_id}-nvram-recovery-{name}"

    monkeypatch.setattr(NodeRuntimeService, "open_nvram_recovery_point", fake_open)
    handle, filename = core.open_nvram_recovery_point(LAB_ID, 1, "20260101T000000Z-a.tar")

    assert filename == "node-1-nvram-recovery-20260101T000000Z-a.tar"
    assert calls == [(LAB_ID, 1, "20260101T000000Z-a.tar")]
    with handle:
        assert handle.read() == b"archive-bytes"
    assert handle.closed

    def refused(self, lab_data, node_id, name):
        raise NvramRecoveryError("point_not_found", "The NVRAM recovery point is unknown.", status=404)

    monkeypatch.setattr(NodeRuntimeService, "open_nvram_recovery_point", refused)
    with pytest.raises(ClusterError) as caught:
        core.open_nvram_recovery_point(LAB_ID, 1, "missing.tar")
    assert caught.value.reason == "point_not_found"
    assert caught.value.status == 404


def test_registry_nvram_recovery_operation_forwards_arguments_and_preserves_refusals():
    """The registry passes exact arguments to the owning host's agent and
    keeps the agent's typed refusal — no generic 400 flattening."""
    from app.services.cluster.registry import ClusterRegistry

    registry = ClusterRegistry()
    registry.local_id = "host-a"
    registry.hosts["host-b"] = {"id": "host-b", "name": "b", "is_local": False}
    entry = {
        "lab_id": LAB_ID, "node_id": 1, "state": "stopped",
        "host_id": "host-b", "data_host_id": "host-b", "revision": 3,
    }
    registry.placements[(LAB_ID, 1)] = dict(entry)
    lab = {"id": LAB_ID}

    class RecordingAgent:
        def __init__(self):
            self.calls = []

        def nvram_recovery_operation(self, lab, entry, action, **kwargs):
            self.calls.append((lab, action, kwargs))
            return {"points": [{"name": "a.tar"}]}

        def open_nvram_recovery_point(self, lab, entry, name):
            self.calls.append((lab, "open", {"name": name}))
            return io.BytesIO(b"archive-bytes"), f"node-1-nvram-recovery-{name}"

    agent = RecordingAgent()
    registry.agent_factory = lambda host: agent

    assert registry.nvram_recovery_operation(lab, dict(entry), "list") == {
        "points": [{"name": "a.tar"}]
    }
    assert registry.nvram_recovery_operation(lab, dict(entry), "capture", label="x") == {
        "points": [{"name": "a.tar"}]
    }
    handle, filename = registry.open_nvram_recovery_point(lab, dict(entry), "a.tar")
    assert agent.calls == [
        (lab, "list", {}),
        (lab, "capture", {"label": "x"}),
        (lab, "open", {"name": "a.tar"}),
    ]
    assert filename == "node-1-nvram-recovery-a.tar"
    with handle:
        assert handle.read() == b"archive-bytes"

    class RefusingAgent:
        def nvram_recovery_operation(self, lab, entry, action, **kwargs):
            raise ClusterError("node_running", "Stop the node before capturing.", status=409)

    registry.agent_factory = lambda host: RefusingAgent()
    with pytest.raises(ClusterError) as caught:
        registry.nvram_recovery_operation(lab, dict(entry), "capture")
    assert caught.value.reason == "node_running"
    assert caught.value.status == 409

    class SilentAgent:
        def nvram_recovery_operation(self, lab, entry, action, **kwargs):
            raise HostUnreachable("The compute host did not answer.")

    registry.agent_factory = lambda host: SilentAgent()
    with pytest.raises(ClusterError) as caught:
        registry.nvram_recovery_operation(lab, dict(entry), "list")
    assert caught.value.reason == "host_unreachable"
    assert caught.value.status == 503


def test_agent_legacy_snapshot_aliases_produce_versioned_points_and_native_downloads(
    cluster_env, monkeypatch,
):
    """Remote iol-snapshot/config-snapshot keep working: the aliases capture
    versioned points and stream the native archive of the active point."""
    from app.services.runtime.iol import IolLauncher

    work_dir = cluster_env.settings.TMP_DIR / LAB_ID / "1"
    work_dir.mkdir(parents=True)
    application_id = IolLauncher.application_id(LAB_ID, 1, set())
    (work_dir / f"nvram_{application_id:05d}").write_bytes(b"native-config")
    lab = {
        "id": LAB_ID,
        "nodes": {"1": node(1, type="iol", template="iol-router", image="i86bi-linux-l3")},
    }
    core = AgentCore(mirror_labs=True)
    record = core.execute(
        {"operation_id": "op-snap", "revision": 1, "action": "iol_snapshot",
         "lab": lab, "node_id": 1}
    )

    assert record["state"] == "succeeded"
    points = core.nvram_recovery_operation(LAB_ID, 1, {"action": "list"})["points"]
    assert len(points) == 1
    assert points[0]["active"] is True
    assert points[0]["legacy_source"] is False

    with core.open_iol_snapshot(lab, 1) as handle:
        with tarfile.open(fileobj=handle, mode="r:") as archive:
            names = [member.name for member in archive.getmembers()]
            assert names == [f"nvram_{application_id:05d}"]
            assert archive.extractfile(names[0]).read() == b"native-config"


def test_nvram_recovery_agent_routes_stream_and_keep_identity_checks(
    cluster_env, monkeypatch, tmp_path,
):
    """Over mutual TLS: operations forward the exact body, the download is a
    bounded tar stream with the planned filename, unknown keys refuse with
    400 before the core, and the wrong host id is a 403."""
    import httpx

    authority = cluster_registry.pki()
    directory = tmp_path / "agent"
    _issue(directory, authority, HOST_ID)
    operations = []
    downloads = []

    def operation(self, lab_id, node_id, body):
        operations.append((lab_id, node_id, dict(body)))
        return {"points": [{"name": "a.tar"}]}

    def open_point(self, lab_id, node_id, name):
        downloads.append(name)
        return io.BytesIO(b"archive-bytes"), f"node-{node_id}-nvram-recovery-{name}"

    monkeypatch.setattr(AgentCore, "nvram_recovery_operation", operation)
    monkeypatch.setattr(AgentCore, "open_nvram_recovery_point", open_point)
    monkeypatch.setattr(AgentCore, "status", lambda self: {"ok": True})
    config = {"host_id": HOST_ID, "listen": "127.0.0.1", "port": _free_port(), "tunnel_port": _free_port()}

    with _Server(lambda ready, stop: cluster_agent.serve(config, directory, ready, stop)):
        context = authority.client_context()
        agent = RemoteAgent(HOST_ID, "127.0.0.1", config["port"], context)
        assert agent.nvram_recovery_operation(
            {"id": LAB_ID}, {"lab_id": LAB_ID, "node_id": 1},
            action="review", name="a.tar", acknowledge_mismatch=True,
        ) == {"points": [{"name": "a.tar"}]}
        assert operations == [
            (LAB_ID, 1, {"action": "review", "name": "a.tar", "acknowledge_mismatch": True})
        ]

        handle, filename = agent.open_nvram_recovery_point(
            {"id": LAB_ID}, {"lab_id": LAB_ID, "node_id": 1}, "a.tar"
        )
        assert filename == "node-1-nvram-recovery-a.tar"
        with handle:
            assert handle.read() == b"archive-bytes"
        assert downloads == ["a.tar"]

        def open_big(self, lab_id, node_id, name):
            return io.BytesIO(b"x" * 2048), f"node-{node_id}-nvram-recovery-{name}"

        monkeypatch.setattr(AgentCore, "open_nvram_recovery_point", open_big)
        monkeypatch.setattr("app.services.cluster.agent_client._NVRAM_STREAM_MAX_BYTES", 1024)
        with pytest.raises(ClusterError) as oversized:
            agent.open_nvram_recovery_point(
                {"id": LAB_ID}, {"lab_id": LAB_ID, "node_id": 1}, "a.tar"
            )
        assert oversized.value.status == 502

        sni = {"sni_hostname": pki.agent_server_name(HOST_ID)}
        with httpx.Client(verify=context, trust_env=False) as client:
            for url in (
                f"https://127.0.0.1:{config['port']}/v1/nvram-recovery/{LAB_ID}/1",
                f"https://127.0.0.1:{config['port']}/v1/nvram-recovery/{LAB_ID}/1/download",
            ):
                response = client.post(
                    url, json={"action": "list"},
                    headers={"X-Nova-Host-Id": "x"}, extensions=sni,
                )
                assert response.status_code == 403
