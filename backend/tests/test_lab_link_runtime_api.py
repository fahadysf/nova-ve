"""#438: link runtime control — ``/api/labs/{lab}/links/{link_id}/runtime``.

One resource reads, checks and sets the carrier and the delay, jitter, loss
and bandwidth of one link endpoint. These tests run the router on a private
app with fakes for the host (TAPs and their root qdisc), the runtime registry
and QMP.
"""

from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.routers import lab_link_runtime, labs
from app.services import host_net, lab_link_runtime as service_module
from app.services import runtime_mutex, ws_hub as ws_hub_module
from app.services.lab_link_runtime import Control, LabLinkRuntimeService
from app.services.lab_lock import LabLockTimeout
from app.services.lab_service import LEGACY_SCHEMA_ERROR, LabService
from app.services.node_runtime_service import NodeRuntimeService
from tests.conftest import _stub_host_net_for_qemu_start

pytestmark = pytest.mark.asyncio

LAB = "team/exercise.json"
URL = f"/api/labs/{LAB}/links/{{link_id}}/runtime"
LAB_ID = "link-lab"
ZERO = {"delay_ms": 0, "jitter_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0}
SHAPED_QUANTITY = {"delay_ms": 50, "jitter_ms": 5, "loss_pct": 1, "bandwidth_kbps": 10000}
CLEAN = {"qdisc": "pfifo_fast", **ZERO}
SHAPED = {"qdisc": "netem", **SHAPED_QUANTITY}
LEGACY_MESSAGE = LEGACY_SCHEMA_ERROR
CARRIER_NOTE = "QEMU has no query for link state"
ACKNOWLEDGED = "QEMU accepted the carrier change but has no query for link state"


# -- the lab -------------------------------------------------------------------


def _node(node_id: int, kind: str = "qemu", name: str | None = None, ethernet: int = 2, uplink: int = -1) -> dict:
    return {
        "id": node_id, "name": name or f"N{node_id}", "type": kind, "template": "router",
        "image": "router-image", "console": "telnet", "cpu": 1, "ram": 256, "ethernet": ethernet,
        "status": 0, "left": 96 * node_id, "top": 96,
        "interfaces": [
            {"index": index, "name": f"eth{index}", **({"extras": {"uplink": True}} if index == uplink else {})}
            for index in range(ethernet)
        ],
    }


def _network(network_id: int, kind: str = "linux_bridge") -> dict:
    return {"id": network_id, "name": f"net{network_id}", "type": kind, "config": {}}


def _link(link_id: str, node_id: int, interface_index: int, network_id: int, **extra) -> dict:
    return {
        "id": link_id, "from": {"node_id": node_id, "interface_index": interface_index},
        "to": {"network_id": network_id}, "label": "", "color": "", "width": "1", **extra,
    }


def lab_document() -> dict:
    return {
        "schema": 2, "schema_version": 2, "id": LAB_ID, "meta": {"name": "Exercise", "revision": 7, "last_node_id": 4},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {"1": _node(1), "2": _node(2), "3": _node(3, "docker"), "4": _node(4, "iol")},
        "networks": {"1": _network(1), "2": _network(2), "3": _network(3, "pnet0")},
        "links": [
            _link("lnk_1", 1, 0, 1),
            _link("lnk_2", 2, 0, 1),
            _link("lnk_3", 3, 0, 1),           # a Docker node
            _link("lnk_4", 1, 1, 1),
            _link("lnk_5", 2, 1, 3),           # a pnet network
            {"id": "lnk_nn", "from": {"network_id": 1}, "to": {"network_id": 2}},  # no node endpoint
        ],
        "defaults": {"link_style": "orthogonal"},
    }


class FakeHost:
    """The host as far as link control sees it: TAPs and their root qdisc."""

    def __init__(self, timeline: list[tuple] | None = None) -> None:
        self.taps: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.timeline = timeline if timeline is not None else []
        self.supported = True
        self.advanced_supported = True
        self.advanced_sets: list[tuple[str, dict | None]] = []
        self.refuse_set: Exception | None = None
        self.refuse_show: Exception | None = None

    def attach(self, tap: str, bridge: str | None) -> None:
        self.taps[tap] = {"master": bridge, "up": True, **CLEAN}

    def link_state(self, tap: str) -> tuple[bool, str | None, bool]:
        state = self.taps.get(tap)
        return (True, state["master"], state["up"]) if state else (False, None, False)

    def _read(self, tap: str) -> dict:
        state = self.taps[tap]
        data = {"qdisc": state["qdisc"], **{field: state[field] for field in ZERO}}
        if "advanced" in state:
            data["advanced"] = state["advanced"]
        if "owned" in state:
            data["owned"] = state["owned"]
        return data

    def tap_shape_show(self, tap: str) -> dict:
        self.calls.append(("show", tap))
        if self.refuse_show is not None:
            raise self.refuse_show
        if tap not in self.taps:
            raise host_net.HostNetError("Cannot find device")
        return self._read(tap)

    def tap_shape_set(
        self, tap: str, *, delay_ms: int, jitter_ms: int, loss_pct: int,
        bandwidth_kbps: int, advanced: dict | None = None,
    ) -> dict:
        self.calls.append(("set", tap, delay_ms, jitter_ms, loss_pct, bandwidth_kbps))
        self.timeline.append(("shape", tap))
        if self.refuse_set is not None:
            raise self.refuse_set
        if tap not in self.taps:
            raise host_net.HostNetError("Cannot find device")
        state = self.taps[tap]
        impaired = bool(delay_ms or jitter_ms or loss_pct or bandwidth_kbps or advanced)
        state.update(qdisc="netem" if impaired else "pfifo_fast", delay_ms=delay_ms, jitter_ms=jitter_ms,
                     loss_pct=loss_pct, bandwidth_kbps=bandwidth_kbps)
        if impaired:
            state["owned"] = True
        else:
            state.pop("owned", None)
        self.advanced_sets.append((tap, advanced))
        if advanced is None:
            state.pop("advanced", None)
        else:
            state["advanced"] = {**advanced, "jitter_distribution": None if jitter_ms else "default"}
            if advanced["burst_loss"] is not None:
                state["loss_pct"] = 0
        return self._read(tap)

    def shape(self, tap: str, **values) -> None:
        """Set a TAP's qdisc out of band, as an earlier link could have left it."""
        self.taps[tap].update({**ZERO, **values, "qdisc": "netem"})

    @property
    def sets(self) -> list[tuple]:
        return [call for call in self.calls if call[0] == "set"]

    @property
    def shows(self) -> list[str]:
        return [call[1] for call in self.calls if call[0] == "show"]


class Registry:
    """The runtime registry: which nodes run, what is attached, and the QMP
    commands issued. QEMU cannot be asked for a carrier, so none is answered."""

    def __init__(self, timeline: list[tuple]) -> None:
        self.timeline = timeline
        self.records: dict[tuple[str, int], dict] = {}
        self.qmp: list[tuple] = []
        self.remote: dict[tuple[str, int], dict] = {}
        self.cluster: Any = None
        self.starting: set[tuple[str, int]] = set()
        self.refuse_set_link = False
        self.reads = 0
        self.vanish_after: int | None = None
        self.persisted = 0
        self._lock = threading.RLock()

    def running(self, lab_id: str, node_id: int, interfaces: dict[int, int]) -> dict:
        attachments = [
            {"interface_index": index, "network_id": network, "boot_nic": True, "attach_generation": 1,
             "tap_name": host_net.tap_name(lab_id, node_id, index)}
            for index, network in interfaces.items()
        ]
        record = {
            "lab_id": lab_id, "node_id": node_id, "kind": "qemu", "pid": 4321, "pid_create_time": 1.0,
            "qmp_socket": f"/tmp/{lab_id}-{node_id}/qmp.sock", "boot_ethernet": 2,
            "interface_attachments": attachments, "tap_names": [a["tap_name"] for a in attachments],
            "shaped_taps": [],
        }
        self.records[(lab_id, node_id)] = record
        return record

    def remote_placement(self, lab_id: str, node_id: int):
        return self.remote.get((lab_id, node_id))

    def _cluster(self):
        return self.cluster

    def is_starting(self, lab_id: str, node_id: int) -> bool:
        return (lab_id, node_id) in self.starting

    def _runtime_record(self, lab_id: str, node_id: int, include_stopped: bool = False):
        self.reads += 1
        if self.vanish_after is not None and self.reads > self.vanish_after:
            return None
        return self.records.get((lab_id, node_id))

    def _persist_runtime(self, runtime: dict) -> None:
        self.persisted += 1

    def set_qemu_nic_link(self, lab_id: str, node_id: int, index: int, *, up: bool):
        self.qmp.append(("set_link", node_id, index, up))
        self.timeline.append(("carrier", up))
        if self.refuse_set_link:
            return False, "qmp transport: timed out"
        return True, None

    def carrier_flips(self) -> list[tuple]:
        return [call for call in self.qmp if call[0] == "set_link"]


def _admin() -> SimpleNamespace:
    return SimpleNamespace(username="alice", role="admin", html5=True, folder="/", cpu=-1, ram=-1)


def _member(folder: str) -> SimpleNamespace:
    return SimpleNamespace(username="bob", role="user", html5=True, folder=folder, cpu=-1, ram=-1)


@pytest.fixture
def env(tmp_path, monkeypatch):
    labs_dir = tmp_path / "labs"
    for directory in (labs_dir, tmp_path / "images", tmp_path / "tmp", tmp_path / "templates"):
        directory.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir, IMAGES_DIR=tmp_path / "images", TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates", USER_TEMPLATES_DIR=None,
        QEMU_BINARY="qemu-system-x86_64", QEMU_IMG_BINARY="qemu-img", DOCKER_HOST="unix:///mock.sock",
    )
    for target in (
        "app.services.lab_service.get_settings", "app.services.node_runtime_service.get_settings",
        "app.services.template_service.get_settings", "app.routers.labs.get_settings",
    ):
        monkeypatch.setattr(target, lambda: settings)
    instance = tmp_path / "instance_id"
    instance.write_text("link-tests\n")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance))

    timeline: list[tuple] = []
    host = FakeHost(timeline)
    monkeypatch.setattr(host_net, "tap_shape_set", host.tap_shape_set)
    monkeypatch.setattr(host_net, "tap_shape_show", host.tap_shape_show)
    monkeypatch.setattr(host_net, "link_state", host.link_state)
    monkeypatch.setattr(host_net, "link_shaping_supported", lambda: host.supported)
    monkeypatch.setattr(host_net, "link_advanced_shaping_supported", lambda: host.advanced_supported)
    registry = Registry(timeline)
    # The service the router calls the operation on.
    monkeypatch.setattr(service_module, "lab_link_runtime", LabLinkRuntimeService(registry))
    monkeypatch.setattr(service_module.cluster_service, "is_starting", registry.is_starting)
    events: list[tuple] = []

    async def publish(lab_id, event_type, payload, *args, **kwargs):
        events.append((lab_id, event_type, payload))

    monkeypatch.setattr(ws_hub_module.ws_hub, "publish", publish)
    async def get_lab_by_filename(_service, filename):
        return SimpleNamespace(owner="bob", id=LAB_ID) if filename == LAB else None

    monkeypatch.setattr(LabService, "get_lab_by_filename", get_lab_by_filename)
    lab_file = labs_dir / LAB
    lab_file.parent.mkdir(parents=True, exist_ok=True)
    lab_file.write_text(json.dumps(lab_document()))
    return SimpleNamespace(
        settings=settings, host=host, registry=registry, events=events, labs_dir=labs_dir, timeline=timeline,
        file=lab_file,
    )


