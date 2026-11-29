# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Opt-in Nova-VE product API smoke tests for #436 cluster features.

``test_cluster_smoke`` qualifies the three machines and the network between
them. This module drives the shipped application instead: it logs in through
the real auth route, reads the cluster inventory, and — only when a lab run
ID is supplied — runs one unmistakably temporary lab through pinned node
placement, start, status, an optional remote console lookup and an optional
managed-network identity check, then stops the node and proves the lab is
gone. Every request goes to the controller origin; compute hosts are never
contacted directly, the module itself executes nothing, and nothing outside
the run's own lab is ever created or deleted.

Assertions are bound to the #436 controller contract (JSend envelopes
``{code,status,message,data}``, Host/Choice shapes, node
``placement_host_id``/``assigned_host_id``/``runtime_state``). Where the
contract is silent (the remote-console payload beyond a reachable
controller-origin endpoint, cluster fields on network info) only the
documented subset is asserted; see the README for the gap list.

Two shipped behaviours the three-host trial surfaced are honoured
explicitly. A missing lab is answered with the legacy JSend failure
envelope — HTTP 200 carrying ``{"status": "fail", "code": 404}`` — on the
lab GET and DELETE routes; exactly that envelope, or a plain HTTP 404, is
the accepted proof that this run's lab is gone, and a success envelope
never is, so a lab that still loads is never mistaken for a deleted one.
And the generic Docker fixture is started with the documented
``extras.command`` override (``tail -f /dev/null``, the placeholder from
the product's own Docker extras schema): an image whose default CMD exits
immediately fails the start before the runtime can resolve a container
PID.

The offline tests at the bottom validate this module's own guards — opt-in
gating, run ID and lab-name scoping, base URL validation, secret redaction,
disposal scoping, deletion-proof classification and the node fixture shape.
They never emulate a successful product run against fabricated fixtures.

Usage (details and unsupported cases in tests/cluster/README.md):

    NOVA_VE_PRODUCT_SMOKE=1 NOVA_VE_API_BASE=https://nova.example.com \
    NOVA_VE_API_USERNAME=admin NOVA_VE_API_PASSWORD='...' \
    NOVA_VE_CLUSTER_LAB_RUN=product-run-01 \
    python -m pytest tests/cluster/test_cluster_product.py -v

Read-only inventory checks run without NOVA_VE_CLUSTER_LAB_RUN; the lab
lifecycle needs it. NOVA_VE_API_TOKEN can replace username/password.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx
import pytest

PRODUCT_SMOKE_ENV = "NOVA_VE_PRODUCT_SMOKE"
LAB_RUN_ENV = "NOVA_VE_CLUSTER_LAB_RUN"

# Same run-ID alphabet as the underlay harness: disposable names that can be
# traced to one deliberate run.
_RUN_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{5,31}")

LAB_NAME_PREFIX = "zz-436-product-smoke"
LAB_NAME_RE = re.compile(r"^zz-436-product-smoke-[a-z0-9][a-z0-9-]{5,31}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

HOST_STATUSES = {"pending", "ready", "degraded", "draining", "unreachable"}
CHECK_IDS = {"identity", "runtime", "overlay", "ready"}
CHECK_STATES = {"ok", "pending", "failed"}
HOST_RUNTIMES = ("qemu", "docker", "iol", "dynamips")
HOST_RESOURCE_KEYS = (
    "cpu_count", "cpu_capacity", "cpu_reserved", "cpu_percent",
    "ram_total_mb", "ram_capacity_mb", "ram_reserved_mb", "ram_used_mb",
    "disk_total_mb", "disk_free_mb", "running_nodes",
)
HOST_DETAIL_KEYS = (
    "id", "name", "is_local", "roles", "status", "capabilities", "resources",
    "drained", "last_seen", "sample_time", "stale", "version", "checks",
)
CHOICE_KEYS = (
    "id", "name", "is_local", "status", "eligible", "reasons",
    "capabilities", "resources",
)
RELEASE_HOST_LIMIT = 3
RUNTIME_STATES = {"running", "stopped", "unknown", "reserved", "failed"}

# The node the smoke starts: small, no KVM, and an image the Docker template
# whitelists. Override when the qualification hosts carry something else.
DEFAULT_NODE_TYPE = "docker"
DEFAULT_NODE_TEMPLATE = "docker"
DEFAULT_NODE_IMAGE = "alpine:latest"
NODE_CPU = 1
NODE_RAM_MB = 1024
# A generic image's default CMD (alpine's ``/bin/sh``) exits immediately, so
# the runtime fails the start with "Could not resolve container PID via
# docker inspect". The product's Docker extras schema documents the override:
# ``command`` replaces the image CMD and is appended verbatim when given as a
# list. Its own placeholder for a container that stays up is used here.
DOCKER_NODE_COMMAND = ["tail", "-f", "/dev/null"]


class ProductSmokeError(RuntimeError):
    """A refusal with an actionable, secret-free message."""


def _lab_name(run_id: str) -> str:
    return f"{LAB_NAME_PREFIX}-{run_id}"


def _is_ours(api_lab_path: str) -> bool:
    """True only for the lab file this module could have created.

    The API lab path is the relative filename (``zz-436-product-smoke-<run>
    .json``). Anything nested, non-JSON, or outside the prefix is somebody
    else's lab and must never be deleted by this module.
    """
    path = api_lab_path.strip().strip("/")
    if "/" in path:
        return False
    if not path.endswith(".json"):
        return False
    return bool(LAB_NAME_RE.fullmatch(path[: -len(".json")]))


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _parse_body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _render_body(body: Any) -> str:
    if isinstance(body, dict):
        return json.dumps(body, sort_keys=True)
    return str(body)


def _jsend_success(resp: httpx.Response, body: Any) -> bool:
    """True only for HTTP 200 carrying a JSend success envelope."""
    return resp.status_code == 200 and isinstance(body, dict) and body.get("status") == "success"


def _lab_gone(resp: httpx.Response, body: Any) -> bool:
    """True only for the two answers that prove this run's lab is absent.

    The shipped app reports a missing lab on the lab GET and DELETE routes
    with the legacy JSend failure envelope — HTTP 200 carrying
    ``{"status": "fail", "code": 404, ...}`` — while other failures reuse the
    same envelope with a different code. Absence is therefore confirmed by a
    plain HTTP 404, or by exactly that fail/404 envelope: a success envelope
    never counts (a lab that still loads is not deleted), and neither does
    any other status or code, so an authorisation or transport failure can
    never read as a clean deletion.
    """
    if resp.status_code == 404:
        return True
    return (
        resp.status_code == 200
        and isinstance(body, dict)
        and body.get("status") == "fail"
        and body.get("code") == 404
    )


@dataclass(frozen=True)
class ProductSmokeConfig:
    base_url: str
    username: str | None
    password: str | None
    token: str | None
    verify_tls: bool
    expected_hosts: int
    pin_host_id: str | None
    console: bool
    network: bool
    node_type: str
    node_template: str
    node_image: str
    start_timeout: float
    request_timeout: float

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ProductSmokeConfig:
        problems: list[str] = []

        base_url = env.get("NOVA_VE_API_BASE", "").strip()
        normalized_base = ""
        if not base_url:
            problems.append("set NOVA_VE_API_BASE to the controller origin, e.g. https://nova.example.com")
        else:
            parsed = urlparse(base_url)
            if parsed.scheme not in ("http", "https"):
                problems.append("NOVA_VE_API_BASE must start with http:// or https://")
            if not parsed.netloc:
                problems.append("NOVA_VE_API_BASE has no host")
            if parsed.username or parsed.password:
                # Credentials in the URL leak into logs and shell history.
                problems.append("put credentials in NOVA_VE_API_TOKEN or NOVA_VE_API_USERNAME/PASSWORD, not the URL")
            if parsed.query or parsed.fragment:
                problems.append("NOVA_VE_API_BASE must not carry a query or fragment")
            if not problems:
                prefix = parsed.path.strip("/")
                normalized_base = f"{parsed.scheme}://{parsed.netloc}/{prefix}/" if prefix else f"{parsed.scheme}://{parsed.netloc}/"

        token = env.get("NOVA_VE_API_TOKEN", "").strip() or None
        username = env.get("NOVA_VE_API_USERNAME", "").strip() or None
        password = env.get("NOVA_VE_API_PASSWORD") or None
        password = password.strip() if password and password.strip() else None
        if not token and not (username and password):
            problems.append("authenticate with NOVA_VE_API_TOKEN, or NOVA_VE_API_USERNAME and NOVA_VE_API_PASSWORD")

        verify_tls = env.get("NOVA_VE_API_VERIFY_TLS", "1").strip() not in ("0", "false", "no")

        try:
            expected_hosts = int(env.get("NOVA_VE_CLUSTER_HOSTS", str(RELEASE_HOST_LIMIT)))
        except ValueError:
            expected_hosts = 0
        if not 1 <= expected_hosts <= RELEASE_HOST_LIMIT:
            problems.append(f"NOVA_VE_CLUSTER_HOSTS must be 1 to {RELEASE_HOST_LIMIT} (the #436 release limit)")

        pin_host_id = env.get("NOVA_VE_CLUSTER_PIN_HOST", "").strip() or None

        node_type = env.get("NOVA_VE_CLUSTER_NODE_TYPE", DEFAULT_NODE_TYPE).strip()
        if node_type not in HOST_RUNTIMES:
            problems.append(f"NOVA_VE_CLUSTER_NODE_TYPE must be one of {', '.join(HOST_RUNTIMES)}")
        node_template = env.get("NOVA_VE_CLUSTER_NODE_TEMPLATE", DEFAULT_NODE_TEMPLATE).strip()
        node_image = env.get("NOVA_VE_CLUSTER_NODE_IMAGE", DEFAULT_NODE_IMAGE).strip()
        if not node_template:
            problems.append("NOVA_VE_CLUSTER_NODE_TEMPLATE must not be empty")
        if not node_image:
            problems.append("NOVA_VE_CLUSTER_NODE_IMAGE must not be empty")

        def _positive_float(name: str, default: str) -> float:
            try:
                value = float(env.get(name, default))
            except ValueError:
                value = 0.0
            if value <= 0:
                problems.append(f"{name} must be a positive number of seconds")
            return value

        start_timeout = _positive_float("NOVA_VE_CLUSTER_START_TIMEOUT", "300")
        request_timeout = _positive_float("NOVA_VE_API_TIMEOUT", "30")

        if problems:
            raise ProductSmokeError("; ".join(problems))
        return cls(
            base_url=normalized_base,
            username=username,
            password=password,
            token=token,
            verify_tls=verify_tls,
            expected_hosts=expected_hosts,
            pin_host_id=pin_host_id,
            console=env.get("NOVA_VE_CLUSTER_CONSOLE", "") == "1",
            network=env.get("NOVA_VE_CLUSTER_NETWORK", "") == "1",
            node_type=node_type,
            node_template=node_template,
            node_image=node_image,
            start_timeout=start_timeout,
            request_timeout=request_timeout,
        )


class ApiClient:
    """A minimal JSend-speaking client. Never logs headers or secrets."""

    def __init__(self, config: ProductSmokeConfig):
        self.config = config
        self._secrets = [s for s in (config.password, config.token) if s]
        headers = {"Authorization": f"Bearer {config.token}"} if config.token else {}
        self._client = httpx.Client(
            base_url=config.base_url,
            headers=headers,
            timeout=config.request_timeout,
            verify=config.verify_tls,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def _redact(self, text: str) -> str:
        return _redact(text, self._secrets)

    def _failure(self, method: str, path: str, resp: httpx.Response) -> str:
        body = _parse_body(resp)
        return self._redact(
            f"{method} {path} failed: HTTP {resp.status_code}: {_render_body(body)[:600]}"
        )

    def request(
        self, method: str, path: str, *, params: dict | None = None,
        json: dict | None = None, timeout: float | None = None,
    ) -> httpx.Response:
        try:
            return self._client.request(method, path, params=params, json=json, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ProductSmokeError(
                self._redact(f"{method} {path} could not reach {self.config.base_url}: {exc}")
            ) from None

    def raw(self, method: str, path: str, **kwargs) -> tuple[httpx.Response, Any]:
        resp = self.request(method, path, **kwargs)
        return resp, _parse_body(resp)

    def jsend(
        self, method: str, path: str, *, params: dict | None = None,
        json: dict | None = None, expect: tuple[int, ...] = (200,),
        timeout: float | None = None,
    ) -> dict:
        """Perform a request and require a success JSend envelope."""
        resp = self.request(method, path, params=params, json=json, timeout=timeout)
        body = _parse_body(resp)
        if resp.status_code not in expect or not isinstance(body, dict) or body.get("status") != "success":
            raise ProductSmokeError(self._failure(method, path, resp))
        return body

    def login(self) -> None:
        if self.config.token:
            return
        resp = self.request(
            "POST", "api/auth/login",
            json={"username": self.config.username, "password": self.config.password},
        )
        body = _parse_body(resp)
        token = body.get("access_token") if isinstance(body, dict) else None
        if resp.status_code != 200 or not token or body.get("status") != "success":
            raise ProductSmokeError(
                self._failure("POST", "api/auth/login", resp)
                + " — check NOVA_VE_API_USERNAME/NOVA_VE_API_PASSWORD, or set NOVA_VE_API_TOKEN"
            )
        self._secrets.append(token)
        self._client.headers["Authorization"] = f"Bearer {token}"


# --- live fixtures ----------------------------------------------------------


def _node_create_body(name: str, placement_host_id: str | None, config: ProductSmokeConfig) -> dict:
    """The node-create body the smoke starts, in the product's exact shape.

    ``placement_host_id`` is always sent; an explicit ``None`` means
    automatic placement and must be stored distinctly from an omitted field.
    Docker nodes carry the documented ``extras.command`` override so a
    generic image stays running; the field is Docker-only, so it is not sent
    for other runtimes.
    """
    body: dict[str, Any] = {
        "name": name,
        "type": config.node_type,
        "template": config.node_template,
        "image": config.node_image,
        "cpu": NODE_CPU,
        "ram": NODE_RAM_MB,
        "ethernet": 1,
        "console": "telnet",
        "placement_host_id": placement_host_id,
    }
    if config.node_type == "docker":
        body["extras"] = {"command": DOCKER_NODE_COMMAND}
    return body


@pytest.fixture(scope="module")
def smoke_config():
    if os.environ.get(PRODUCT_SMOKE_ENV) != "1":
        pytest.skip(f"product API smoke tests require {PRODUCT_SMOKE_ENV}=1 (see tests/cluster/README.md)")
    try:
        return ProductSmokeConfig.from_env(os.environ)
    except ProductSmokeError as exc:
        pytest.fail(str(exc))


@pytest.fixture(scope="module")
def api(smoke_config):
    client = ApiClient(smoke_config)
    try:
        client.login()
    except ProductSmokeError as exc:
        client.close()
        pytest.fail(str(exc))
    yield client
    try:
        client.request("POST", "api/auth/logout")
    except Exception:  # best effort; the token expires on its own
        pass
    client.close()


@pytest.fixture(scope="module")
def cluster_hosts(api):
    try:
        body = api.jsend("GET", "api/cluster/hosts")
    except ProductSmokeError as exc:
        pytest.fail(
            f"{exc}\n"
            "GET /api/cluster/hosts is part of the #436 contract (controller-contract.md). "
            "A build without the /api/cluster routes cannot run this smoke; HTTP 403 means "
            "the account is not an admin."
        )
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("hosts"), list):
        pytest.fail(f"GET /api/cluster/hosts data must be a Host list (#436 contract); got {_render_body(data)[:300]}")
    return data


@pytest.fixture(scope="module")
def pin_host_id(cluster_hosts, smoke_config):
    hosts = cluster_hosts["hosts"]
    if smoke_config.pin_host_id:
        pinned = next((h for h in hosts if h.get("id") == smoke_config.pin_host_id), None)
        if pinned is None:
            pytest.fail(
                f"NOVA_VE_CLUSTER_PIN_HOST={smoke_config.pin_host_id} is not an enrolled host; "
                f"enrolled ids: {[h.get('id') for h in hosts]}"
            )
        return smoke_config.pin_host_id
    ready_remote = [
        h for h in hosts if h.get("status") == "ready" and not h.get("is_local")
    ]
    if ready_remote:
        return ready_remote[0]["id"]
    local = next((h for h in hosts if h.get("is_local")), None)
    if local is None:
        pytest.fail("no enrolled host to pin against")
    return local["id"]


@pytest.fixture(scope="module")
def lab_scope(smoke_config):
    run_id = os.environ.get(LAB_RUN_ENV, "")
    if not _RUN_ID_RE.fullmatch(run_id):
        pytest.skip(
            f"lab lifecycle checks require {LAB_RUN_ENV}=<6-32 chars of a-z, 0-9 and '-'>; "
            "the read-only inventory checks above still ran"
        )
    return run_id


@pytest.fixture(scope="module")
def console_check(smoke_config):
    if not smoke_config.console:
        pytest.skip("remote console checks require NOVA_VE_CLUSTER_CONSOLE=1 (see tests/cluster/README.md)")


@pytest.fixture(scope="module")
def network_check(smoke_config):
    if not smoke_config.network:
        pytest.skip("managed network checks require NOVA_VE_CLUSTER_NETWORK=1 (see tests/cluster/README.md)")


@pytest.fixture(scope="module")
def lab(api, lab_scope):
    """Create the run's one lab; share its bookkeeping; dispose of it."""
    state: dict[str, Any] = {"path": None, "nodes": [], "started": []}
    body = api.jsend("POST", "api/labs/", json={"name": _lab_name(lab_scope)})
    data = body.get("data") or {}
    path = str(data.get("filename") or "").strip()
    if not path:
        pytest.fail(f"lab create returned no filename: {_render_body(body)[:300]}")
    if not _is_ours(path):
        # Defense in depth: never operate on a lab we would refuse to delete.
        pytest.fail(f"created lab path {path!r} does not match this run's guard; refusing to continue")
    state["path"] = path
    try:
        yield state
    finally:
        problems = _dispose(api, state, lab_scope)
        if problems:
            # Teardown-time leftovers must fail the run even if a test already
            # reported them; disposal problems are blockers, not noise.
            raise ProductSmokeError("; ".join(problems))


def _best_effort_stop(api: ApiClient, state: dict, node_id: int) -> None:
    try:
        api.jsend("GET", f"api/labs/{state['path']}/nodes/{node_id}/stop", timeout=120)
    except ProductSmokeError:
        pass  # reported by the deletion or verification steps below


def _dispose(api: ApiClient, state: dict, run_id: str) -> list[str]:
    """Stop only this run's started nodes, delete only this run's lab.

    Idempotent, so the explicit disposal test and the lab fixture teardown
    can both run it: once the lab answers that it is gone — a plain HTTP 404
    or the app's legacy HTTP 200 JSend fail ``code:404`` envelope — there is
    nothing left of this run to stop or delete. Returns every problem; an
    empty list means the lab and everything in it is gone.
    """
    path = state.get("path")
    if path is None:
        return ["lab was never created"]
    if not _is_ours(path):
        return [f"refusing to delete {path!r}: it does not match this run's lab guard"]

    resp, body = api.raw("GET", f"api/labs/{path}")
    if _lab_gone(resp, body):
        return []
    if not _jsend_success(resp, body):
        return [f"unexpected state while disposing: {api._failure('GET', f'api/labs/{path}', resp)}"]

    problems: list[str] = []
    for node_id in state.get("started", []):
        try:
            api.jsend("GET", f"api/labs/{path}/nodes/{node_id}/stop", timeout=120)
        except ProductSmokeError as exc:
            problems.append(f"could not stop node {node_id}: {exc}")
    try:
        resp, body = api.raw("DELETE", f"api/labs/_/{path}", timeout=120)
    except ProductSmokeError as exc:
        problems.append(f"could not delete the lab: {exc}")
    else:
        # A successful deletion, or the same proof that it is already gone:
        # both leave nothing of this run behind. Anything else is a failure.
        if not (_jsend_success(resp, body) or _lab_gone(resp, body)):
            problems.append(
                f"could not delete the lab: {api._failure('DELETE', f'api/labs/_/{path}', resp)}"
            )
    return problems


def _leftover_labs(api: ApiClient, run_id: str) -> list[str]:
    """Labs in the user's whole tree that still carry this run's lab name."""
    expected = f"{_lab_name(run_id)}.json"
    body = api.jsend("GET", "api/folders/")
    labs = (body.get("data") or {}).get("labs") or []
    found = []
    for entry in labs:
        if not isinstance(entry, dict):
            continue
        names = {str(entry.get("file") or ""), str(entry.get("path") or "").strip("/")}
        if any(n == expected or n.endswith(f"/{expected}") for n in names):
            found.append(_render_body(entry)[:200])
    return found


def _await_runtime_state(
    api: ApiClient, lab_path: str, node_id: int, want: str, timeout: float
) -> dict:
    """Poll the node until runtime_state reaches ``want`` (#436 contract).

    The contract makes start asynchronous: agents report the observed result
    before a resource is marked ready, so ``running`` is read back, not
    assumed from the start response.
    """
    deadline = time.monotonic() + timeout
    node: dict = {}
    while True:
        node = api.jsend("GET", f"api/labs/{lab_path}/nodes/{node_id}")["data"]
        state = node.get("runtime_state")
        if state == want:
            return node
        if state == "failed":
            pytest.fail(
                f"node {node_id} reached runtime_state=failed: {node.get('runtime_error')!r}"
            )
        if state not in RUNTIME_STATES and state is not None:
            pytest.fail(f"node {node_id} reported unknown runtime_state {state!r} (#436 contract)")
        if time.monotonic() >= deadline:
            pytest.fail(
                f"node {node_id} did not reach runtime_state={want!r} within {timeout:.0f}s "
                f"(last observed {state!r}); a build without #436 cluster enrichment "
                "does not report runtime_state at all"
            )
        time.sleep(2.0)


@pytest.fixture(scope="module")
def smoke_nodes(api, lab, smoke_config, pin_host_id):
    """Two nodes: one pinned, one explicitly automatic (null placement)."""
    pinned = api.jsend(
        "POST", f"api/labs/{lab['path']}/nodes",
        json=_node_create_body("zz436-smoke-pinned", pin_host_id, smoke_config),
    )["data"]
    auto = api.jsend(
        "POST", f"api/labs/{lab['path']}/nodes",
        json=_node_create_body("zz436-smoke-auto", None, smoke_config),
    )["data"]
    lab["nodes"] = [pinned.get("id"), auto.get("id")]
    if not all(isinstance(n, int) and n > 0 for n in lab["nodes"]):
        pytest.fail(f"node creation did not return usable ids: {lab['nodes']!r}")
    return {"pinned": pinned["id"], "auto": auto["id"]}


@pytest.fixture(scope="module")
def running_pinned_node(api, lab, smoke_nodes, smoke_config):
    """Start the pinned node and wait until the app reports it running."""
    node_id = smoke_nodes["pinned"]
    if node_id not in lab["started"]:
        api.jsend(
            "GET", f"api/labs/{lab['path']}/nodes/{node_id}/start",
            timeout=smoke_config.start_timeout,
        )
        lab["started"].append(node_id)
    _await_runtime_state(api, lab["path"], node_id, "running", smoke_config.start_timeout)
    yield node_id
    _best_effort_stop(api, lab, node_id)


# --- live tests -------------------------------------------------------------


def test_cluster_hosts_enrolled(cluster_hosts, smoke_config):
    """The app reports the expected enrolled hosts in the contract's shape."""
    expected = smoke_config.expected_hosts
    hosts = cluster_hosts["hosts"]
    assert cluster_hosts.get("limit") == RELEASE_HOST_LIMIT, (
        "the server must return the release host limit (#436 contract)"
    )
    assert len(hosts) == expected, (
        f"expected {expected} enrolled host(s), got {[h.get('id') for h in hosts]}; "
        "set NOVA_VE_CLUSTER_HOSTS for a standalone (1) or two-host (2) run"
    )
    ids = [h.get("id") for h in hosts]
    assert len(set(ids)) == len(ids), "host ids must be unique"

    local = [h for h in hosts if h.get("is_local")]
    assert len(local) == 1, "exactly one host must be the controller's local host"

    enabled = cluster_hosts.get("cluster_enabled")
    assert isinstance(enabled, bool)
    if expected > 1:
        assert enabled is True, "with enrolled peers the cluster must be enabled"

    for host in hosts:
        missing = [k for k in HOST_DETAIL_KEYS if k not in host]
        assert not missing, f"host {host.get('id')} is missing contract keys: {missing}"
        assert host["status"] in HOST_STATUSES
        assert host["roles"] and "compute" in host["roles"], (
            f"host {host['id']} must run a compute agent"
        )
        assert isinstance(host["drained"], bool)
        for check in host.get("checks") or []:
            assert check.get("id") in CHECK_IDS, f"unknown check id {check.get('id')!r}"
            assert check.get("state") in CHECK_STATES
        if host["status"] == "ready":
            runtimes = (host.get("capabilities") or {}).get("runtimes") or {}
            missing_runtimes = [r for r in HOST_RUNTIMES if r not in runtimes]
            assert not missing_runtimes, (
                f"ready host {host['id']} must advertise every runtime capability: "
                f"missing {missing_runtimes}"
            )
            resources = host.get("resources") or {}
            missing_resources = [k for k in HOST_RESOURCE_KEYS if k not in resources]
            assert not missing_resources, (
                f"ready host {host['id']} must report full resources: missing {missing_resources}"
            )
    assert "controller" in local[0]["roles"], "the local host also runs the controller"

    if expected > 1:
        not_ready = [f"{h['id']}={h['status']}" for h in hosts if h["status"] != "ready"]
        assert not not_ready, (
            f"every enrolled host must be ready for the qualification run: {not_ready}"
        )


def test_placement_lists_eligible_hosts(api, cluster_hosts, pin_host_id, smoke_config):
    """Placement choices carry the contract's Choice shape for our node."""
    body = api.jsend(
        "GET", "api/cluster/placement",
        params={
            "type": smoke_config.node_type,
            "image": smoke_config.node_image,
            "template": smoke_config.node_template,
            "cpu": NODE_CPU,
            "ram": NODE_RAM_MB,
        },
    )
    data = body["data"]
    assert data.get("limit") == RELEASE_HOST_LIMIT
    assert isinstance(data.get("cluster_enabled"), bool)

    choices = data["hosts"]
    assert isinstance(choices, list) and choices, "placement must return at least one choice"
    for choice in choices:
        missing = [k for k in CHOICE_KEYS if k not in choice]
        assert not missing, f"placement choice {choice.get('id')} is missing keys: {missing}"
        for reason in choice.get("reasons") or []:
            assert reason.get("reason") and reason.get("message"), (
                f"ineligibility reason must be structured (#436 contract): {reason!r}"
            )
    enrolled = {h.get("id") for h in cluster_hosts["hosts"]}
    listed = {c["id"] for c in choices}
    assert enrolled <= listed, f"every enrolled host must appear in placement choices; missing {enrolled - listed}"

    pinned = next((c for c in choices if c["id"] == pin_host_id), None)
    assert pinned is not None, f"pinned host {pin_host_id} is not listed in placement choices"
    assert pinned["eligible"], (
        f"pinned host {pin_host_id} is not eligible for this node: {pinned['reasons']}"
    )


def test_cluster_status_totals(api, cluster_hosts, smoke_config):
    """Cluster status totals never count a missing sample as capacity."""
    body = api.jsend("GET", "api/cluster/status")
    data = body["data"]
    expected = smoke_config.expected_hosts
    assert data.get("hosts_total") == expected
    reporting = data.get("hosts_reporting")
    assert isinstance(reporting, int)
    if expected > 1:
        assert reporting == expected, "every enrolled host should be reporting for this run"
    else:
        assert reporting >= 0
    totals = data.get("totals")
    assert isinstance(totals, dict) and totals, "status must carry cluster totals"
    for host in data.get("hosts") or []:
        assert host.get("id"), "status host view needs an id"
        assert isinstance(host.get("stale"), bool)
        assert "sample_time" in host and "last_seen" in host


def test_lab_is_created_and_scoped(api, lab, lab_scope):
    """The run's lab exists under its unmistakable name at the user root."""
    body = api.jsend("GET", f"api/labs/{lab['path']}")
    name = (body.get("data") or {}).get("meta", {}).get("name") or (body.get("data") or {}).get("name")
    assert name == _lab_name(lab_scope), f"lab name {name!r} does not identify the run"
    assert _is_ours(lab["path"])


def test_node_placement_round_trip(api, lab, smoke_nodes, pin_host_id):
    """Requested placement persists exactly as the contract stores it."""
    pinned = api.jsend("GET", f"api/labs/{lab['path']}/nodes/{smoke_nodes['pinned']}")["data"]
    assert pinned.get("placement_host_id") == pin_host_id, (
        f"pinned node must persist placement_host_id={pin_host_id!r} "
        "(#436 contract: node create accepts placement_host_id); "
        f"got {pinned.get('placement_host_id')!r}"
    )
    auto = api.jsend("GET", f"api/labs/{lab['path']}/nodes/{smoke_nodes['auto']}")["data"]
    assert "placement_host_id" in auto and auto["placement_host_id"] is None, (
        "explicit null means automatic placement and must be stored distinctly from "
        "an omitted field (#436 contract)"
    )


def test_managed_network_identity(api, lab, smoke_nodes, pin_host_id, network_check):
    """A managed network records its service host and answers network info."""
    body = api.jsend(
        "POST", f"api/labs/{lab['path']}/networks",
        json={
            "name": "zz436-smoke-net",
            "type": "linux_bridge",
            "config": {
                "cidr": "192.0.2.0/29",
                "dhcp": True,
                "dhcp_server": "192.0.2.1",
                "dhcp_start": "192.0.2.2",
                "dhcp_end": "192.0.2.6",
                "service_host_id": pin_host_id,
            },
        },
        expect=(200, 201),
    )
    network = body.get("network") or body.get("data") or {}
    network_id = network.get("id")
    assert network_id, f"network create returned no id: {_render_body(body)[:300]}"

    # Attach both nodes while they are stopped: record-level links.
    for key in ("pinned", "auto"):
        api.jsend(
            "POST", f"api/labs/{lab['path']}/links",
            json={
                "from": {"node_id": smoke_nodes[key], "interface_index": 0},
                "to": {"network_id": network_id},
            },
            expect=(200, 201),
        )

    listing = api.jsend("GET", f"api/labs/{lab['path']}/networks")["data"]
    record = (listing or {}).get(str(network_id))
    assert record, f"created network {network_id} is not in the lab's network list"
    config = record.get("config") or {}
    assert config.get("service_host_id") == pin_host_id, (
        f"managed network must persist config.service_host_id={pin_host_id!r} "
        "(#436 contract: network create/update accepts service_host_id); "
        f"got {config.get('service_host_id')!r}"
    )
    info = api.jsend("GET", f"api/labs/{lab['path']}/networks/{network_id}/info")["data"]
    assert isinstance(info, dict) and info, "network info must respond with details"


def test_start_assigns_the_pinned_host(api, lab, running_pinned_node, pin_host_id):
    """After start, the node is running on the host it was pinned to."""
    node = api.jsend("GET", f"api/labs/{lab['path']}/nodes/{running_pinned_node}")["data"]
    assert node.get("runtime_state") == "running"
    assert node.get("status") == 2, "a running node reports legacy status 2 (#436 contract)"
    assert node.get("assigned_host_id") == pin_host_id, (
        f"node must run on its pinned host {pin_host_id!r}; assigned to "
        f"{node.get('assigned_host_id')!r} (#436 contract: assigned_host_id is server-owned)"
    )
    assert node.get("data_host_id") in (None, pin_host_id), (
        "a node with no prior disks must keep its data on the host that started it"
    )


def test_remote_primary_console_endpoint(
    api, lab, running_pinned_node, cluster_hosts, console_check
):
    """A remote node's primary console is advertised at the controller."""
    node = api.jsend("GET", f"api/labs/{lab['path']}/nodes/{running_pinned_node}")["data"]
    local_id = next(h["id"] for h in cluster_hosts["hosts"] if h.get("is_local"))
    body = api.jsend("GET", f"api/labs/{lab['path']}/nodes/{running_pinned_node}/console")
    data = body["data"]
    assert data.get("console") in ("telnet", "vnc", "rdp")
    port = data.get("port")
    assert isinstance(port, int) and port > 0, "console port must be a positive integer"
    advertised = str(data.get("host") or "")
    assert advertised, "console endpoint must advertise a host"
    if node.get("assigned_host_id") not in (None, local_id):
        # Contract: browser clients and native console actions reach the node
        # through the controller origin, never by dialing the compute host.
        assert advertised in _LOOPBACK_HOSTS, (
            f"remote node console must be advertised on the controller origin, got {advertised!r}"
        )
    for key, value in data.items():
        if "token" in str(key).lower():
            assert value, "any console token field must be non-empty"


def test_stop_reports_stopped(api, lab, running_pinned_node, smoke_config):
    """Stop is confirmed through runtime_state, not the stop response."""
    api.jsend("GET", f"api/labs/{lab['path']}/nodes/{running_pinned_node}/stop", timeout=120)
    node = _await_runtime_state(
        api, lab["path"], running_pinned_node, "stopped", smoke_config.start_timeout
    )
    assert node.get("runtime_state") == "stopped"
    assert node.get("status") == 0, "a stopped node reports legacy status 0"


def test_disposal_removes_the_lab(api, lab, lab_scope):
    """Nothing this run created survives it."""
    problems = _dispose(api, lab, lab_scope)
    assert problems == [], f"disposal incomplete: {problems}"
    resp, body = api.raw("GET", f"api/labs/{lab['path']}")
    assert _lab_gone(resp, body), (
        "the deleted lab must be proven gone: a plain HTTP 404, or the app's "
        "legacy HTTP 200 JSend fail envelope with code 404, and nothing else; "
        f"got HTTP {resp.status_code} {_render_body(body)[:200]}"
    )
    leftovers = _leftover_labs(api, lab_scope)
    assert leftovers == [], f"labs with this run's name still exist: {leftovers}"


# --- offline guard tests (always run, no network) ---------------------------


def test_lab_guard_scopes_all_writes_to_this_module():
    assert _is_ours("zz-436-product-smoke-run001.json")
    assert _is_ours("/zz-436-product-smoke-product-run-01.json")
    for foreign in [
        "admin-lab.json",  # not ours at all
        "zz-436-product-smoke-AB0123.json",  # uppercase run part
        "zz-436-product-smoke-ab.json",  # run part too short
        "zz-436-product-smoke-run001",  # not a lab file
        "folder/zz-436-product-smoke-run001.json",  # nested: never ours
        "../zz-436-product-smoke-run001.json",  # traversal
        "",  # nothing
        "zz-436-product-smoke-run001.json.bak",  # suffix abuse
    ]:
        assert not _is_ours(foreign), foreign


def test_lab_names_identify_the_run():
    first, second = _lab_name("run-01"), _lab_name("run-02")
    assert first == "zz-436-product-smoke-run-01"
    assert first != second
    assert LAB_NAME_RE.fullmatch(first) and LAB_NAME_RE.fullmatch(second)
    # The run-ID alphabet matches the underlay harness rules.
    assert _RUN_ID_RE.fullmatch("product-run-01")
    for invalid in ["Run-01", "run", "x; reboot", "product_run_01", "a" * 33]:
        assert not _RUN_ID_RE.fullmatch(invalid), invalid


def test_config_requires_endpoint_and_credentials():
    with pytest.raises(ProductSmokeError, match="NOVA_VE_API_BASE"):
        ProductSmokeConfig.from_env({})
    with pytest.raises(ProductSmokeError, match="NOVA_VE_API_TOKEN"):
        ProductSmokeConfig.from_env({"NOVA_VE_API_BASE": "https://nova.example.com"})
    config = ProductSmokeConfig.from_env({
        "NOVA_VE_API_BASE": "https://nova.example.com",
        "NOVA_VE_API_TOKEN": "sekrit",
        "NOVA_VE_CLUSTER_HOSTS": "1",
    })
    assert config.base_url == "https://nova.example.com/"
    assert config.expected_hosts == 1
    assert config.verify_tls is True
    assert config.node_image == DEFAULT_NODE_IMAGE


@pytest.mark.parametrize(
    "base",
    [
        "127.0.0.1:8000",  # no scheme
        "ftp://nova.example.com",  # wrong scheme
        "http://user:pass@nova.example.com",  # credentials in the URL
        "http://",  # no host
        "https://nova.example.com/open?token=1",  # query string
    ],
)
def test_config_rejects_unsafe_base_urls(base):
    with pytest.raises(ProductSmokeError):
        ProductSmokeConfig.from_env({
            "NOVA_VE_API_BASE": base,
            "NOVA_VE_API_TOKEN": "sekrit",
        })


def test_config_validates_host_count_and_node():
    with pytest.raises(ProductSmokeError, match="NOVA_VE_CLUSTER_HOSTS"):
        ProductSmokeConfig.from_env({
            "NOVA_VE_API_BASE": "http://127.0.0.1:8000",
            "NOVA_VE_API_TOKEN": "t",
            "NOVA_VE_CLUSTER_HOSTS": "4",
        })
    with pytest.raises(ProductSmokeError, match="NOVA_VE_CLUSTER_HOSTS"):
        ProductSmokeConfig.from_env({
            "NOVA_VE_API_BASE": "http://127.0.0.1:8000",
            "NOVA_VE_API_TOKEN": "t",
            "NOVA_VE_CLUSTER_HOSTS": "three",
        })
    with pytest.raises(ProductSmokeError, match="NOVA_VE_CLUSTER_NODE_TYPE"):
        ProductSmokeConfig.from_env({
            "NOVA_VE_API_BASE": "http://127.0.0.1:8000",
            "NOVA_VE_API_TOKEN": "t",
            "NOVA_VE_CLUSTER_NODE_TYPE": "vpcs",
        })


def test_failure_messages_redact_secrets():
    config = ProductSmokeConfig.from_env({
        "NOVA_VE_API_BASE": "http://127.0.0.1:8000",
        "NOVA_VE_API_USERNAME": "admin",
        "NOVA_VE_API_PASSWORD": "hunter-2",
    })
    client = ApiClient(config)
    request = httpx.Request("POST", "http://127.0.0.1:8000/api/labs/")
    response = httpx.Response(401, request=request, json={"password": "hunter-2"})
    message = client._failure("POST", "api/labs/", response)
    assert "hunter-2" not in message
    assert "***" in message
    client.close()


def test_not_found_is_proven_only_by_the_two_shipped_answers():
    """Only a plain HTTP 404 or the legacy fail/404 envelope means deleted.

    The app answers a missing lab on the lab GET and DELETE routes with
    HTTP 200 carrying ``{"status": "fail", "code": 404}``. That envelope and
    a real 404 are the only accepted proofs; a success envelope — a lab
    that still loads — must never read as gone, nor may any other status or
    code (authorisation, validation, transport).
    """
    request = httpx.Request("GET", "http://127.0.0.1:8000/api/labs/zz-436-product-smoke-run001.json")

    def answer(status: int, body: Any) -> httpx.Response:
        if isinstance(body, dict):
            return httpx.Response(status, request=request, json=body)
        return httpx.Response(status, request=request, text=str(body))

    missing = {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
    legacy = answer(200, missing)  # the shipped legacy answer
    plain = answer(404, missing)
    assert _lab_gone(legacy, _parse_body(legacy))
    assert _lab_gone(plain, _parse_body(plain))

    loaded = answer(200, {"code": 200, "status": "success", "message": "Lab has been loaded (60020)."})
    denied = answer(200, {"code": 403, "status": "fail", "message": "Access denied."})
    invalid = answer(200, {"code": 400, "status": "fail", "message": "Invalid or absent lab path."})
    garbled = answer(200, "not json")
    unavailable = answer(503, missing)  # a failure to ask is not an absence
    for response in [loaded, denied, invalid, garbled, unavailable]:
        assert not _lab_gone(response, _parse_body(response)), response.text

    assert _jsend_success(loaded, _parse_body(loaded))
    for response in [legacy, plain, denied, unavailable]:
        assert not _jsend_success(response, _parse_body(response))


def test_node_fixture_shape_keeps_a_generic_image_running():
    """The Docker fixture carries the documented long-running command."""
    config = ProductSmokeConfig.from_env({
        "NOVA_VE_API_BASE": "http://127.0.0.1:8000",
        "NOVA_VE_API_TOKEN": "t",
    })
    pinned = _node_create_body("zz436-smoke-pinned", "host-b", config)
    assert pinned["type"] == DEFAULT_NODE_TYPE
    assert pinned["image"] == DEFAULT_NODE_IMAGE
    assert pinned["extras"]["command"] == DOCKER_NODE_COMMAND
    assert pinned["placement_host_id"] == "host-b"
    auto = _node_create_body("zz436-smoke-auto", None, config)
    assert "placement_host_id" in auto and auto["placement_host_id"] is None, (
        "an explicit null means automatic placement and must be sent distinctly"
    )
    qemu = ProductSmokeConfig.from_env({
        "NOVA_VE_API_BASE": "http://127.0.0.1:8000",
        "NOVA_VE_API_TOKEN": "t",
        "NOVA_VE_CLUSTER_NODE_TYPE": "qemu",
    })
    assert "extras" not in _node_create_body("zz436-smoke-pinned", "host-b", qemu), (
        "the container command override is a Docker-only field"
    )
