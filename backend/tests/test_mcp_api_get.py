# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""``api_get``: which REST reads the assistant may make, and what it sees (#560)."""

import json
import time
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError
from starlette.requests import Request

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models.lab import LabMeta
from app.services import api_tokens, mcp_tools
from app.services.mcp_api_get import ApiGet, credential_like, is_denied, redact, route_template, run_api_get
from app.services.node_runtime_service import NodeRuntimeService
from tests.api_token_fakes import BASE_TIME, AsyncFacade, account, seed, token_engine, user_row, write_lab

LAB = "/api/labs/lanes/alpha/lab.json"
NODE = f"{LAB}/nodes/1"

ALLOWED = [
    LAB,
    f"{LAB}/topology",
    f"{LAB}/nodes",
    NODE,
    f"{NODE}/interfaces",
    f"{LAB}/links",
    "/api/list/templates/qemu",
    f"{LAB}/recordings",
    f"{LAB}/recordings/r1/content",
    f"{LAB}/snippets/runs/run1",
    f"{NODE}/logs",
    f"{NODE}/console/headless",
    f"{NODE}/nvram-recovery-points/20260101T000000Z.tar",  # safe versioned download (#796)
    "/api/cluster/status",
]

DENIED = [
    f"{NODE}/console/screen",  # console text: the dedicated tool only
    f"{NODE}/console/profile",
    f"{LAB}/snippet-catalog",  # manual lab picker
    f"{NODE}/console-login",
    "/api/account/api-tokens/connection",  # account
    "/api/account/api-tokens",  # account, session-only
    "/api/auth/me",  # identity
    "/api/users/",  # user administration
    "/api/users/bob",
    "/api/system/settings",  # host settings
    "/api/system/iourc",
    "/api/system/logs",  # logs, all of them
    "/api/system/logs/activity",
    "/api/system/logs/tail",
    "/api/labs/_/wipe-approvals",  # approval queues
    "/api/labs/_/delete-approvals",
    "/api/labs/_/console-approvals",
    "/api/labs/_/startup-config-approvals",
    "/api/folders/_/delete-approvals",
    "/api/labs/_/config-restore-approvals",
    "/api/library/snippets/export",  # exports
    "/api/library/snippets/7/export",
    "/api/library/snippets/files/a.yaml/export",
    f"{LAB}/recordings/r1/cast",  # binary and non-JSON downloads
    f"{LAB}/recordings/r1/log",
    "/api/list/icons/router.png",
    f"{LAB}/snippets/runs/run1/files/cap1",
    f"{LAB}/snippets/runs/run1/files/cap1/content",
    f"{NODE}/iol-snapshot",
    f"{NODE}/config-snapshot",  # NVRAM snapshot archive: no assistant tooling (#695)
    f"{LAB}/bundle",  # lab bundle archive: no assistant tooling (#696)
    f"{NODE}/config-backups",  # config backup listing: no assistant tooling (#428)
    f"{NODE}/config-backups/20260101T000000Z-stopped.tar",  # secret-bearing config archive
    f"{NODE}/config-backups/diff",  # config diff text: no assistant tooling (#767)
    f"{NODE}/console",  # session launchers
    f"{NODE}/telnet",
    f"{NODE}/rdp",
    f"{NODE}/html5",
    f"{NODE}/external-console",
    f"{NODE}/qemu-preview",
    f"{NODE}/interfaces/0/live_mac",  # a read that publishes a runtime event to the lab's viewers
    f"{NODE}/start",  # state-changing GETs
    f"{NODE}/stop",
    f"{NODE}/wipe",
    "/api/nope",  # unknown
    "/api/health",  # a GET no token may call
    "/api/lab-assistant/status",
]


def req(application):
    return Request({"type": "http", "app": application})


@pytest.fixture
def rest(monkeypatch):
    """Record what reaches the REST layer and answer a JSON envelope."""
    calls = []

    async def fake(request, credential, method, path, *, params=None, **_):
        calls.append((credential, method, path, params))
        return {"code": 200, "status": "success", "data": {"seen": path}}

    monkeypatch.setattr(mcp_tools, "_rest", fake)
    return calls


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/apix/labs",
        "api/labs",
        "/api/labs/../account/api-tokens",
        "/api/labs/./x.json",
        "/api/labs//x.json",
        "/api/labs/%2e%2e/account",
        "/api/labs/x.json?fields=all",
        "/api/labs/x.json#frag",
        "/api/labs/a\\b",
        "/api/labs/a\nb",
        "/api/" + "a" * 512,
    ],
)
def test_a_path_that_is_not_plain_is_refused(path):
    with pytest.raises(ValidationError):
        ApiGet(path=path)