def _lab(env) -> dict:
    return json.loads(env.file.read_text())


def _write_lab(env, document: dict) -> None:
    env.file.write_text(json.dumps(document))


def _tap(node_id: int = 1, interface_index: int = 0) -> str:
    """The TAP name the backend derives; no test ever passes a name of its own."""
    return host_net.tap_name(LAB_ID, node_id, interface_index)


def _running(env, node_id: int = 1, interfaces: dict[int, int] | None = None) -> dict:
    """The node runs with each named interface attached on the host."""
    interfaces = {0: 1} if interfaces is None else interfaces
    record = env.registry.running(LAB_ID, node_id, interfaces)
    for index, network in interfaces.items():
        env.host.attach(host_net.tap_name(LAB_ID, node_id, index), host_net.bridge_name(LAB_ID, network))
    return record


def _save_control(env, link_id: str, **control) -> None:
    document = _lab(env)
    for link in document["links"]:
        if link["id"] == link_id:
            link["control"] = {"up": True, **ZERO, **control, "updated_at": "2026-11-29T00:00:00+00:00"}
    _write_lab(env, document)


def _control(document: dict, link_id: str) -> dict | None:
    return next((link.get("control") for link in document["links"] if link["id"] == link_id), None)


@pytest_asyncio.fixture
async def client(env):
    app = FastAPI()
    app.include_router(lab_link_runtime.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[get_current_user] = _admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
        yield SimpleNamespace(http=api, app=app)
    app.dependency_overrides.clear()


def _get(client, link_id: str = "lnk_1"):
    return client.http.get(URL.format(link_id=link_id))


def _body(**settings) -> dict:
    return {"interface": {"node_id": 1, "interface_index": 0}, **settings}


def _post(client, body: dict, link_id: str = "lnk_1"):
    return client.http.post(URL.format(link_id=link_id), json=body)


# -- registration --------------------------------------------------------------


def test_the_router_offers_one_resource_with_two_methods():
    routes = [route for route in lab_link_runtime.router.routes if isinstance(route, APIRoute)]
    assert [(route.path, sorted(route.methods)) for route in routes] == [
        ("/api/labs/{lab_path:path}/links/{link_id}/runtime", ["GET"]),
        ("/api/labs/{lab_path:path}/links/{link_id}/runtime", ["POST"]),
    ]
    assert lab_link_runtime.router.prefix == "/api/labs" and lab_link_runtime.router.tags == ["links"]
    for route in routes:
        # The lab access dependency of every other lab route guards both methods.
        assert any(getattr(dep.dependency, "__name__", "") == "require_lab_access" for dep in route.dependencies)
        assert route.response_model is lab_link_runtime.LinkRuntimeResponse


def test_openapi_publishes_the_typed_report_and_refusals():
    app = FastAPI()
    app.include_router(lab_link_runtime.router)
    spec = app.openapi()
    assert list(spec["paths"]) == ["/api/labs/{lab_path}/links/{link_id}/runtime"]
    for method in ("get", "post"):
        operation = spec["paths"]["/api/labs/{lab_path}/links/{link_id}/runtime"][method]
        assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/LinkRuntimeResponse",
        }
        assert {"200", "401", "403", "404", "422", "503"} <= set(operation["responses"])
        assert operation["summary"]
    # Only the write can be refused as a conflict or fail after acceptance.
    assert {"409", "500"} <= set(spec["paths"]["/api/labs/{lab_path}/links/{link_id}/runtime"]["post"]["responses"])
    assert not {"409", "500"} & set(spec["paths"]["/api/labs/{lab_path}/links/{link_id}/runtime"]["get"]["responses"])
    request = spec["components"]["schemas"]["LinkRuntimeRequest"]
    assert request["additionalProperties"] is False and set(request["required"]) == {"interface", "expected_revision"}
    request = request["properties"]
    for field, bound in (("delay_ms", 10000), ("jitter_ms", 1000), ("loss_pct", 100), ("bandwidth_kbps", 10000000)):
        number = request[field]["anyOf"][0]
        assert (number["type"], number["minimum"], number["maximum"]) == ("integer", 0, bound)
    assert request["interface"] == {"$ref": "#/components/schemas/InterfaceRef"}
    assert not [name for name in spec["components"]["schemas"] if name.startswith("_")]


# -- reading -------------------------------------------------------------------


async def test_a_link_of_a_stopped_node_reads_with_defaults_and_nothing_in_force(client, env):
    response = await _get(client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["code"], body["status"]) == (200, "success")
    data = body["data"]
    assert (data["lab"], data["link_id"], data["mode"], data["revision"]) == (f"/{LAB}", "lnk_1", "read", 7)
    assert data["interface"] == {"node_id": 1, "interface_index": 0, "name": "eth0", "node_type": "qemu"}
    assert data["network_id"] == 1 and data["changed"] is False
    assert data["supported"] is True and data["reasons"] == []
    assert data["desired"] == {"up": True, **ZERO} and data["previous"] is None
    assert (data["outcome"], data["verification"]) == ("observed", "pending")
    assert data["observed"] == {"node_state": "stopped", "carrier": None, "tap": None, "impairment": None}
    assert "carrier up, no impairment" in body["message"] and "pending" in body["message"]


