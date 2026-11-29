# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures for the multi-host tests (#436)."""

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

import app.services as services_package
from app.config import get_settings
from app.database import Base
from app.models import cluster as _cluster_models  # noqa: F401 - registers tables
from app.services import audit_service
from app.services.cluster.protocol import PROTOCOL_VERSION, ClusterError, HostUnreachable
from app.services.cluster.registry import cluster_registry
from app.services.node_runtime_service import NodeRuntimeService

LAB_ID = "11111111-1111-1111-1111-111111111111"


def report(**overrides):
    value = {
        "protocol": PROTOCOL_VERSION,
        "version": "test",
        "sample_time": time.time(),
        "capabilities": {
            "runtimes": {"qemu": True, "docker": True, "iol": True, "dynamips": True},
            "kvm": True, "overlay": True, "iourc": True, "capture": False,
        },
        "resources": {
            "cpu_count": 8, "cpu_percent": 1.0, "ram_total_mb": 16384, "ram_used_mb": 1000,
            "disk_total_mb": 100000, "disk_free_mb": 90000,
        },
        "interfaces": {},
        "underlay_mtu": {"eth0": 1600},
    }
    value.update(overrides)
    return value


class FakeHost:
    """A compute host with its own runtimes and operation journal."""

    def __init__(self, host_id):
        self.host_id = host_id
        self.report = report()
        self.running = {}
        self.data = set()
        self.journal = {}
        self.requests = []
        self.starts = 0
        self.reachable = True
        self.lose_reply = False
        self.fail_start = None
        self.has_image = True
        self.network_calls = []
        self.known = set()

    def _check(self):
        if not self.reachable:
            raise HostUnreachable("The compute host did not answer.")

    def reset_data(self):
        """The agent's data directory is lost; processes may survive."""
        self.known.clear()
        self.running.clear()
        self.journal.clear()
        self.data.clear()

    def status(self):
        self._check()
        return {**self.report, "sample_time": time.time()}

    def inventory(self):
        self._check()
        return [
            {"lab_id": lab, "node_id": node, "running": True, "kind": "qemu",
             "generation": generation, "metrics": {"cpu_usage": 3, "ram_usage": 9}}
            for (lab, node), generation in self.running.items()
        ] + [
            {"lab_id": lab, "node_id": node, "running": False}
            for lab, node in sorted(self.known - set(self.running))
        ]

    def operation(self, operation_id):
        self._check()
        return self.journal.get(operation_id, {"operation_id": operation_id, "state": "unknown"})

    def execute(self, request):
        self._check()
        self.requests.append(request)
        operation_id = request["operation_id"]
        if operation_id in self.journal:
            return self.journal[operation_id]
        key = (request["lab"]["id"], request["node_id"])
        action = request["action"]
        result = {"operation_id": operation_id, "state": "succeeded", "error": None}
        unprovable = request.get("expect_known") and key not in self.known
        if unprovable:
            result.update(state="failed", running=None, has_data=False, reason="host_unknown_state")
            self.journal[operation_id] = result
            return result
        self.known.add(key)
        if action == "start":
            if self.fail_start:
                result.update(state="failed", error=self.fail_start)
            elif key not in self.running:
                self.starts += 1
                self.running[key] = operation_id
                self.data.add(key)
        elif action == "stop":
            self.running.pop(key, None)
        elif action == "wipe":
            self.running.pop(key, None)
            self.data.discard(key)
        result.update(running=key in self.running, has_data=key in self.data)
        self.journal[operation_id] = result
        if self.lose_reply:
            self.lose_reply = False
            raise HostUnreachable("The reply was lost.")
        return result

    def query(self, name, lab_id, node_id, args):
        self._check()
        if name == "logs":
            return {"logs": f"log from {self.host_id}\n"}
        if name == "console":
            return {"lab_id": lab_id, "node_id": node_id, "console": "telnet", "name": "n",
                    "host": "127.0.0.1", "port": 1, "url": "", "mode": args.get("mode")}
        raise ClusterError("invalid_request", name, status=400)

    def resolve_image(self, node):
        self._check()
        return {"present": self.has_image, "files": []}

    def sync_artifacts(self, entries, progress=None):
        return 0

    def network(self, action, intent, *, release=False):
        self._check()
        self.network_calls.append((action, intent, release))
        if action == "remove":
            return {"removed": True}
        return {
            "ready": True, "overlay": {"state": "ready", "issues": []}, "peers": [],
            "service": {"role": "owner" if intent.get("service_host_id") == self.host_id else "none"},
        }