@pytest.mark.parametrize(
    "query",
    [
        {f"k{i}": "v" for i in range(21)},
        {"": "v"},
        {"bad key": "v"},
        {"k" * 65: "v"},
        {"k": "v" * 513},
        {"k": "a\x00b"},
    ],
)
def test_an_unbounded_query_is_refused(query):
    with pytest.raises(ValidationError):
        ApiGet(path=LAB, query=query)


def test_unknown_arguments_are_refused():
    with pytest.raises(ValidationError):
        ApiGet(path=LAB, method="DELETE")


# ---------------------------------------------------------------------------
# Allow and deny
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ALLOWED)
async def test_an_allowed_read_reaches_the_api_with_the_callers_credential(path, rest):
    result = await run_api_get(req(app), None, "nova_pat_cred", ApiGet(path=path, query={"node_id": "1"}))

    assert result == {"path": path, "data": {"seen": path}}
    assert rest == [("nova_pat_cred", "GET", path, {"node_id": "1"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", DENIED)
async def test_a_denied_read_never_reaches_the_api(path, rest):
    with pytest.raises(mcp_tools.ToolError) as refused:
        await run_api_get(req(app), None, "nova_pat_cred", ApiGet(path=path))

    assert (refused.value.code, refused.value.reason) == (403, "route_not_permitted")
    assert rest == []


def test_every_assistant_readable_route_is_a_token_readable_get():
    """The deny list only narrows the token table; it never widens it."""
    templates = {route_template(app, path) for path in ALLOWED}
    assert all(("GET", template) in api_tokens.REST_PAT_ROUTES for template in templates)
    assert not any(is_denied(template) for template in templates)


def test_the_state_changing_gets_include_every_node_lifecycle_route():
    node = "/api/labs/{lab_path:path}/nodes/{node_id}"
    assert {("GET", f"{node}/{action}") for action in ("start", "stop", "wipe")} <= api_tokens.STATE_CHANGING_GET_ROUTES
    assert api_tokens.STATE_CHANGING_GET_ROUTES <= set(api_tokens.REST_PAT_ROUTES)


@pytest.mark.asyncio
@pytest.mark.parametrize("template", sorted(t for _, t in api_tokens.STATE_CHANGING_GET_ROUTES))
async def test_every_state_changing_get_is_refused(template, rest):
    path = template.replace("{lab_path:path}", "lanes/alpha/lab.json").replace("{node_id}", "1")
    assert route_template(app, path) == template

    with pytest.raises(mcp_tools.ToolError) as refused:
        await run_api_get(req(app), None, "nova_pat_cred", ApiGet(path=path))

    assert (refused.value.code, refused.value.reason) == (403, "route_not_permitted")
    assert rest == []


# Every route template ``api_get`` can read today. A GET added to
# ``REST_PAT_ROUTES`` fails this test until someone decides whether the
# assistant may read it: add it here, or deny it in ``mcp_api_get``.
_L = "/api/labs/{lab_path:path}"
_N = f"{_L}/nodes/{{node_id}}"
READABLE_TEMPLATES = {
    "/api/cluster/hosts",
    "/api/cluster/hosts/{host_id}",
    "/api/cluster/placement",
    "/api/cluster/status",
    "/api/docker/images",
    "/api/dynamips/images",
    "/api/folders/",
    "/api/folders/{folder_path:path}",
    "/api/folders/_/{folder_path:path}/delete-approvals/{approval_id}",
    _L,
    f"{_L}/annotations",
    f"{_L}/auto-layout",
    f"{_L}/delete-approvals/{{approval_id}}",
    f"{_L}/links",
    f"{_L}/links/{{link_id}}/runtime",
    f"{_L}/network-runtime",
    f"{_L}/networks",
    f"{_L}/networks/{{network_id}}/info",
    f"{_L}/node-catalog",
    f"{_L}/nodes",
    f"{_L}/nodes/wipe/approvals/{{approval_id}}",
    _N,
    f"{_N}/console/headless",
    f"{_N}/console/headless/config/approvals/{{approval_id}}",
    f"{_N}/config-backups/{{backup_name}}/restore/approvals/{{approval_id}}",
    f"{_N}/disks",
    f"{_N}/interfaces",
    f"{_N}/interfaces/v2",
    f"{_N}/logs",
    f"{_N}/nvram-recovery-points",
    f"{_N}/nvram-recovery-points/{{point_name}}",
    f"{_N}/recording",
    f"{_N}/snippets",
    f"{_N}/startup-config",
    f"{_N}/startup-config/approvals/{{approval_id}}",
    f"{_N}/startup-config/reads/{{run_id}}",
    f"{_L}/operations",
    f"{_L}/operations/{{operation_id}}",
    f"{_L}/recordings",
    f"{_L}/recordings/{{recording_id}}/content",
    f"{_L}/snippets/runs",
    f"{_L}/snippets/runs/{{run_id}}",
    f"{_L}/topology",
    "/api/library/icons",
    "/api/library/images",
    "/api/library/snippets",
    "/api/library/snippets/{snippet_id}",
    "/api/library/templates",
    "/api/list/images/{template_type}/{template_key}",
    "/api/list/templates/{template_type}",
    "/api/manage/labs",
    "/api/manage/nodes",
    "/api/poll",
    "/api/status",
    "/api/system/bridge-clouds",
    "/api/system/clouds",
    "/api/system/qemu-versions",
    "/api/system/shared-networks",
}


def test_the_assistant_readable_routes_are_pinned():
    readable = {
        template for method, template in api_tokens.REST_PAT_ROUTES if method == "GET" and not is_denied(template)
    }
    assert readable == READABLE_TEMPLATES
    assert len(READABLE_TEMPLATES) == 58


def test_the_nvram_recovery_download_is_an_assistant_read():
    """#796 task 10: the versioned-point download is a safe read the
    assistant may issue, exactly like the recovery-point list."""
    template = "/api/labs/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/{point_name}"

    assert ("GET", template) in api_tokens.REST_PAT_ROUTES
    assert template in READABLE_TEMPLATES
    assert not is_denied(template)


def test_the_config_restore_apply_is_not_an_assistant_read():
    """#767 task 12b: applying an approved restore is the requesting token's
    POST. The assistant's ``api_get`` is GET-only, so the apply route adds no
    readable template and never appears in the assistant's window."""
    template = (
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/apply-restore"
    )

    assert ("GET", template) not in api_tokens.REST_PAT_ROUTES
    assert template not in READABLE_TEMPLATES


@pytest.mark.asyncio
async def test_a_streaming_read_is_refused(rest):
    with pytest.raises(mcp_tools.ToolError) as refused:
        await run_api_get(req(app), None, "nova_pat_cred", ApiGet(path=f"{NODE}/logs", query={"follow": "true"}))

    assert (refused.value.code, refused.value.reason) == (403, "route_not_permitted")
    assert rest == []


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def test_credential_like_keys_are_redacted_at_any_depth():
    data = {
        "name": "r1",
        "password": "p",
        "Enable_Secret": "e",
        "nested": [{"snmp_community": "c", "keep": 1}, {"ipsec": {"psk": "k", "peer": "1.2.3.4"}}],
        "API-Key": "a",
        "private_key": "-----BEGIN",
        "tokens": ["t"],
        "credentials": {"user": "u"},
    }

    assert redact(data) == {
        "name": "r1",
        "password": "[redacted]",
        "Enable_Secret": "[redacted]",
        "nested": [{"snmp_community": "[redacted]", "keep": 1}, {"ipsec": {"psk": "[redacted]", "peer": "1.2.3.4"}}],
        "API-Key": "[redacted]",
        "private_key": "[redacted]",
        "tokens": "[redacted]",
        "credentials": "[redacted]",
    }


@pytest.mark.parametrize(
    "key",
    [
        "pre_shared_key", "preshared-key", "preSharedKey", "PreSharedKey", "pwd", "passwd", "password",
        "DB_PASSWORD", "auth_key", "authentication_key", "privkey", "private key", "privateKey", "ssh_key",
        "sshKey", "authorization", "Authorization", "cookie", "session_cookie", "secret", "client_secret",
        "token", "access_token", "api key", "APIKey", "apikey", "psk", "PSK", "community", "snmpCommunity",
        "credential", "credentials", "enable secret", "enable_secret",
        "enablepassword", "rootpassword", "ROOTPASSWORD", "privatekey", "presharedkey", "secretkey", "SECRETKEY",
        "authtoken", "AUTHTOKEN", "pass", "Pass", "enablesecret", "passphrase", "sharedpassword", "authkey",
    ],
)
def test_every_spelling_of_a_credential_is_redacted(key):
    assert credential_like(key)
    assert redact({key: "x", "hostname": "r1"}) == {key: "[redacted]", "hostname": "r1"}


@pytest.mark.parametrize(
    "key",
    ["passive", "bypass", "bypass_cache", "keyboard", "keyboard_layout", "key", "public_key", "hostname", "compass", "passive_mode", "passiveMode", "bypasscache", "publickey", "keyboardlayout"],
)
def test_a_word_that_merely_contains_a_secret_word_is_kept(key):
    assert not credential_like(key)
    assert redact({key: "x"}) == {key: "x"}


@pytest.mark.parametrize("name", ["ROOTPASSWORD", "enablepassword", "AUTHTOKEN", "privatekey", "pass"])
def test_the_value_of_a_pair_named_by_a_single_token_compound_is_redacted(name):
    data = {"env": [{"key": name, "value": "x"}, {"key": "PASSIVE", "value": "yes"}]}

    assert redact(data) == {"env": [{"key": name, "value": "[redacted]"}, {"key": "PASSIVE", "value": "yes"}]}


@pytest.mark.parametrize("field", ["key", "name", "field"])
def test_the_value_of_a_pair_that_names_a_credential_is_redacted(field):
    data = {"env": [{field: "DB_PASSWORD", "value": "x"}, {field: "DB_HOST", "value": "db"}]}

    assert redact(data) == {
        "env": [{field: "DB_PASSWORD", "value": "[redacted]"}, {field: "DB_HOST", "value": "db"}]
    }


@pytest.fixture
def stub_app():
    """Token-readable templates served without authentication."""
    stub = FastAPI()

    @stub.get("/api/labs/{lab_path:path}/nodes/{node_id}")
    async def node(lab_path: str, node_id: int):
        return {"code": 200, "status": "success",
                "data": {"id": node_id, "config": {"password": "hunter2", "hostname": "r1"}}}

    @stub.get("/api/labs/{lab_path:path}/nodes/{node_id}/logs")
    async def logs(lab_path: str, node_id: int):
        return PlainTextResponse("raw console bytes")

    @stub.get("/api/labs/{lab_path:path}/links")
    async def links(lab_path: str):
        return [1, 2, 3]

    return stub


@pytest.mark.asyncio
async def test_the_result_is_the_redacted_data_of_the_envelope(stub_app):
    result = await run_api_get(req(stub_app), None, "nova_pat_cred", ApiGet(path=NODE))

    assert result == {"path": NODE, "data": {"id": 1, "config": {"password": "[redacted]", "hostname": "r1"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [f"{NODE}/logs", f"{LAB}/links"])
async def test_only_a_json_object_is_accepted(stub_app, path):
    with pytest.raises(mcp_tools.ToolError) as refused:
        await run_api_get(req(stub_app), None, "nova_pat_cred", ApiGet(path=path))

    assert (refused.value.code, refused.value.reason) == (415, "unsupported_content")


# ---------------------------------------------------------------------------
# The caller's credential decides, end to end
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = SimpleNamespace(now=BASE_TIME)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    return clock


@pytest.fixture(autouse=True)
def _isolated_grants():
    api_tokens._grants.clear()
    api_tokens._grant_ids_by_digest.clear()
    yield
    api_tokens._grants.clear()
    api_tokens._grant_ids_by_digest.clear()


@pytest_asyncio.fixture
async def live(tmp_path, monkeypatch):
    """The real application over a labs tree and a token database."""
    settings = get_settings()
    for field, folder in (("LABS_DIR", "labs"), ("TMP_DIR", "tmp"), ("BASE_DATA_DIR", "data")):
        (tmp_path / folder).mkdir()
        monkeypatch.setattr(settings, field, tmp_path / folder)
    registered = []
    for folder, owner in (("alpha", "alice"), ("beta", "bob")):
        filename = f"lanes/{folder}/lab.json"
        path = write_lab(settings.LABS_DIR, filename)
        lab_id = uuid.uuid5(uuid.NAMESPACE_URL, filename)
        data = json.loads(path.read_text())
        data["id"] = str(lab_id)
        path.write_text(json.dumps(data))
        registered.append(LabMeta(id=lab_id, owner=owner, filename=filename, path="/" + filename, name=folder))

    monkeypatch.setattr(NodeRuntimeService, "enrich_node", lambda self, lab_id, node_id, node: dict(node))
    engine = token_engine(tmp_path / "api_get.db")
    seed(engine, user_row("alice"), user_row("bob"))
    seed(engine, *registered)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: AsyncFacade(engine))
    yield
    engine.dispose()


def grant(scopes=("labs:read",), lab_prefix=None):
    return api_tokens.issue_assistant_grant(account("alice"), scopes=scopes, lab_prefix=lab_prefix, ttl_seconds=300)


@pytest.mark.asyncio
async def test_a_grant_reads_a_lab_through_api_get(live):
    issued = grant()

    result = await run_api_get(req(app), issued.principal, issued.raw, ApiGet(path=f"{LAB}/nodes"))

    assert result["path"] == f"{LAB}/nodes"
    assert result["data"]["1"]["name"] == "n1"


@pytest.mark.asyncio
async def test_the_credentials_scope_still_applies(live):
    issued = grant()

    with pytest.raises(mcp_tools.ToolError) as refused:
        await run_api_get(req(app), issued.principal, issued.raw, ApiGet(path=f"{LAB}/recordings"))

    assert (refused.value.code, refused.value.reason) == (403, "insufficient_scope")


@pytest.mark.asyncio
async def test_the_credentials_folder_restriction_still_applies(live):
    issued = grant(lab_prefix="lanes/beta")

    with pytest.raises(mcp_tools.ToolError) as refused:
        await run_api_get(req(app), issued.principal, issued.raw, ApiGet(path=LAB))

    assert (refused.value.code, refused.value.reason) == (403, "lab_prefix_restricted")