async def test_reading_reports_the_saved_settings_and_what_the_node_does(client, env):
    _save_control(env, "lnk_1", up=False, **SHAPED_QUANTITY)
    _running(env)
    env.host.shape(_tap(), **SHAPED_QUANTITY)

    response = await _get(client)

    data = response.json()["data"]
    assert data["desired"] == {"up": False, **SHAPED_QUANTITY}
    # The host reports the shaping and the TAP; QEMU cannot report the carrier.
    assert data["observed"] == {
        "node_state": "running", "carrier": None, "tap": {"present": True, "attached": True, "up": True},
        "impairment": SHAPED,
    }
    assert (data["outcome"], data["verification"]) == ("observed", "unverified")
    assert any(CARRIER_NOTE in note for note in data["notes"])
    assert "not confirmed" in response.json()["message"]


async def test_a_shaping_the_helper_cannot_read_is_unverified_with_a_note(client, env):
    _running(env)
    env.host.refuse_show = host_net.HostNetError("tc: command failed")

    response = await _get(client)

    data = response.json()["data"]
    assert response.status_code == 200 and response.json()["status"] == "success"
    assert (data["verification"], data["observed"]["impairment"]) == ("unverified", None)
    assert any("could not be read" in note for note in data["notes"])


async def test_reading_never_changes_anything(client, env, audit_events):
    _save_control(env, "lnk_1", delay_ms=5)
    _running(env)
    before = env.file.read_bytes()

    await _get(client)

    assert env.host.sets == [] and env.registry.carrier_flips() == []
    assert env.file.read_bytes() == before
    assert audit_events == [] and env.events == []


@pytest.mark.parametrize(("link_id", "code"), [
    ("lnk_3", "unsupported_runtime"),      # Docker
    ("lnk_5", "network_type_unsupported"),  # pnet
    ("lnk_nn", "link_shape_unsupported"),   # network to network: no node endpoint
])
async def test_links_this_host_cannot_control_are_reported_not_refused(client, env, link_id, code):
    response = await _get(client, link_id)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["supported"] is False
    assert [reason["code"] for reason in data["reasons"]] == [code]
    assert data["outcome"] == "unsupported" and data["verification"] == "pending"
    assert "cannot be controlled" in response.json()["message"]
    assert env.host.calls == []


async def test_a_link_without_a_node_endpoint_has_no_interface_to_name(client, env):
    data = (await _get(client, "lnk_nn")).json()["data"]

    assert data["interface"] is None and data["network_id"] is None


@pytest.mark.parametrize("kind", ["docker", "iol", "dynamips"])
async def test_every_other_runtime_is_unsupported_and_says_which(client, env, kind):
    document = _lab(env)
    document["nodes"]["1"]["type"] = kind
    _write_lab(env, document)

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["unsupported_runtime"]
    assert kind in data["reasons"][0]["message"]


async def test_a_node_on_another_compute_host_is_unsupported(client, env):
    env.registry.remote[(LAB_ID, 1)] = {"host_id": "host-b", "state": "running"}
    env.registry.cluster = SimpleNamespace(host_name=lambda host_id: "rack-b", loaded=True)

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["remote_placement"]
    assert "rack-b" in data["reasons"][0]["message"]
    assert data["observed"]["node_state"] == "unknown"
    assert env.host.calls == []


async def test_cluster_state_that_is_not_loaded_yet_is_a_reason_for_reading(client, env):
    document = _lab(env)
    document["nodes"]["1"]["assigned_host_id"] = "host-a"
    _write_lab(env, document)
    env.registry.cluster = SimpleNamespace(host_name=lambda host_id: "rack-a", loaded=False)

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["cluster_not_loaded"]


async def test_an_older_helper_is_named_as_the_reason(client, env):
    env.host.supported = False

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["helper_upgrade_required"]


async def test_old_helper_still_runs_basic_profiles_and_explains_advanced_unavailability(client, env):
    env.host.advanced_supported = False
    before = env.file.read_bytes()
    report = (await _get(client)).json()["data"]
    assert report["supported"] is True
    assert report["advanced_impairment_supported"] is False
    assert "Upgrade the network helper" in report["advanced_impairment_reason"]

    profile = {"version": 1, "duplicate_pct": 1.25}
    for mode, status in (("preflight", 200), ("apply", 422)):
        response = await _post(client, _body(expected_revision=7, mode=mode, advanced=profile))
        assert response.status_code == status, response.text
        data = response.json()["data"]
        assert data["supported"] is False
        assert [reason["code"] for reason in data["reasons"]] == ["advanced_helper_upgrade_required"]
    assert env.file.read_bytes() == before and not env.host.sets

    _running(env)
    basic = await _post(client, _body(expected_revision=7, delay_ms=15))
    assert basic.status_code == 200 and basic.json()["status"] == "success"
    assert env.host.advanced_sets == [(_tap(), None)]

    # A previous advanced profile cannot safely be restored on a live downgrade.
    _save_control(env, "lnk_1", delay_ms=15, advanced=profile)
    before = env.file.read_bytes()
    refused = await _post(client, _body(expected_revision=8, reset_impairment=True))
    assert refused.status_code == 422 and env.file.read_bytes() == before
    env.registry.records.clear()
    reset = await _post(client, _body(expected_revision=8, reset_impairment=True))
    assert reset.status_code == 200 and "advanced" not in reset.json()["data"]["desired"]
    assert env.host.advanced_sets == [(_tap(), None)]


async def test_advanced_profile_survives_start_basic_edits_and_carrier_then_resets(client, env):
    profile = {
        "version": 1,
        "jitter_distribution": "normal",
        "jitter_correlation_pct": 12.5,
        "burst_loss": {"enter_pct": 1.25, "exit_pct": 25, "bad_loss_pct": 95, "good_loss_pct": 0.25},
        "duplicate_pct": 1.25,
        "corrupt_pct": 0.2,
        "reorder_pct": 2.5,
        "queue_limit_packets": 1234,
    }
    saved = await _post(client, _body(
        expected_revision=7, up=False, delay_ms=20, jitter_ms=5, loss_pct=2, advanced=profile,
    ))
    assert saved.status_code == 200, saved.text
    data = saved.json()["data"]
    assert data["advanced_impairment_supported"] is True and data["advanced_impairment_reason"] is None
    canonical = data["desired"]["advanced"]
    assert all(canonical[key] == value for key, value in profile.items())
    assert _control(_lab(env), "lnk_1")["advanced"] == canonical
    assert env.events[-1][2]["link"]["control"]["advanced"] == canonical
    assert data["verification"] == "pending" and env.host.sets == []

    _running(env)
    assert service_module.converge_at_start(_lab(env), LAB_ID, 1, {0: _tap()}) == [_tap()]
    assert env.host.advanced_sets == [(_tap(), canonical)]
    current = (await _get(client)).json()["data"]
    assert current["desired"]["advanced"] == canonical
    assert current["observed"]["impairment"]["advanced"] == {**canonical, "jitter_distribution": None}

    changed = await _post(client, _body(expected_revision=8, delay_ms=30, advanced=None))
    assert changed.status_code == 200 and changed.json()["status"] == "success", changed.text
    result = changed.json()["data"]
    assert result["desired"]["advanced"] == canonical and result["desired"]["loss_pct"] == 2
    assert result["observed"]["impairment"]["loss_pct"] == 0
    assert result["verification"] == "acknowledged"
    assert any("does not report the active jitter distribution" in note for note in result["notes"])
    assert "burst loss" in changed.json()["message"] and "2% loss" not in changed.json()["message"]

    carrier = await _post(client, _body(expected_revision=9, up=True))
    assert carrier.status_code == 200 and carrier.json()["data"]["desired"]["advanced"] == canonical
    await _post(client, _body(expected_revision=10, up=False))
    reset = await _post(client, _body(expected_revision=11, reset_impairment=True))
    assert reset.status_code == 200 and reset.json()["data"]["desired"] == {"up": False, **ZERO}
    assert "advanced" not in _control(_lab(env), "lnk_1")
    assert env.host.advanced_sets[-1] == (_tap(), None)


