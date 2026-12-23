# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#782: the folder, sharing, rename and ownership tools, and who owns what.

Each tool runs as a real personal access token against the real application,
routes, locks and ownership rows over SQLite; only the host teardown of a
deletion and the audit trail are replaced.
"""

import json
import os
import uuid
from types import SimpleNamespace

import psutil
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models.lab import LabMeta
from app.models.user import User
from app.routers import folder_approvals
from app.services import api_tokens, lab_service, mcp_tools
from app.services.node_runtime_service import NodeRuntimeService
from tests.api_token_fakes import (
    BASE_TIME,
    AsyncFacade,
    account,
    rows,
    seed,
    session_cookies,
    token_engine,
    touch,
    with_session,
    write_lab,
)

pytestmark = pytest.mark.asyncio

#: name: (scope, readonly, idempotent, destructive)
TOOLS = {
    "list_folders": ("labs:read", True, True, False),
    "list_shared_labs": ("labs:read", True, True, False),
    "create_folder": ("labs:write", False, False, False),
    "rename_folder": ("labs:write", False, False, True),
    "request_folder_deletion": ("labs:write", False, False, False),
    "get_folder_deletion_approval": ("labs:write", True, True, False),
    "delete_folder": ("labs:write", False, True, True),
    "rename_lab": ("labs:write", False, False, True),
    "share_lab": ("labs:write", False, False, True),
    "unshare_lab": ("labs:write", False, False, True),
    "transfer_lab_owner": ("labs:write", False, False, True),
    "transfer_folder_owner": ("labs:write", False, False, True),
}
PREFIX_REFUSAL = "This token is restricted to one folder or lab and cannot list or change collections."


class Db(AsyncFacade):
    identity_map = property(lambda self: self._session.identity_map)

    def expire(self, row):
        self._session.expire(row)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    # ``with_session`` expires at a fixed time in the tests' own era.
    monkeypatch.setattr("time.time", lambda: BASE_TIME)


@pytest.fixture
def engine(tmp_path):
    engine = token_engine(tmp_path / "mcp.db")
    seed(
        engine,
        with_session("root", "admin"),
        with_session("alice", "user", folder="alice"),
        with_session("bob", "user", folder="/teams/bob"),
        with_session("carol", "user"),
    )
    api_tokens._issuance_window.reset()
    folder_approvals.approvals().clear()
    yield engine
    folder_approvals.approvals().clear()
    engine.dispose()


@pytest.fixture
def labs_dir(tmp_path, monkeypatch):
    settings = get_settings()
    for field, folder in (
        ("LABS_DIR", "labs"), ("IMAGES_DIR", "images"), ("TMP_DIR", "tmp"),
        ("TEMPLATES_DIR", "templates"), ("USER_TEMPLATES_DIR", "user-templates"), ("BASE_DATA_DIR", "data"),
    ):
        path = tmp_path / folder
        path.mkdir(exist_ok=True)
        monkeypatch.setattr(settings, field, path)
    NodeRuntimeService.reset_registry()
    yield settings.LABS_DIR
    NodeRuntimeService.reset_registry()


@pytest.fixture
def host(monkeypatch):
    """The host teardown of a deletion, and a failure for it to raise."""
    state = SimpleNamespace(failure=None)

    def stop_nodes(_data, _filename):
        if state.failure:
            raise state.failure

    monkeypatch.setattr(lab_service, "_cleanup_lab_node_runtime", stop_nodes)
    monkeypatch.setattr(lab_service, "_cleanup_lab_network_runtime", lambda *_: None)
    return state


@pytest.fixture(autouse=True)
def _wired(engine, labs_dir, monkeypatch):
    async def record(_action, **_fields):
        return None

    monkeypatch.setattr("app.services.audit_service.record", record)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: Db(engine))
    monkeypatch.setattr(mcp_tools, "async_session_maker", lambda: Db(engine))


@pytest_asyncio.fixture
async def http():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


@pytest.fixture
def lab(engine, labs_dir):
    def make(relative, owner="alice", *, registered=True):
        path = write_lab(labs_dir, relative, "Lab")
        document = json.loads(path.read_text())
        ident = uuid.uuid5(uuid.NAMESPACE_URL, relative)
        document["id"] = str(ident)
        path.write_text(json.dumps(document))
        if registered:
            seed(engine, LabMeta(id=ident, owner=owner, filename=relative, path=f"/{relative}", name="Lab"))
        return str(ident)

    return make


async def mint(engine, username="alice", role="user", scopes=("labs:read", "labs:write"), lab_prefix=None):
    _, raw = await api_tokens.issue_token(
        AsyncFacade(engine), account(username, role), name=f"t-{uuid.uuid4().hex[:8]}",
        scopes=list(scopes), expires_in_days=30, lab_prefix=lab_prefix,
    )
    return raw


async def admin_token(engine, *extra):
    return await mint(engine, "root", "admin", ("labs:read", "labs:write", *extra))


async def call(engine, raw, tool, /, **args):
    """``(refused, payload)`` of one tool call made with the token."""
    principal = await api_tokens.authenticate_pat(Db(engine), raw)
    result = await mcp_tools.call_tool(Request({"type": "http", "app": app}), principal, raw, tool, args)
    return result.get("isError", False), json.loads(result["content"][0]["text"])


async def ok(engine, raw, tool, /, **args):
    refused, payload = await call(engine, raw, tool, **args)
    assert not refused, payload
    return payload


async def refusal(engine, raw, tool, /, **args) -> tuple[int, str]:
    refused, payload = await call(engine, raw, tool, **args)
    assert refused, payload
    return payload["code"], payload["message"]


def registry(engine) -> dict[str, str]:
    return {row.filename: row.owner for row in rows(engine, LabMeta)}


def tree(labs_dir) -> list[str]:
    return sorted(
        path.relative_to(labs_dir).as_posix() for path in labs_dir.rglob("*")
        if not path.name.endswith(".lock") and not path.name.startswith(".")
    )


def live(lab_id):
    NodeRuntimeService()._persist_runtime({
        "lab_id": lab_id, "node_id": 1, "kind": "qemu",
        "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(),
    })


# -- the registry --------------------------------------------------------------


async def test_the_folder_and_ownership_tools_carry_their_scope_and_hints():
    for name, expected in TOOLS.items():
        tool = mcp_tools.TOOLS[name]
        assert (tool.scope, tool.readonly, tool.idempotent, tool.destructive) == expected, name
    readable = {tool["name"] for tool in mcp_tools.list_tools(SimpleNamespace(scopes={"labs:read"}))}
    assert set(TOOLS) & readable == {"list_folders", "list_shared_labs"}
    described = mcp_tools.TOOLS["transfer_lab_owner"].description
    assert "any lab under Shared/, needs an admin account" in described
    assert "including one under Shared/, needs an admin account" in mcp_tools.TOOLS["transfer_folder_owner"].description
    for name in ("create_folder", "rename_folder"):
        assert "always means the top-level Shared folder" in mcp_tools.TOOLS[name].description, name
    assert "Every node must be stopped" in mcp_tools.TOOLS["move_lab"].description


async def test_whoami_is_unchanged_for_an_admin(engine):
    raw = await admin_token(engine, "admin")

    identity = await ok(engine, raw, "whoami")

    assert set(identity.pop("quota")) == {"cpu", "ram_mb"}
    assert identity == {
        "username": "root", "role": "admin", "scopes": ["admin", "labs:read", "labs:write"], "lab_prefix": None,
    }


async def test_whoami_names_admin_only_for_an_administrator_granted_it(engine):
    user = await mint(engine)
    ungranted = await admin_token(engine)
    demoted = await admin_token(engine, "admin")

    for raw in (user, ungranted):
        assert "admin" not in (await ok(engine, raw, "whoami"))["scopes"]
    touch(engine, User, "root", role="editor")
    assert "admin" not in (await ok(engine, demoted, "whoami"))["scopes"]


# -- owners --------------------------------------------------------------------


async def test_list_labs_and_get_lab_report_the_registered_owner(engine, lab, labs_dir):
    lab("alice/mine.json")
    lab("Shared/theirs.json", "bob")
    lab("Shared/loose.json", registered=False)
    everyone = {"/Shared/theirs.json": "bob", "/Shared/loose.json": None, "/alice/mine.json": "alice"}

    for raw in (await mint(engine), await admin_token(engine)):
        listed = (await ok(engine, raw, "list_labs"))["labs"]
        assert {entry["path"]: entry["owner"] for entry in listed} == everyone
        for path, owner in everyone.items():
            assert (await ok(engine, raw, "get_lab", lab=path.lstrip("/")))["owner"] == owner

    one = await mint(engine, lab_prefix="alice/mine.json")
    assert (await ok(engine, one, "list_labs"))["labs"] == [
        {"path": "/alice/mine.json", "name": "Lab", "owner": "alice"},
    ]


async def test_folders_and_shared_labs_are_listed_with_owners_and_run_state(engine, lab, labs_dir):
    mine = lab("alice/class/mine.json")
    lab("alice/second.json")
    lab("Shared/sample.json", "bob")
    lab("teams/bob/private.json", "bob")
    lab("Shared/course/deep/nested.json", "bob")
    live(mine)
    raw = await mint(engine)

    tree_listing = await ok(engine, raw, "list_folders")
    inside = await ok(engine, raw, "list_folders", path="alice")
    shared = await ok(engine, raw, "list_shared_labs")

    assert {(item["path"], item["owner"]) for item in tree_listing["labs"]} == {
        ("/alice/class/mine.json", "alice"), ("/alice/second.json", "alice"), ("/Shared/sample.json", "bob"),
        ("/Shared/course/deep/nested.json", "bob"),
    }
    assert inside == {
        "folders": [{"name": "class", "path": "/alice/class", "owner": "alice"}],
        "labs": [{"file": "second.json", "path": "/alice/second.json", "owner": "alice", "nodes_running": 0}],
        "next_offset": None,
    }
    running = {item["path"]: item["nodes_running"] for item in tree_listing["labs"]}
    assert running["/alice/class/mine.json"] == 1
    assert {(item["path"], item["owner"]) for item in shared["labs"]} == {
        ("/Shared/sample.json", "bob"), ("/Shared/course/deep/nested.json", "bob"),
    }
    first = await ok(engine, raw, "list_folders", limit=1)
    assert (len(first["folders"]), len(first["labs"]), first["next_offset"]) == (1, 1, 1)
    last = await ok(engine, raw, "list_folders", offset=first["next_offset"], limit=100)
    assert last["next_offset"] is None
    assert len(last["labs"]) == len(tree_listing["labs"]) - 1
    assert (await refusal(engine, raw, "list_folders", path="teams/bob"))[0] == 403
    assert (await refusal(engine, raw, "list_folders", path="alice/../teams"))[0] == 422


# -- folders, sharing and renaming ---------------------------------------------


async def test_a_folder_is_created_and_renamed_with_its_labs(engine, lab, labs_dir):
    raw = await mint(engine)

    assert await ok(engine, raw, "create_folder", name="draft") == {"path": "/alice/draft"}
    lab("alice/draft/one.json")
    renamed = await ok(engine, raw, "rename_folder", path="/alice/draft", new_path="course ?1")

    assert renamed == {"old_path": "/alice/draft", "new_path": "/alice/course ?1"}
    assert registry(engine) == {"alice/course ?1/one.json": "alice"}
    listed = await ok(engine, raw, "list_folders", path="alice/course ?1")
    assert [item["path"] for item in listed["labs"]] == ["/alice/course ?1/one.json"]


async def test_a_path_in_a_body_is_refused_as_given_not_rewritten_into_the_account_folder(engine, lab, labs_dir):
    ident = lab("Shared/one.json")
    lab("alice/kept/two.json")
    (labs_dir / "bob").mkdir()
    raw = await mint(engine)
    before = tree(labs_dir)

    refusals = [
        await refusal(engine, raw, "create_folder", path="/bob", name="new"),
        await refusal(engine, raw, "rename_folder", path="alice/kept", new_path="/bob/kept"),
        await refusal(engine, raw, "unshare_lab", lab="Shared/one.json", expected_lab_id=ident, target_folder="bob"),
    ]

    assert [code for code, _ in refusals] == [403, 403, 403]
    assert tree(labs_dir) == before


async def test_a_lab_is_shared_and_taken_back_by_its_owner_only(engine, lab, labs_dir):
    ident = lab("alice/one.json")
    raw, stranger = await mint(engine), await mint(engine, "carol")

    await ok(engine, raw, "share_lab", lab="alice/one.json", expected_lab_id=ident, subfolder="/course/")
    assert registry(engine) == {"Shared/course/one.json": "alice"}
    shared = {"lab": "Shared/course/one.json", "expected_lab_id": ident}

    assert (await refusal(engine, stranger, "unshare_lab", **shared))[0] == 403
    assert registry(engine) == {"Shared/course/one.json": "alice"}
    await ok(engine, raw, "unshare_lab", **shared)

    assert registry(engine) == {"alice/one.json": "alice"}
    assert (labs_dir / "alice/one.json").is_file()


async def test_unsharing_without_a_target_uses_the_registered_owners_folder(engine, lab, labs_dir):
    ident = lab("Shared/theirs.json", "bob")
    raw = await admin_token(engine)

    await ok(engine, raw, "unshare_lab", lab="Shared/theirs.json", expected_lab_id=ident)

    assert registry(engine) == {"teams/bob/theirs.json": "bob"}


async def test_what_cannot_be_shared_or_unshared(engine, lab, labs_dir):
    mine = lab("alice/one.json")
    loose = lab("Shared/loose.json", registered=False)
    shared = lab("Shared/mine.json")
    raw = await admin_token(engine)
    before = tree(labs_dir)

    for args, code in (
        ({"lab": "alice/one.json", "expected_lab_id": mine}, 409),
        ({"lab": "Shared/loose.json", "expected_lab_id": loose}, 422),
        ({"lab": "Shared/mine.json", "expected_lab_id": shared, "target_folder": "/Shared/elsewhere"}, 422),
        ({"lab": "Shared/mine.json", "expected_lab_id": shared, "target_folder": "./Shared"}, 422),
        ({"lab": "Shared/mine.json", "expected_lab_id": shared, "target_folder": "alice/../teams"}, 422),
        ({"lab": "Shared/mine.json", "expected_lab_id": "another-lab"}, 412),
    ):
        assert (await refusal(engine, raw, "unshare_lab", **args))[0] == code, args
    escape = {"lab": "alice/one.json", "expected_lab_id": mine, "subfolder": "../teams"}
    assert (await refusal(engine, raw, "share_lab", **escape))[0] == 422
    assert tree(labs_dir) == before


async def test_a_rename_changes_the_name_and_file_and_refuses_a_collision(engine, lab, labs_dir):
    ident = lab("alice/one.json")
    lab("alice/taken.json")
    raw = await mint(engine)
    target = {"lab": "alice/one.json", "expected_lab_id": ident}

    code, _ = await refusal(engine, raw, "rename_lab", **target, name="Taken", filename="taken")
    assert code == 409
    assert (await refusal(engine, raw, "rename_lab", **target, name="bad\nname"))[0] == 422
    done = await ok(engine, raw, "rename_lab", **target, name="Edge routing")

    assert done == {"path": "/alice/Edge-routing.json", "name": "Edge routing"}
    assert json.loads((labs_dir / "alice/Edge-routing.json").read_text())["meta"]["name"] == "Edge routing"


async def test_a_running_lab_refusal_reaches_the_client_with_the_node_names(engine, lab, labs_dir):
    ident = lab("alice/one.json")
    live(ident)
    raw = await mint(engine)
    target = {"lab": "alice/one.json", "expected_lab_id": ident}

    for name, extra in (
        ("share_lab", {}), ("rename_lab", {"name": "Other"}), ("transfer_lab_owner", {"owner": "bob"}),
    ):
        refused, payload = await call(engine, raw, name, **target, **extra)
        assert refused and (payload["code"], payload["reason"]) == (409, "lab_running"), name
        assert "n1" in payload["message"]
    assert registry(engine) == {"alice/one.json": "alice"}


async def test_a_running_lab_blocks_every_move_of_it(engine, lab, labs_dir):
    mine = lab("alice/class/one.json")
    shared = lab("Shared/two.json")
    live(mine)
    live(shared)
    (labs_dir / "alice/elsewhere").mkdir()
    raw = await mint(engine)
    before = tree(labs_dir)

    for name, args in (
        ("move_lab", {"lab": "alice/class/one.json", "expected_lab_id": mine, "target_folder": "alice/elsewhere"}),
        ("unshare_lab", {"lab": "Shared/two.json", "expected_lab_id": shared}),
        ("rename_folder", {"path": "alice/class", "new_path": "other"}),
        ("transfer_folder_owner", {"path": "alice/class", "owner": "bob"}),
    ):
        refused, payload = await call(engine, raw, name, **args)
        assert refused and (payload["code"], payload["reason"]) == (409, "lab_running"), (name, payload)
        assert "n1" in payload["message"]
    assert tree(labs_dir) == before


async def test_a_folder_refusal_from_the_route_reaches_the_client_as_a_tool_error(engine, lab, labs_dir):
    raw = await mint(engine)
    await ok(engine, raw, "create_folder", name="draft")

    assert (await refusal(engine, raw, "create_folder", name="draft"))[0] == 400
    assert (await refusal(engine, raw, "rename_folder", path="alice/missing", new_path="other"))[0] == 404


async def test_a_shared_lab_is_renamed_only_by_its_owner(engine, lab, labs_dir):
    ident = lab("Shared/one.json")
    stranger = await mint(engine, "carol")
    before = tree(labs_dir)

    code, _ = await refusal(
        engine, stranger, "rename_lab", lab="Shared/one.json", expected_lab_id=ident, name="Two",
    )

    assert code == 403 and tree(labs_dir) == before


# -- ownership -----------------------------------------------------------------


async def test_a_user_hands_over_only_their_own_labs_and_none_under_shared(engine, lab, labs_dir):
    mine = lab("alice/one.json")
    shared = lab("Shared/mine.json")
    theirs = lab("teams/bob/theirs.json", "bob")
    lab("Shared/course/a.json")
    raw = await mint(engine)

    code, message = await refusal(
        engine, raw, "transfer_lab_owner", lab="Shared/mine.json", expected_lab_id=shared, owner="bob",
    )
    assert (code, message) == (403, "An admin must transfer a lab under Shared/.")
    code, message = await refusal(engine, raw, "transfer_folder_owner", path="Shared/course", owner="bob")
    assert (code, message) == (403, "An admin must transfer a folder under Shared/.")
    foreign = {"lab": "teams/bob/theirs.json", "expected_lab_id": theirs, "owner": "alice"}
    assert (await refusal(engine, raw, "transfer_lab_owner", **foreign))[0] == 403
    assert (await refusal(engine, raw, "transfer_folder_owner", path="teams/bob", owner="alice"))[0] == 403

    done = await ok(engine, raw, "transfer_lab_owner", lab="alice/one.json", expected_lab_id=mine, owner="bob")

    assert done == {"path": "/teams/bob/one.json", "owner": "bob", "previous_owner": "alice"}
    assert registry(engine)["teams/bob/one.json"] == "bob"
    assert registry(engine)["Shared/mine.json"] == "alice"


async def test_a_user_hands_over_their_own_folder(engine, lab, labs_dir):
    lab("alice/course/one.json")
    raw = await mint(engine)

    done = await ok(engine, raw, "transfer_folder_owner", path="alice/course", owner="bob")

    assert done == {"old_path": "/alice/course", "new_path": "/teams/bob/course", "owner": "bob", "labs": 1}
    assert registry(engine) == {"teams/bob/course/one.json": "bob"}


async def test_an_admin_needs_the_admin_scope_to_hand_over_other_peoples_labs(engine, lab, labs_dir):
    one = lab("alice/one.json")
    lab("alice/course/two.json")
    shared = lab("Shared/mine.json")
    plain, scoped = await admin_token(engine), await admin_token(engine, "admin")
    target = {"lab": "alice/one.json", "expected_lab_id": one, "owner": "bob"}

    assert (await refusal(engine, plain, "transfer_lab_owner", **target))[0] == 403
    assert (await refusal(engine, plain, "transfer_folder_owner", path="alice/course", owner="bob"))[0] == 403
    lab_done = await ok(engine, scoped, "transfer_lab_owner", **target)
    folder_done = await ok(engine, scoped, "transfer_folder_owner", path="alice/course", owner="bob")
    await ok(engine, scoped, "transfer_lab_owner", lab="Shared/mine.json", expected_lab_id=shared, owner="bob")

    assert lab_done["path"] == "/teams/bob/one.json"
    assert folder_done == {
        "old_path": "/alice/course", "new_path": "/teams/bob/course", "owner": "bob", "labs": 1,
    }
    assert registry(engine) == {
        "teams/bob/one.json": "bob", "teams/bob/course/two.json": "bob", "Shared/mine.json": "bob",
    }


async def test_a_folder_restricted_token_is_refused_the_collection_tools(engine, lab, labs_dir):
    ident = lab("alice/class/one.json")
    raw = await mint(engine, lab_prefix="alice/class")
    target = {"lab": "alice/class/one.json", "expected_lab_id": ident}

    for name, args in (
        ("list_folders", {}),
        ("list_shared_labs", {}),
        ("create_folder", {"path": "alice/class", "name": "sub"}),
        ("rename_folder", {"path": "alice/class", "new_path": "other"}),
        ("request_folder_deletion", {"path": "alice/class"}),
        ("get_folder_deletion_approval", {"path": "alice/class", "approval_id": "a"}),
        ("delete_folder", {"path": "alice/class", "approval_id": "a"}),
        ("transfer_lab_owner", {**target, "owner": "bob"}),
        ("transfer_folder_owner", {"path": "alice/class", "owner": "bob"}),
    ):
        assert await refusal(engine, raw, name, **args) == (403, PREFIX_REFUSAL), name
    assert await refusal(engine, raw, "share_lab", **target) == (403, "This token is restricted to alice/class.")
    assert registry(engine) == {"alice/class/one.json": "alice"}

    renamed = await ok(engine, raw, "rename_lab", **target, name="Two")
    assert renamed["path"] == "/alice/class/Two.json"


# -- approved folder deletion --------------------------------------------------


async def decide(http, approval_id, user="alice"):
    http.cookies.clear()
    for name, value in session_cookies(user).items():
        http.cookies.set(name, value)
    response = await http.post(f"/api/folders/_/delete-approvals/{approval_id}/decision", json={"approve": True})
    assert response.status_code == 200, response.text


async def test_a_folder_is_deleted_only_after_the_user_approves(engine, lab, labs_dir, host, http):
    lab("alice/old class/one.json")
    raw = await mint(engine)
    folder = {"path": "alice/old class"}

    asked = await ok(engine, raw, "request_folder_deletion", **folder)
    target = {**folder, "approval_id": asked["id"]}
    early, payload = await call(engine, raw, "delete_folder", **target)
    assert early and (payload["code"], payload["reason"]) == (409, "approval_pending")
    await decide(http, asked["id"])
    approval = await ok(engine, raw, "get_folder_deletion_approval", **target)
    done = await ok(engine, raw, "delete_folder", **target)
    again = await ok(engine, raw, "delete_folder", **target)

    assert (asked["state"], asked["folder"], approval["state"]) == ("pending", "/alice/old class", "approved")
    assert done == {
        "result": "deleted", "folder_present": False, "message": "Folder deleted successfully.", "warnings": [],
        "approval_id": asked["id"], "replayed": False,
    }
    assert again == {**done, "replayed": True}
    assert not (labs_dir / "alice/old class").exists()
    assert registry(engine) == {}


async def test_an_incomplete_folder_deletion_reports_what_remains(engine, lab, labs_dir, host, http):
    lab("alice/class/one.json")
    raw = await mint(engine)
    asked = await ok(engine, raw, "request_folder_deletion", path="alice/class")
    await decide(http, asked["id"])
    host.failure = RuntimeError("teardown failed")

    refused, payload = await call(engine, raw, "delete_folder", path="alice/class", approval_id=asked["id"])

    assert refused and (payload["code"], payload["reason"]) == (409, "delete_incomplete")
    assert payload["outcome"]["result"] == "incomplete" and payload["outcome"]["folder_present"] is True
    assert (labs_dir / "alice/class/one.json").is_file()


async def test_the_folder_tools_refuse_the_labs_root(engine):
    raw = await mint(engine)

    for name, args in (
        ("request_folder_deletion", {"path": "/"}),
        ("rename_folder", {"path": ".", "new_path": "x"}),
        ("transfer_folder_owner", {"path": "//", "owner": "bob"}),
    ):
        assert await refusal(engine, raw, name, **args) == (
            422, "Name a folder; the labs root cannot be used here.",
        ), name