class AsyncFacade:
    """The ``AsyncSession`` calls the cluster code makes, over a real SQL
    session on the standard library's SQLite driver."""

    def __init__(self, engine):
        self._session = Session(engine, expire_on_commit=False, autoflush=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self._session.close()

    def add(self, row):
        self._session.add(row)

    async def get(self, *args, **kwargs):
        return self._session.get(*args, **kwargs)

    async def execute(self, statement):
        result = self._session.execute(statement)
        # Like AsyncSession, hand back buffered rows.
        if isinstance(result, CursorResult) and not result.returns_rows:
            return result
        return result.freeze()()

    async def delete(self, row):
        self._session.delete(row)

    async def commit(self):
        self._session.commit()

    async def rollback(self):
        self._session.rollback()

    async def refresh(self, row):
        self._session.refresh(row)

    async def close(self):
        self._session.close()


def fake_network_module():
    """The published contract of ``app.services.cluster_network``."""

    class Error(Exception):
        def __init__(self, reason, message):
            super().__init__(message)
            self.reason, self.message = reason, message

    class Record(SimpleNamespace):
        pass

    class Intent(SimpleNamespace):
        def to_dict(self):
            data = dict(vars(self))
            data["hosts"] = [vars(h) for h in self.hosts]
            data["service"] = vars(self.service) if self.service else None
            return data

    return SimpleNamespace(
        ClusterNetworkError=Error,
        OverlayHost=lambda host_id, address, underlay_interface: Record(
            host_id=host_id, address=address, underlay_interface=underlay_interface
        ),
        ManagedService=lambda kind, config, runtime: Record(kind=kind, config=config, runtime=runtime),
        NetworkIntent=Intent,
        allocate_vni=lambda uid, used: max([99, *used]) + 1,
        effective_mtu=lambda mtus, requested: min(requested, min(mtus) - 54),
    )


@pytest.fixture
def cluster_env(tmp_path, monkeypatch):
    settings = get_settings()
    for name, sub in (
        ("BASE_DATA_DIR", "data"), ("LABS_DIR", "labs"), ("TMP_DIR", "tmp"),
        ("IMAGES_DIR", "images"), ("USER_TEMPLATES_DIR", "templates"),
    ):
        path = tmp_path / sub
        path.mkdir()
        monkeypatch.setattr(settings, name, path)
    monkeypatch.setattr(settings, "CLUSTER_ADVERTISE_ADDRESS", "192.0.2.1")
    from app.services.cluster import networks

    monkeypatch.setattr(networks, "_interface_of", lambda address: "eth0")
    NodeRuntimeService.reset_registry()
    cluster_registry.reset()

    async def no_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(audit_service, "record", no_audit)
    module = fake_network_module()
    monkeypatch.setitem(sys.modules, "app.services.cluster_network", module)
    monkeypatch.setattr(services_package, "cluster_network", module, raising=False)

    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    hosts = {}

    def factory(host):
        return hosts.setdefault(host["id"], FakeHost(host["id"]))

    monkeypatch.setattr(cluster_registry, "agent_factory", factory)
    env = SimpleNamespace(
        settings=settings, sessions=lambda: AsyncFacade(engine),
        hosts=hosts, tmp=tmp_path,
    )
    yield env
    cluster_registry.reset()
    NodeRuntimeService.reset_registry()


def write_lab(env, nodes, *, networks=None, links=None, path="demo.json"):
    lab = {
        "schema": 2, "id": LAB_ID, "meta": {"name": "demo", "revision": 0},
        "nodes": {str(node["id"]): node for node in nodes},
        "networks": networks or {}, "links": links or [],
        "viewport": {"x": 0, "y": 0, "zoom": 1}, "defaults": {"link_style": "orthogonal"},
        "textobjects": [], "lineobjects": [], "pictures": [],
    }
    (env.settings.LABS_DIR / path).write_text(json.dumps(lab))
    return lab


def node(node_id, **extra):
    return {"id": node_id, "name": f"n{node_id}", "type": "qemu", "image": "img", "cpu": 2,
            "ram": 2048, "ethernet": 1, "interfaces": [], "extras": {}, **extra}


async def join(env, db, name="peer"):
    """Enroll one more host through the real service and sample it."""
    from app.services.cluster import pki
    from app.services.cluster.protocol import enrollment_proof, token_key
    from app.services.cluster.service import cluster_service

    command = await cluster_service.create_enrollment(
        db, actor="admin", name=name, controller_url="http://controller"
    )
    request = enrollment_request(command, address=f"192.0.2.{10 + len(cluster_registry.hosts)}")
    token_id, secret = token_of(command)
    request["proof"] = enrollment_proof(token_key(secret), request)
    result = await cluster_service.complete_enrollment(db, request)
    await cluster_service.refresh_host(db, result["host_id"])
    assert pki
    return result["host_id"]


def token_of(command):
    import shlex

    # printf '%s\\n' TOKEN | sudo ... --token-stdin
    return shlex.split(command["command"])[2].split(".", 1)


def enrollment_request(command, *, address="192.0.2.10"):
    from app.services.cluster import pki

    return {
        "token_id": token_of(command)[0], "csr": pki.new_csr(pki.new_key()).decode(),
        "name": "peer", "address": address, "port": 7443, "tunnel_port": 7444,
        "underlay_interface": "eth0",
    }