@pytest.mark.parametrize(("changes", "message"), [
    ({"advanced": {"jitter_distribution": "normal"}}, "positive jitter"),
    ({"advanced": {"jitter_correlation_pct": 1}}, "positive jitter"),
    ({"advanced": {"loss_correlation_pct": 2}}, "positive random loss"),
    ({"advanced": {"loss_correlation_pct": 2, "burst_loss": {
        "enter_pct": 1, "exit_pct": 25, "bad_loss_pct": 100, "good_loss_pct": 0,
    }}, "loss_pct": 1}, "positive random loss"),
    ({"advanced": {"reorder_pct": 1}}, "positive delay"),
    ({"reset_impairment": True, "delay_ms": 0}, "cannot be combined"),
])
async def test_incompatible_advanced_settings_are_refused(client, env, changes, message):
    before = env.file.read_bytes()
    response = await _post(client, _body(expected_revision=7, **changes))
    assert response.status_code == 422 and response.json()["reason"] == "invalid_settings"
    assert message in response.json()["message"]
    assert env.file.read_bytes() == before and not env.host.calls


@pytest.mark.parametrize("advanced", [
    {"version": 2}, {"version": True}, {"duplicate_pct": True}, {"duplicate_pct": 1.234},
    {"queue_limit_packets": 100001}, {"corrupt_pct": "4"}, {"tap": "nve0"},
    {"burst_loss": {"enter_pct": 1, "exit_pct": 0, "bad_loss_pct": 100, "good_loss_pct": 0}},
])
async def test_malformed_advanced_payload_never_reaches_the_host(client, env, advanced):
    before = env.file.read_bytes()
    response = await _post(client, _body(expected_revision=7, advanced=advanced))
    assert response.status_code == 422 and isinstance(response.json()["detail"], list)
    assert env.file.read_bytes() == before and not env.host.calls


async def test_advanced_readback_distinguishes_drift_and_missing_readings(client, env):
    _running(env)
    saved = await _post(client, _body(expected_revision=7, advanced={
        "version": 1, "duplicate_pct": 2, "queue_limit_packets": 1000,
    }))
    assert saved.status_code == 200 and saved.json()["status"] == "success", saved.text
    advanced = env.host.taps[_tap()]["advanced"]
    advanced["queue_limit_packets"] = 0  # helper's normalized default
    assert (await _get(client)).json()["data"]["verification"] == "unverified"  # QEMU carrier
    advanced["duplicate_pct"] = 3
    assert (await _get(client)).json()["data"]["verification"] == "mismatch"
    advanced["duplicate_pct"] = None
    assert (await _get(client)).json()["data"]["verification"] == "unverified"


def _jittered_queue(env, up):
    profile = {"version": 1, "jitter_distribution": "normal", "duplicate_pct": 1.25}
    _save_control(env, "lnk_1", up=up, delay_ms=20, jitter_ms=5, advanced=profile)
    _running(env)
    assert service_module.converge_at_start(_lab(env), LAB_ID, 1, {0: _tap()}) == [_tap()]
    env.host.calls.clear()
    env.timeline.clear()


@pytest.mark.parametrize("up", [True, False])
async def test_carrier_change_keeps_an_owned_matching_jittered_queue(client, env, up):
    _jittered_queue(env, up=not up)
    response = await _post(client, _body(expected_revision=7, up=up))

    assert response.status_code == 200 and response.json()["data"]["verification"] == "acknowledged"
    assert env.host.shows == [_tap()] and env.host.sets == []
    assert env.timeline == [("carrier", up)]


@pytest.mark.parametrize("reason", ["drift", "missing_readback", "missing_ownership", "explicit_shape", "unchanged_carrier"])
async def test_carrier_requests_reconcile_when_the_queue_cannot_be_kept(client, env, reason):
    up = reason != "unchanged_carrier"
    _jittered_queue(env, up=False)
    state = env.host.taps[_tap()]
    settings = {"up": up}
    if reason == "drift":
        state["jitter_ms"] = 6
    elif reason == "missing_readback":
        state.pop("advanced")
    elif reason == "missing_ownership":
        state.pop("owned")
    elif reason == "explicit_shape":
        settings["delay_ms"] = 20

    response = await _post(client, _body(expected_revision=7, **settings))

    assert response.status_code == 200 and response.json()["data"]["verification"] == "acknowledged"
    expected = [("shape", _tap()), ("carrier", True)] if up else [("carrier", False), ("shape", _tap())]
    assert env.timeline == expected


async def test_matching_foreign_jittered_queue_is_reported_as_drift_and_cannot_be_reused(client, env, monkeypatch):
    _jittered_queue(env, up=False)
    env.host.taps[_tap()]["owned"] = False

    report = (await _get(client)).json()["data"]
    assert report["verification"] == "mismatch"
    assert any("managed outside Nova VE" in note for note in report["notes"])

    def refuse_foreign_queue(*args, **kwargs):
        raise host_net.HostNetError("foreign root")

    monkeypatch.setattr(host_net, "tap_shape_set", refuse_foreign_queue)
    response = await _post(client, _body(expected_revision=7, up=True))
    assert response.status_code == 500, response.text
    assert "foreign root" in response.json()["message"]
    assert _control(_lab(env), "lnk_1")["up"] is False
    assert env.registry.carrier_flips() == []


async def test_a_start_in_flight_is_reported_for_reading(client, env):
    env.registry.starting.add((LAB_ID, 1))

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["node_busy"]
    assert data["observed"]["node_state"] == "starting"


async def test_a_running_interface_without_a_host_attachment_is_unsupported(client, env):
    _running(env, interfaces={})

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["interface_not_attached"]


async def test_an_interface_beyond_the_boot_nics_is_unsupported_while_stopped(client, env):
    document = _lab(env)
    document["links"].append(_link("lnk_9", 2, 5, 1))
    _write_lab(env, document)

    response = await _get(client, "lnk_9")

    assert response.status_code == 200
    assert [r["code"] for r in response.json()["data"]["reasons"]] == ["interface_not_declared"]


async def test_an_uplink_interface_has_no_host_tap(client, env):
    document = _lab(env)
    document["nodes"]["1"] = _node(1, uplink=0)
    _write_lab(env, document)

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["uplink_interface"]


async def test_an_unusable_saved_record_is_reported_and_not_treated_as_settings(client, env):
    document = _lab(env)
    document["links"][0]["control"] = {"up": "yes", "delay_ms": 99999999}
    _write_lab(env, document)

    data = (await _get(client)).json()["data"]

    assert [reason["code"] for reason in data["reasons"]] == ["control_record_invalid"]
    assert data["desired"] == {"up": True, **ZERO}
    assert any("unusable" in note for note in data["notes"])


@pytest.mark.parametrize(("path", "link", "status", "reason"), [
    (LAB, "lnk_none", 404, "link_missing"),
    ("ghost.json", "lnk_1", 404, "lab_missing"),
    ("legacy.json", "lnk_1", 422, None),
])
async def test_missing_things_are_not_found(client, env, path, link, status, reason):
    (env.labs_dir / "legacy.json").write_text(json.dumps({"schema": 1, "name": "old"}))
    response = await client.http.get(f"/api/labs/{path}/links/{link}/runtime")

    assert response.status_code == status, response.text
    body = response.json()
    if reason:
        assert body["reason"] == reason
    else:
        assert body == {"code": 422, "status": "fail", "message": LEGACY_MESSAGE, "lab_path": "/legacy.json"}


async def test_a_link_to_a_missing_node_is_not_found(client, env):
    document = _lab(env)
    document["nodes"].pop("2")
    _write_lab(env, document)

    response = await _get(client, "lnk_2")

    assert response.status_code == 404 and response.json()["reason"] == "node_missing"


# -- preflight -----------------------------------------------------------------


async def test_preflight_checks_the_request_and_changes_nothing(client, env):
    before = env.file.read_bytes()

    response = await _post(client, _body(expected_revision=7, mode="preflight", delay_ms=50, loss_pct=1))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    data = body["data"]
    assert (data["mode"], data["outcome"], data["verification"]) == ("preflight", "supported", "pending")
    assert data["supported"] is True and data["changed"] is True
    assert data["previous"] is None
    assert data["desired"] == {"up": True, **ZERO, "delay_ms": 50, "loss_pct": 1}
    assert data["observed"]["node_state"] == "stopped"
    assert any("mode=apply" in note for note in data["notes"])
    assert "can be set to" in body["message"]
    assert env.file.read_bytes() == before
    assert env.host.sets == [] and env.registry.carrier_flips() == [] and env.events == []


async def test_preflight_of_an_unsupported_endpoint_reports_it_without_refusing(client, env):
    response = await _post(client, {"interface": {"node_id": 3, "interface_index": 0}, "expected_revision": 7,
                                     "mode": "preflight", "delay_ms": 5}, link_id="lnk_3")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["outcome"] == "unsupported"
    assert [reason["code"] for reason in data["reasons"]] == ["unsupported_runtime"]


async def test_preflight_shows_what_is_in_force_on_a_running_node(client, env):
    _running(env)
    env.host.shape(_tap(), delay_ms=30)

    data = (await _post(client, _body(expected_revision=7, mode="preflight", delay_ms=50))).json()["data"]

    assert data["observed"]["impairment"] == {"qdisc": "netem", **ZERO, "delay_ms": 30}
    assert (data["changed"], data["verification"]) == (True, "mismatch")


async def test_a_stale_revision_is_refused_with_the_current_one(client, env):
    response = await _post(client, _body(expected_revision=6, mode="preflight", delay_ms=5))

    assert response.status_code == 409, response.text
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (409, "fail", "revision_mismatch")
    assert failure["data"] == {"current_revision": 7, "expected_revision": 6}
    assert "read it again" in failure["message"]


async def test_the_named_interface_must_be_the_link_s_endpoint(client, env):
    for interface in ({"node_id": 2, "interface_index": 0}, {"node_id": 1, "interface_index": 1},
                      {"node_id": 99, "interface_index": 0}):
        response = await _post(client, {"interface": interface, "expected_revision": 7, "mode": "preflight"})

        assert response.status_code == 422, response.text
        failure = response.json()
        assert failure["reason"] == "interface_mismatch"
        assert failure["data"] == {"interface": {"node_id": 1, "interface_index": 0}}


async def test_a_link_without_a_node_endpoint_cannot_be_posted_to(client, env):
    response = await _post(client, _body(expected_revision=7, mode="preflight"), link_id="lnk_nn")

    assert response.status_code == 422 and response.json()["reason"] == "unsupported"


# -- request validation --------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"interface": {"node_id": 1, "interface_index": 0}},                                   # no revision
    {"expected_revision": 7},                                                                # no interface
    {"interface": {"node_id": 0, "interface_index": 0}, "expected_revision": 7},
    {"interface": {"node_id": 1, "interface_index": -1}, "expected_revision": 7},
    {"interface": {"node_id": "1", "interface_index": 0}, "expected_revision": 7},
    {"interface": {"node_id": 1, "interface_index": True}, "expected_revision": 7},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": "7"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": -1},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "up": "false"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": "50"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": True},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": 5.0},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": 10001},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "jitter_ms": 1001},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "loss_pct": 101},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "bandwidth_kbps": 10000001},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": -1},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "mode": "force"},
    # Nothing a caller says about the host is accepted.
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "tap": "eth0"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "device": "nve0000d1i0"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "host": "rack-b"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "command": "tc qdisc"},
    {"interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "qdisc": "tbf"},
    {"interface": {"node_id": 1, "interface_index": 0}, "node_id": 2, "expected_revision": 7},
])
async def test_an_invalid_request_is_refused_before_anything_runs(client, env, body):
    before = env.file.read_bytes()

    response = await _post(client, body)

    assert response.status_code == 422, response.text
    assert isinstance(response.json()["detail"], list)
    assert env.file.read_bytes() == before
    assert env.host.calls == [] and env.registry.carrier_flips() == []


async def test_jitter_above_delay_is_refused_after_merging_with_the_saved_settings(client, env):
    _save_control(env, "lnk_1", delay_ms=50, jitter_ms=5)
    before = env.file.read_bytes()

    response = await _post(client, _body(expected_revision=7, delay_ms=2))

    assert response.status_code == 422, response.text
    failure = response.json()
    assert failure["reason"] == "invalid_settings"
    assert "jitter_ms (5) must not exceed delay_ms (2)" in failure["message"]
    assert env.file.read_bytes() == before


# -- applying to a stopped node ------------------------------------------------


async def test_settings_for_a_stopped_node_are_saved_and_take_effect_at_start(client, env, audit_events):
    response = await _post(client, _body(expected_revision=7, up=False, **SHAPED_QUANTITY))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    data = body["data"]
    assert (data["mode"], data["outcome"], data["verification"]) == ("apply", "pending", "pending")
    assert (data["revision"], data["changed"]) == (8, True)
    assert data["previous"] is None
    assert data["desired"] == {"up": False, **SHAPED_QUANTITY}
    assert data["observed"]["node_state"] == "stopped"
    assert any("take effect when the node starts" in note for note in data["notes"])
    assert "Settings saved" in body["message"] and "take effect when the node starts" in body["message"]

    saved = _control(_lab(env), "lnk_1")
    assert {key: saved[key] for key in ("up", *ZERO)} == data["desired"]
    assert saved["updated_at"].endswith("+00:00")
    assert _lab(env)["meta"]["revision"] == 8
    # Nothing on the host or in a hypervisor was touched for a stopped node.
    assert env.host.calls == [] and env.registry.qmp == []
    # The trail and the canvases learn the change like any other link edit.
    assert [(event.event, event.target_id, event.actor) for event in audit_events] == [
        ("link.control", "lnk_1", "alice"),
    ]
    assert audit_events[0].detail["changes"] == {
        "up": {"from": True, "to": False}, "delay_ms": {"from": 0, "to": 50},
        "jitter_ms": {"from": 0, "to": 5}, "loss_pct": {"from": 0, "to": 1},
        "bandwidth_kbps": {"from": 0, "to": 10000},
    }
    assert (audit_events[0].detail["outcome"], audit_events[0].detail["verification"]) == ("pending", "pending")
    [(lab_id, event_type, payload)] = env.events
    assert (lab_id, event_type) == (LAB, "link_updated")
    assert (payload["revision"], payload["link"]["id"]) == (8, "lnk_1")
    assert payload["link"]["control"]["delay_ms"] == 50


async def test_only_the_named_fields_change_and_the_rest_are_kept(client, env):
    _save_control(env, "lnk_1", delay_ms=50, loss_pct=1)

    response = await _post(client, _body(expected_revision=7, delay_ms=20))

    data = response.json()["data"]
    assert data["previous"] == {"up": True, "delay_ms": 50, "jitter_ms": 0, "loss_pct": 1, "bandwidth_kbps": 0}
    assert data["desired"] == {"up": True, **ZERO, "delay_ms": 20, "loss_pct": 1}
    assert (data["changed"], data["revision"]) == (True, 8)


async def test_zero_and_false_are_explicit_resets_not_placeholders(client, env):
    _save_control(env, "lnk_1", up=False, **SHAPED_QUANTITY)

    response = await _post(client, _body(expected_revision=7, up=True, delay_ms=0, jitter_ms=0, loss_pct=0,
                                         bandwidth_kbps=0))

    data = response.json()["data"]
    assert (data["desired"], data["changed"]) == ({"up": True, **ZERO}, True)
    saved = _control(_lab(env), "lnk_1")
    assert {key: saved[key] for key in ("up", *ZERO)} == {"up": True, **ZERO}


async def test_the_same_settings_again_change_nothing(client, env, audit_events):
    _save_control(env, "lnk_1", delay_ms=50)

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    body = response.json()
    assert (body["status"], body["data"]["outcome"]) == ("success", "unchanged")
    assert (body["data"]["changed"], body["data"]["revision"]) == (False, 7)
    assert "already has" in body["message"]
    assert _lab(env)["meta"]["revision"] == 7
    assert audit_events == [] and env.events == []


async def test_an_unusable_saved_record_is_replaced_by_a_valid_request(client, env):
    document = _lab(env)
    document["links"][0]["control"] = {"up": "yes", "delay_ms": -5}
    _write_lab(env, document)

    response = await _post(client, _body(expected_revision=7, delay_ms=5))

    data = response.json()["data"]
    assert data["outcome"] == "pending" and data["changed"] is True
    assert any("replaced" in note for note in data["notes"])
    assert _control(_lab(env), "lnk_1")["delay_ms"] == 5


async def test_an_apply_on_an_unsupported_endpoint_is_refused_with_the_report(client, env):
    before = env.file.read_bytes()

    response = await _post(client, {"interface": {"node_id": 3, "interface_index": 0}, "expected_revision": 7,
                                     "delay_ms": 5}, link_id="lnk_3")

    assert response.status_code == 422, response.text
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (422, "fail", "unsupported")
    assert failure["data"]["outcome"] == "unsupported"
    assert [reason["code"] for reason in failure["data"]["reasons"]] == ["unsupported_runtime"]
    assert env.file.read_bytes() == before


async def test_a_start_in_flight_is_busy_for_an_apply(client, env):
    env.registry.starting.add((LAB_ID, 1))

    response = await _post(client, _body(expected_revision=7, delay_ms=5))

    assert response.status_code == 409 and response.json()["reason"] == "busy"
    assert _control(_lab(env), "lnk_1") is None


async def test_cluster_state_that_is_not_loaded_yet_is_busy_for_an_apply(client, env):
    document = _lab(env)
    document["nodes"]["1"]["assigned_host_id"] = "host-a"
    _write_lab(env, document)
    env.registry.cluster = SimpleNamespace(host_name=lambda host_id: "rack-a", loaded=False)

    response = await _post(client, _body(expected_revision=7, delay_ms=5))

    assert response.status_code == 503 and response.json()["reason"] == "busy"
    assert "not loaded yet" in response.json()["message"]
    assert _control(_lab(env), "lnk_1") is None


# -- applying to a running node ------------------------------------------------


async def test_settings_are_enforced_and_confirmed_on_a_running_node(client, env, audit_events):
    record = _running(env)

    response = await _post(client, _body(expected_revision=7, **SHAPED_QUANTITY))

    body = response.json()
    assert response.status_code == 200 and body["status"] == "success", response.text
    data = body["data"]
    assert (data["outcome"], data["verification"], data["revision"]) == ("completed", "acknowledged", 8)
    assert data["observed"] == {
        "node_state": "running", "carrier": None, "tap": {"present": True, "attached": True, "up": True},
        "impairment": SHAPED,
    }
    # The shaping is confirmed by readback; the carrier only by QEMU accepting the command.
    assert "confirmed by readback" in body["message"] and "QEMU accepted the carrier change" in body["message"]
    assert any(note.startswith(ACKNOWLEDGED) for note in data["notes"])
    # One host command, naming the TAP derived from the lab, node and interface;
    # its own readback is the observation, so nothing is asked twice.
    assert env.host.calls == [("set", _tap(), 50, 5, 1, 10000)]
    # An interface that stays up is shaped before its carrier is set.
    assert env.timeline == [("shape", _tap()), ("carrier", True)]
    assert record["shaped_taps"] == [_tap()]
    assert _control(_lab(env), "lnk_1")["delay_ms"] == 50
    assert [(e.event, e.detail["outcome"], e.detail["verification"]) for e in audit_events] == [
        ("link.control", "completed", "acknowledged"),
    ]


async def test_bringing_a_link_down_drops_the_carrier_first(client, env):
    _running(env)

    response = await _post(client, _body(expected_revision=7, up=False, delay_ms=50))

    data = response.json()["data"]
    assert (data["outcome"], data["verification"]) == ("completed", "acknowledged")
    # The carrier goes before the shaping, and is not brought back.
    assert env.timeline == [("carrier", False), ("shape", _tap())]
    assert env.host.sets == [("set", _tap(), 50, 0, 0, 0)]


async def test_resetting_to_defaults_removes_the_shaping_and_the_mark(client, env):
    _save_control(env, "lnk_1", delay_ms=50)
    record = _running(env)
    env.host.shape(_tap(), delay_ms=50)
    record["shaped_taps"] = [_tap()]

    response = await _post(client, _body(expected_revision=7, delay_ms=0))

    data = response.json()["data"]
    assert (data["outcome"], data["verification"]) == ("completed", "acknowledged")
    assert data["observed"]["impairment"] == CLEAN
    assert env.host.sets == [("set", _tap(), 0, 0, 0, 0)]
    assert record["shaped_taps"] == []


async def test_saved_settings_that_already_hold_are_told_again_and_reported_unchanged(client, env):
    """Without a carrier readback the host cannot be trusted to agree: both
    idempotent commands are issued again, and only the saved state is unchanged."""
    _save_control(env, "lnk_1", delay_ms=50)
    _running(env)
    env.host.shape(_tap(), delay_ms=50)

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    body = response.json()
    assert (body["status"], body["data"]["outcome"], body["data"]["verification"]) == (
        "success", "unchanged", "acknowledged",
    )
    assert (body["data"]["changed"], body["data"]["revision"]) == (False, 7)
    assert env.host.sets == [("set", _tap(), 50, 0, 0, 0)]
    assert env.registry.carrier_flips() == [("set_link", 1, 0, True)]


async def test_drift_between_saved_and_observed_is_repaired(client, env):
    _save_control(env, "lnk_1", delay_ms=50, up=False)
    _running(env)  # the node runs with the carrier up and no shaping

    response = await _post(client, _body(expected_revision=7, delay_ms=50, up=False))

    data = response.json()["data"]
    # Nothing new was saved, and the host was brought in line with what was.
    assert (data["changed"], data["outcome"], data["verification"]) == (False, "unchanged", "acknowledged")
    assert env.registry.carrier_flips() == [("set_link", 1, 0, False)]
    assert env.host.sets == [("set", _tap(), 50, 0, 0, 0)]


async def test_a_readback_that_differs_is_reported_not_claimed(client, env, monkeypatch):
    _running(env)
    keep = env.host.tap_shape_set

    def different(tap, **values):  # the kernel keeps something else than it accepted
        keep(tap, **{**values, "delay_ms": values["delay_ms"] + 1})
        return env.host._read(tap)

    monkeypatch.setattr(host_net, "tap_shape_set", different)

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "partial"
    assert (body["data"]["outcome"], body["data"]["verification"]) == ("completed", "mismatch")
    assert body["data"]["observed"]["impairment"]["delay_ms"] == 51
    assert "differs" in body["message"]
    # The request itself was accepted and saved.
    assert _control(_lab(env), "lnk_1")["delay_ms"] == 50


async def test_a_carrier_qemu_refuses_fails_the_request(client, env):
    _running(env)
    env.registry.refuse_set_link = True

    # Down: the carrier goes first, so a refusal precedes any shaping.
    response = await _post(client, _body(expected_revision=7, up=False, delay_ms=50))

    assert response.status_code == 500 and response.json()["reason"] == "failed"
    assert "QEMU did not accept" in response.json()["message"]
    assert env.host.sets == [] and _control(_lab(env), "lnk_1") is None


async def test_a_detached_host_interface_is_a_mismatch(client, env):
    _running(env)
    env.host.taps[_tap()]["master"] = None  # the TAP left the bridge

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    data = response.json()["data"]
    assert response.json()["status"] == "partial"
    assert (data["verification"], data["observed"]["tap"]) == (
        "mismatch", {"present": True, "attached": False, "up": True},
    )


@pytest.mark.parametrize("failure", ["host", "qmp"])
async def test_a_refused_command_fails_the_request_and_leaves_nothing_behind(client, env, audit_events, failure):
    _running(env)
    if failure == "host":
        env.host.refuse_set = host_net.HostNetError("RTNETLINK answers: No such file or directory")
    else:
        env.registry.refuse_set_link = True
    before = _lab(env)

    response = await _post(client, _body(expected_revision=7, up=False, delay_ms=50))

    assert response.status_code == 500, response.text
    failure_body = response.json()
    assert (failure_body["code"], failure_body["status"], failure_body["reason"]) == (500, "fail", "failed")
    assert ("QEMU did not accept" if failure == "qmp" else "host did not accept") in failure_body["message"]
    # Neither the lab file nor its revision changed, and nothing is announced.
    assert _lab(env) == before
    assert audit_events == [] and env.events == []


async def test_a_refused_command_on_a_legacy_lab_changes_only_the_node_mark_599(client, env, audit_events):
    document = lab_document()
    del document["meta"]["last_node_id"]
    _write_lab(env, document)
    _running(env)
    env.host.refuse_set = host_net.HostNetError("RTNETLINK answers: No such file or directory")
    before = _lab(env)

    response = await _post(client, _body(expected_revision=7, up=False, delay_ms=50))

    assert response.status_code == 500, response.text
    after = _lab(env)
    assert after["meta"].pop("last_node_id") == 4
    assert after == before
    assert audit_events == [] and env.events == []


async def test_a_failed_shaping_after_the_carrier_dropped_puts_the_carrier_back(client, env):
    _running(env)
    env.host.refuse_set = host_net.HostNetError("tc failed")

    response = await _post(client, _body(expected_revision=7, up=False, delay_ms=50))

    assert response.status_code == 500 and response.json()["reason"] == "failed"
    # Dropped for the request, then put back when the rest failed.
    assert env.registry.carrier_flips() == [("set_link", 1, 0, False), ("set_link", 1, 0, True)]
    assert _control(_lab(env), "lnk_1") is None


async def test_a_node_that_stops_midway_is_busy_and_nothing_stays_changed(client, env):
    _running(env)
    env.registry.vanish_after = 2  # present through validation, gone when enforcing

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    assert response.status_code == 409, response.text
    assert response.json()["reason"] == "busy"
    assert _control(_lab(env), "lnk_1") is None
    assert _lab(env)["meta"]["revision"] == 7
    assert env.host.sets == []


async def test_an_interface_attached_to_another_network_is_refused(client, env):
    record = _running(env)
    record["interface_attachments"][0]["network_id"] = 2

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    assert response.status_code == 422
    assert [r["code"] for r in response.json()["data"]["reasons"]] == ["interface_not_attached"]
    assert env.host.sets == []


async def test_a_runtime_record_naming_another_tap_cannot_redirect_the_command(client, env):
    record = _running(env)
    record["interface_attachments"][0]["tap_name"] = "eth0"

    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    assert response.status_code == 422
    assert [r["code"] for r in response.json()["data"]["reasons"]] == ["interface_not_attached"]
    # The report still reads the endpoint back, naming only the derived TAP; "eth0" never reaches the host.
    assert env.host.sets == [] and {call[1] for call in env.host.calls} == {_tap()}


async def test_another_change_on_the_same_interface_makes_the_request_busy(client, env, monkeypatch):
    _running(env)
    monkeypatch.setattr(runtime_mutex, "DEFAULT_ACQUIRE_TIMEOUT_S", 0.2)
    with runtime_mutex.runtime_mutex.acquire_sync(LAB_ID, 1, 0):
        response = await _post(client, _body(expected_revision=7, delay_ms=50))

    assert response.status_code == 409 and response.json()["reason"] == "busy"
    assert env.host.sets == [] and _control(_lab(env), "lnk_1") is None


async def test_a_locked_lab_is_busy_with_retry_after(client, env, monkeypatch):
    @contextlib.asynccontextmanager
    async def locked(*_args, **_kwargs):
        raise LabLockTimeout("Could not acquire lock on lab x within 5.0s")
        yield  # pragma: no cover

    monkeypatch.setattr(service_module, "locked_lab_async", locked)
    response = await _post(client, _body(expected_revision=7, delay_ms=50))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "2"
    assert response.json()["reason"] == "busy"


# -- access --------------------------------------------------------------------


async def test_a_scoped_user_cannot_read_or_set_a_foreign_lab(client, env):
    client.app.dependency_overrides[get_current_user] = lambda: _member("/team")
    url = "/api/labs/other/lab.json/links/lnk_1/runtime"

    for response in (await client.http.get(url), await client.http.post(url, json=_body(expected_revision=7))):
        assert response.status_code == 403
        assert response.json() == {"code": 403, "status": "fail", "message": "Access denied."}
    assert env.host.calls == []


async def test_unauthenticated_calls_change_nothing(client, env):
    client.app.dependency_overrides.pop(get_current_user)

    for response in (await _get(client), await _post(client, _body(expected_revision=7))):
        assert response.status_code == 401
    assert env.host.calls == []


async def test_a_member_may_control_a_link_in_a_lab_they_own(client, env):
    client.app.dependency_overrides[get_current_user] = lambda: _member("/other")

    response = await _post(client, _body(expected_revision=7, delay_ms=5))

    assert response.status_code == 200, response.text
    assert response.json()["data"]["outcome"] == "pending"


# -- the runtime keeps the saved settings in force ----------------------------


def _qmp_recorder(service: NodeRuntimeService, qmp: list[tuple], monkeypatch) -> None:
    monkeypatch.setattr(
        service, "_qmp_command",
        lambda socket, command, arguments=None: qmp.append((command, arguments)) or {"return": {}},
    )


def test_the_reconciler_keeps_a_held_down_carrier_down_and_applies_saved_shaping(env, monkeypatch):
    """The lab-open reconcile converges to the links' control records."""
    service = NodeRuntimeService()
    service._is_runtime_alive = lambda _runtime: True
    service._registry[service._key(LAB_ID, 1)] = env.registry.running(LAB_ID, 1, {0: 1, 1: 1})
    for index in (0, 1):
        env.host.attach(_tap(1, index), host_net.bridge_name(LAB_ID, 1))
    qmp: list[tuple] = []
    _qmp_recorder(service, qmp, monkeypatch)
    lab_data = _lab(env)
    lab_data["links"][0]["control"] = {"up": False, **ZERO, "delay_ms": 20}   # lnk_1: node 1, iface 0
    lab_data["links"][3]["control"] = {"up": True, **ZERO}                    # lnk_4: node 1, iface 1

    summary = service.reconcile_qemu_node_links(LAB_ID, lab_data, lab_data["nodes"]["1"])

    assert ("set_link", {"name": "net0", "up": False}) in qmp       # held down by lnk_1
    assert ("set_link", {"name": "net1", "up": True}) in qmp        # lnk_4 stays up
    # Only the impaired link costs a host command, and the shaped TAP is recorded.
    assert env.host.sets == [("set", _tap(1, 0), 20, 0, 0, 0)]
    assert sorted(entry["interface_index"] for entry in summary["applied"]) == [0, 1]
    assert service._registry[service._key(LAB_ID, 1)]["shaped_taps"] == [_tap(1, 0)]


def test_the_reconciler_leaves_a_lab_without_control_records_alone(env, monkeypatch):
    service = NodeRuntimeService()
    service._is_runtime_alive = lambda _runtime: True
    service._registry[service._key(LAB_ID, 1)] = env.registry.running(LAB_ID, 1, {0: 1, 1: 1})
    for index in (0, 1):
        env.host.attach(_tap(1, index), host_net.bridge_name(LAB_ID, 1))
    qmp: list[tuple] = []
    _qmp_recorder(service, qmp, monkeypatch)

    service.reconcile_qemu_node_links(LAB_ID, _lab(env), _lab(env)["nodes"]["1"])

    # Carriers are driven as before; no TAP is shaped or read.
    assert len(qmp) == 2 and all(call == ("set_link", {"name": f"net{index}", "up": True}) for index, call in enumerate(qmp))
    assert env.host.calls == []


def test_the_lab_open_pass_sets_the_carrier_of_a_held_down_link_off(monkeypatch):
    from app.services import network_service

    lab_data = lab_document()
    lab_data["links"][0]["control"] = {"up": False, **ZERO}
    flips: list[tuple] = []

    class Runtime:
        def _runtime_record(self, *_args, **_kwargs):
            return {"kind": "qemu"}

        def reconcile_qemu_node_links(self, *_args, **_kwargs):
            return {}

        def set_qemu_nic_link(self, lab_id, node_id, index, *, up):
            flips.append((node_id, index, up))
            return True, None

    # The pass imports the registry class from the runtime module when it runs.
    monkeypatch.setattr("app.services.node_runtime_service.NodeRuntimeService", lambda: Runtime())

    network_service._reconcile_qemu_nic_link_state(LAB_ID, lab_data)

    assert (1, 0, False) in flips                               # held down by its link
    assert (1, 1, True) in flips and (2, 0, True) in flips      # every other connected NIC


def _inert_qemu_launch(monkeypatch, qmp: list[tuple]) -> None:
    """Make the QEMU boot path spawn nothing and record its QMP traffic."""
    process = SimpleNamespace(pid=4242, poll=lambda: None)

    def run(cmd, **_kwargs):
        if Path(cmd[0]).name == "qemu-img":  # the overlay file is written by qemu-img
            Path(cmd[-1]).write_text("overlay")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", lambda cmd, **_kw: process)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", run)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", lambda pid: SimpleNamespace(create_time=lambda: 222.0))
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda binary: binary))
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.register", lambda *a, **kw: None)
    monkeypatch.setattr(
        NodeRuntimeService, "_qmp_command",
        lambda self, socket, command, arguments=None: qmp.append((command, arguments)) or {"return": {}},
    )


def _bootable(env, monkeypatch, links: list[dict]) -> tuple[dict, dict]:
    _stub_host_net_for_qemu_start(monkeypatch)  # TAPs are named nve-test-d{node}i{iface}
    image = env.settings.IMAGES_DIR / "qemu" / "router-image"
    image.mkdir(parents=True, exist_ok=True)
    (image / "hda.qcow2").write_text("base-image")
    lab_data = lab_document()
    node = lab_data["nodes"]["1"]
    node.update(image="router-image", firstmac="50:00:00:01:00:00")
    lab_data["links"] = links
    for index in range(2):  # the boot loop finds the node's TAPs on the host
        env.host.attach(f"nve-test-d1i{index}", "nve-test-bridge-1")
    return lab_data, node


def test_a_start_shapes_the_taps_and_holds_a_controlled_carrier_down(env, monkeypatch):
    """The QEMU boot path: saved shaping is in place before the guest runs."""
    qmp: list[tuple] = []
    _inert_qemu_launch(monkeypatch, qmp)
    lab_data, node = _bootable(env, monkeypatch, [
        _link("lnk_1", 1, 0, 1, control={"up": False, **ZERO, "delay_ms": 10}),
        _link("lnk_4", 1, 1, 1),
    ])

    runtime = NodeRuntimeService()._start_qemu_node(lab_data, node)

    # Only the impaired link's TAP is shaped; its NIC starts with the carrier off.
    assert env.host.sets == [("set", "nve-test-d1i0", 10, 0, 0, 0)]
    assert ("set_link", {"name": "net0", "up": False}) in qmp
    assert ("set_link", {"name": "net1", "up": False}) not in qmp
    assert runtime["shaped_taps"] == ["nve-test-d1i0"]


def test_a_start_clears_shaping_a_reused_tap_still_carries(env, monkeypatch):
    qmp: list[tuple] = []
    _inert_qemu_launch(monkeypatch, qmp)
    lab_data, node = _bootable(env, monkeypatch, [_link("lnk_1", 1, 0, 1)])  # no control record
    monkeypatch.setattr(host_net, "tap_exists", lambda name: True)  # every TAP survived an earlier run

    runtime = NodeRuntimeService()._start_qemu_node(lab_data, node)

    assert sorted(env.host.sets) == [("set", "nve-test-d1i0", 0, 0, 0, 0), ("set", "nve-test-d1i1", 0, 0, 0, 0)]
    assert runtime["shaped_taps"] == []


def test_a_start_without_control_records_shapes_nothing(env, monkeypatch):
    qmp: list[tuple] = []
    _inert_qemu_launch(monkeypatch, qmp)
    lab_data, node = _bootable(env, monkeypatch, [_link("lnk_1", 1, 0, 1)])

    runtime = NodeRuntimeService()._start_qemu_node(lab_data, node)

    assert env.host.calls == [] and runtime["shaped_taps"] == []


def _reattach(env, monkeypatch, *, shaped: bool) -> dict:
    """Attach a boot NIC again while the node runs, as create_link does."""
    service = NodeRuntimeService()
    service._is_runtime_alive = lambda _runtime: True
    record = env.registry.running(LAB_ID, 1, {})
    if shaped:
        record["shaped_taps"] = [_tap()]
    for name, value in {
        "tap_exists": lambda name: True, "bridge_exists": lambda name: True,
        "link_master_any": lambda *a, **kw: None, "link_up": lambda name: None,
    }.items():
        monkeypatch.setattr(host_net, name, value)
    monkeypatch.setattr(service, "_resolve_runtime_driver", lambda *a: None)
    monkeypatch.setattr(service, "_qmp_command", lambda *a, **kw: {"return": {}})
    service._registry[service._key(LAB_ID, 1)] = record
    env.host.attach(_tap(), None)

    with runtime_mutex.runtime_mutex.acquire_sync(LAB_ID, 1, 0):
        service._attach_qemu_interface_locked(LAB_ID, 1, 1, 0, bridge_name="nove0000n1")
    return record


def test_reattaching_a_boot_tap_removes_the_shaping_of_a_deleted_link(env, monkeypatch):
    """A boot TAP outlives its links; a new link on it must not inherit the old shaping."""
    record = _reattach(env, monkeypatch, shaped=True)

    assert env.host.sets == [("set", _tap(), 0, 0, 0, 0)]
    assert record["shaped_taps"] == []


def test_reattaching_a_tap_this_backend_never_shaped_costs_no_host_command(env, monkeypatch):
    _reattach(env, monkeypatch, shaped=False)

    assert env.host.calls == []


def test_the_hooks_never_raise(monkeypatch):
    def explode(*_args, **_kwargs):
        raise OSError("helper gone")

    monkeypatch.setattr(host_net, "tap_shape_set", explode)
    for call in (
        lambda: service_module.shape_tap(None, None, LAB_ID, 1, 0, Control(delay_ms=5)),
        lambda: service_module.converge_at_start({"links": []}, LAB_ID, 1, {0: "nve0000d1i0"}, [0]),
        lambda: service_module.clear_stale_shaping(None, {"shaped_taps": ["nve0000d1i0"]}, LAB_ID, 1, 0),
    ):
        call()  # an unusable host is logged, never raised into a start or reconcile


# -- the record and the operation ---------------------------------------------


@pytest.mark.parametrize("record", [
    {"up": "yes"}, {"up": True, "delay_ms": -1}, {"up": True, "delay_ms": 10001},
    {"up": True, "jitter_ms": 5}, {"up": True, "delay_ms": 5.0}, {"up": True, "delay_ms": True},
    {"up": True, "delay_ms": 5, "jitter_ms": 6}, "nve0000d1i0", [True, 0, 0, 0, 0],
])
def test_a_record_this_service_did_not_write_is_not_read_as_settings(record):
    with pytest.raises(service_module.ControlRecordError):
        service_module.read_control({"control": record})
    assert service_module.saved_control({"control": record}) is None


def test_the_record_round_trips():
    control = Control(up=False, delay_ms=50, jitter_ms=5, loss_pct=1, bandwidth_kbps=10000)
    link: dict = {}
    service_module.write_control(link, control)

    assert service_module.read_control(link) == control
    assert service_module.read_control({}) is None
    assert service_module.Control().impaired is False and control.impaired is True


@pytest.mark.parametrize("changes", [
    {"delay_ms": 5, "device": "eth0"}, {"delay_ms": "5"}, {"delay_ms": True}, {"up": "yes"},
    {"delay_ms": 10001}, {"loss_pct": -1}, {"delay_ms": 5, "jitter_ms": 6},
])
async def test_an_in_process_caller_gets_the_same_refusals_as_the_http_route(env, changes):
    before = env.file.read_bytes()

    with pytest.raises(service_module.LinkRuntimeError) as refused:
        await service_module.lab_link_runtime.apply(LAB, "lnk_1", interface=(1, 0), expected_revision=7, **changes)

    assert (refused.value.status, refused.value.reason) == (422, "invalid_settings")
    assert env.file.read_bytes() == before and env.host.calls == []


async def test_an_unknown_mode_is_a_programming_error(env):
    with pytest.raises(ValueError):
        await service_module.lab_link_runtime.apply(LAB, "lnk_1", interface=(1, 0), expected_revision=7, mode="force")


@pytest.mark.parametrize("link", [
    {"from": {"network_id": 1}, "to": {"network_id": 2}},
    {"from": {"node_id": 1, "interface_index": 0}, "to": {"node_id": 2, "interface_index": 0}},
    {"from": {"node_id": 1}, "to": {}}, "not a link", {},
])
def test_only_a_node_interface_joined_to_a_network_is_an_endpoint(link):
    assert service_module.link_endpoints(link) is None


def test_an_endpoint_with_a_string_node_id_is_still_the_endpoint():
    link = {"from": {"node_id": "2", "interface_index": "1"}, "to": {"network_id": "3"}}

    assert service_module.link_endpoints(link) == ({"node_id": 2, "interface_index": 1}, 3)


def test_held_down_interfaces_names_only_the_links_held_down():
    lab_data = {"links": [
        {"id": "a", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}, "control": {"up": False, **ZERO}},
        {"id": "b", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 1}, "control": {"up": True, **ZERO}},
        {"id": "c", "from": {"node_id": 2, "interface_index": 0}, "to": {"network_id": 1}, "control": {"up": False, **ZERO}},
        {"id": "d", "from": {"node_id": 1, "interface_index": 5}, "to": {"network_id": 1}, "control": "broken"},
    ]}

    assert service_module.held_down_interfaces(lab_data, 1) == {0}
    assert service_module.control_for(lab_data, 1, 5) is None
    assert service_module.control_for(lab_data, 2, 0) == Control(up=False)
