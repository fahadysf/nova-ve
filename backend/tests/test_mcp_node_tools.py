"""#562: the MCP tools that change a node's settings or remove it.

``update_node``, ``update_interface`` and ``remove_node`` each send one edit
batch through the application's own ``/edits`` route, in process, so every rule
of the route holds for them.
"""

import hashlib
import json
import os
from types import SimpleNamespace

import pytest
from fastapi import Request

from app.dependencies import get_current_user
from app.main import app
from app.routers import labs
from app.schemas.user import UserRead
from app.services import mcp_tools
from app.services.mcp_tools import (
    InterfaceChanges,
    McpNodeChanges,
    NodeChanges,
    ToolError,
    interface_settings_batch,
    node_removal_batch,
    node_settings_batch,
)
from tests.test_lab_edits_api import (  # noqa: F401  (fixtures)
    LAB,
    LAB_ID,
    _link,
    alice,
    bridges,
    client,
    lab_root,
    saved,
    trail,
    write_lab,
    write_peer_lab,
)

pytestmark = pytest.mark.asyncio

NEW_TOOLS = {"update_node", "update_interface", "remove_node"}
#: #701 Lane 1: the read-only node disk inventory tool.
DISK_TOOLS = {"list_node_disks"}
#: #701 Lane 2: the mutating node disk operations, proxied to the REST routes.
DISK_WRITE_TOOLS = {
    "migrate_node_disks", "move_node_disk", "swap_node_disks", "attach_node_disk",
    "detach_node_disk", "add_node_disk", "grow_node_disk", "delete_node_disk",
}
#: The disk operations that discard data, so the destructive hint is set.
DISK_DESTRUCTIVE_TOOLS = {"detach_node_disk", "delete_node_disk"}
#: #782: folders, sharing, rename and ownership (their behaviour: test_mcp_folder_tools.py).
FOLDER_TOOLS = {
    "list_folders", "list_shared_labs", "create_folder", "rename_folder", "request_folder_deletion",
    "get_folder_deletion_approval", "delete_folder", "rename_lab", "share_lab", "unshare_lab",
    "transfer_lab_owner", "transfer_folder_owner",
}
#: Every tool the registry offered before these three, for any scope.
EXISTING_TOOLS = {
    "whoami", "host_capacity", "list_labs", "get_lab", "plan_auto_layout", "list_lab_annotations", "list_templates",
    "list_network_types", "get_node", "get_node_interfaces", "api_get", "get_headless_console", "get_console_profile",
    "run_console_command", "run_console_commands", "read_console", "export_running_config", "run_readonly_snippet",
    "request_console_config", "get_console_approval", "apply_console_config", "get_startup_config_capabilities",
    "read_startup_config", "get_startup_config_read", "request_startup_config_save", "get_startup_config_approval",
    "save_startup_config", "list_recordings", "read_recording", "list_console_runs", "get_node_logs",
    "get_console_run", "cancel_console_run", "read_console_capture", "capture_interface", "get_lab_events",
    "validate_lab_build", "build_lab", "validate_lab_edit", "apply_lab_edit", "set_lab_layout", "move_lab",
    "clone_lab", "request_lab_deletion", "get_lab_deletion_approval", "delete_lab", "set_lab_instructions",
    "add_node", "disconnect", "connect", "rename_node", "rename_network", "start_nodes", "stop_nodes",
    "submit_lifecycle_operation", "list_lifecycle_operations", "get_lifecycle_operation",
    "cancel_lifecycle_operation", "get_link_runtime", "set_link_runtime", "request_node_wipe", "get_wipe_approval",
    "wipe_nodes", "wait_for_node",
}

#: The registry on origin/main before #562 (df4a916): scope, readonly, destructive, idempotent and the first
#: 16 hex of the SHA-256 of the sorted, compact JSON input schema. Generated from that commit's definitions
#: with the pydantic pinned in requirements.txt (schema output differs between pydantic releases).
MAIN_REGISTRY = {
    "add_node": ("labs:write", False, False, True, "9fd746261231cda3"),
    "api_get": ("labs:read", True, False, True, "398bfcc80e215854"),
    "apply_console_config": ("console:config", False, True, True, "e0e2d74a6c03ef0d"),
    "apply_lab_edit": ("labs:write", False, True, True, "c55c74767aca51bd"),
    "build_lab": ("labs:write", False, False, True, "0def53740048ce77"),
    "cancel_console_run": ("console:config", False, False, True, "f209ca2a4a9ec04d"),
    "cancel_lifecycle_operation": ("nodes:run", False, False, True, "a3a27726fa8e0491"),
    "capture_interface": ("console:config", True, False, False, "c12227c619e7d862"),
    "clone_lab": ("labs:write", False, False, True, "e8f5ee23308e808d"),
    "connect": ("labs:write", False, False, True, "49c489a5fbdaae56"),
    "delete_lab": ("labs:write", False, True, True, "910323892671134f"),
    "disconnect": ("labs:write", False, True, True, "d0fac8199e1646c6"),
    "export_running_config": ("console:config", True, False, False, "d5f20b1a45f6cd7c"),
    "get_console_approval": ("console:config", True, False, True, "7ef2c4396a66eb2d"),
    "get_console_profile": ("console:config", True, False, True, "35258d935e53366a"),
    "get_console_run": ("console:config", True, False, True, "f209ca2a4a9ec04d"),
    "get_headless_console": ("console:config", True, False, True, "35258d935e53366a"),
    "get_lab": ("labs:read", True, False, True, "a2185db5aaf7e658"),
    "get_lab_deletion_approval": ("labs:write", True, False, True, "910323892671134f"),
    "get_lab_events": ("labs:read", True, False, True, "4ee8cb7e6f37738e"),
    "get_lifecycle_operation": ("labs:read", True, False, True, "e6082185101febe5"),
    "get_link_runtime": ("labs:read", True, False, True, "b94945bcba27cdad"),
    "get_node": ("labs:read", True, False, True, "35258d935e53366a"),
    "get_node_interfaces": ("labs:read", True, False, True, "35258d935e53366a"),
    "get_node_logs": ("console:config", True, False, True, "fe39c38c5b0093c0"),
    "get_startup_config_approval": ("console:config", True, False, True, "7ef2c4396a66eb2d"),
    "get_startup_config_capabilities": ("console:config", True, False, True, "35258d935e53366a"),
    "get_startup_config_read": ("console:config", True, False, True, "9e51eebdccefe5d9"),
    "get_wipe_approval": ("nodes:run", True, False, True, "85e89add0c7dcfb1"),
    "host_capacity": ("admin", True, False, True, "370fcb97a46fe7ac"),
    "list_console_runs": ("console:config", True, False, True, "a6b8554d9fba72f2"),
    "list_lab_annotations": ("labs:read", True, False, True, "205a6cbc7064e0bf"),
    "list_labs": ("labs:read", True, False, True, "be0510e5b3f4704e"),
    "list_lifecycle_operations": ("labs:read", True, False, True, "d532d6663d39af3a"),
    "list_network_types": ("labs:read", True, False, True, "370fcb97a46fe7ac"),
    "list_recordings": ("console:config", True, False, True, "0244d1d42f252254"),
    "list_templates": ("labs:read", True, False, True, "f6d1c2843bfa0dc3"),
    "move_lab": ("labs:write", False, True, False, "753dcd08750d8696"),
    "plan_auto_layout": ("labs:read", True, False, True, "d105142a804205f9"),
    "read_console": ("console:config", True, False, True, "35258d935e53366a"),
    "read_console_capture": ("console:config", True, False, True, "675d3b9d3a4de814"),
    "read_recording": ("console:config", True, False, True, "ef17348b509d336b"),
    "read_startup_config": ("console:config", True, False, False, "bc56b2fc2e264e1a"),
    "rename_network": ("labs:write", False, True, True, "255cf2ecb9dbcd98"),
    "rename_node": ("labs:write", False, True, True, "71c57bf52d9f1423"),
    "request_console_config": ("console:config", False, False, False, "43050cb8739f37d1"),
    "request_lab_deletion": ("labs:write", False, False, False, "24f2df756fb34b0a"),
    # #694 added the optional ``purge`` flag (default False) to ``request_node_wipe``.
    "request_node_wipe": ("nodes:run", False, False, False, "fa7048664f5952cd"),
    "request_startup_config_save": ("console:config", False, False, False, "cc287b73a447d17f"),
    "run_console_command": ("console:config", False, False, False, "23a6f869bb53fda7"),
    "run_console_commands": ("console:config", False, False, False, "9ded5a1db9cb32d8"),
    "run_readonly_snippet": ("console:config", True, False, False, "dc886b9ef921c0d3"),
    "save_startup_config": ("console:config", False, True, True, "bf979949cd05d7dc"),
    "set_lab_instructions": ("labs:write", False, False, True, "b9bbb66bb82e7670"),
    "set_lab_layout": ("labs:write", False, True, True, "c5e83df07ab8a71b"),
    "set_link_runtime": ("nodes:run", False, True, True, "4b73bbc4a8ba14ae"),
    "start_nodes": ("nodes:run", False, False, True, "f772ed0f4fe54c74"),
    "stop_nodes": ("nodes:run", False, True, True, "f772ed0f4fe54c74"),
    "submit_lifecycle_operation": ("nodes:run", False, True, True, "23e645f6eb321511"),
    "validate_lab_build": ("labs:write", True, False, True, "78643b1eaab48615"),
    "validate_lab_edit": ("labs:write", True, False, True, "1f9a86341bc0630b"),
    "wait_for_node": ("nodes:run", True, False, True, "1ced1c459bffb914"),
    "whoami": ("labs:read", True, False, True, "370fcb97a46fe7ac"),
    "wipe_nodes": ("nodes:run", False, True, True, "85e89add0c7dcfb1"),
}

def principal(*scopes):
    return SimpleNamespace(
        user=UserRead(username="alice", name="Alice", email="alice@example.test", folder="team"),
        id="test-credential", scopes=set(scopes), lab_prefix=None, permits_lab=lambda path: True,
    )


def web_request():
    return Request({"type": "http", "app": app})


async def call(name, args, *scopes):
    result = await mcp_tools.call_tool(web_request(), principal(*(scopes or ("labs:write",))), "opaque", name, args)
    body = json.loads(result["content"][0]["text"])
    return result, body


def as_token(monkeypatch):
    async def bearer(request: Request):
        request.state.api_token = SimpleNamespace(permits_lab=lambda filename: True)
        return alice()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, bearer)


# --- registry -------------------------------------------------------------------------------------


def test_the_new_tools_need_labs_write_and_the_rest_of_the_registry_is_unchanged():
    assert set(mcp_tools.TOOLS) == EXISTING_TOOLS | NEW_TOOLS | DISK_TOOLS | DISK_WRITE_TOOLS | FOLDER_TOOLS
    for scope in ("labs:read", "nodes:run", "console:config"):
        assert NEW_TOOLS.isdisjoint(tool["name"] for tool in mcp_tools.list_tools(principal(scope)))
        assert DISK_WRITE_TOOLS.isdisjoint(tool["name"] for tool in mcp_tools.list_tools(principal(scope)))
        if scope == "labs:read":
            assert DISK_TOOLS <= {tool["name"] for tool in mcp_tools.list_tools(principal(scope))}
        else:
            assert DISK_TOOLS.isdisjoint(tool["name"] for tool in mcp_tools.list_tools(principal(scope)))
    listed = {tool["name"]: tool for tool in mcp_tools.list_tools(principal("labs:write"))}
    assert NEW_TOOLS <= listed.keys()
    for name in NEW_TOOLS:
        assert mcp_tools.TOOLS[name].scope == "labs:write" and mcp_tools.TOOLS[name].readonly is False
        assert listed[name]["annotations"]["readOnlyHint"] is False
    for name in DISK_WRITE_TOOLS:
        tool = mcp_tools.TOOLS[name]
        assert (tool.scope, tool.readonly) == ("labs:write", False), name
        assert listed[name]["annotations"]["readOnlyHint"] is False
        assert listed[name]["annotations"]["destructiveHint"] is (name in DISK_DESTRUCTIVE_TOOLS)
        # Retrying migrate/move/swap/attach/grow lands on the same layout;
        # detach, add and delete do not.
        idempotent = name not in ("detach_node_disk", "add_node_disk", "delete_node_disk")
        assert tool.idempotent is idempotent, name
    assert listed["delete_node_disk"]["annotations"]["destructiveHint"] is True
    assert listed["migrate_node_disks"]["annotations"]["destructiveHint"] is False
    readable = {tool["name"]: tool for tool in mcp_tools.list_tools(principal("labs:read"))}
    for name in DISK_TOOLS:
        tool = mcp_tools.TOOLS[name]
        assert (tool.scope, tool.readonly, tool.destructive, tool.idempotent) == ("labs:read", True, False, True)
        assert readable[name]["annotations"]["readOnlyHint"] is True
    assert "session_required" not in listed["update_node"]["description"]
    assert "signed-in session" in listed["remove_node"]["description"]


def _schema_hash(schema):
    return hashlib.sha256(json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _without_settings(schema):
    """An edit tool's schema without the batch's new ``settings`` section and the definitions only it uses."""
    schema = json.loads(json.dumps(schema))
    definitions = schema["$defs"]
    definitions["LabEditBatch"]["properties"].pop("settings")
    while True:
        unused = [
            name for name in definitions
            if f'"#/$defs/{name}"' not in json.dumps({**schema, "$defs": {k: v for k, v in definitions.items() if k != name}})
        ]
        if not unused:
            return schema
        for name in unused:
            definitions.pop(name)


def test_every_pre_existing_tool_keeps_its_scope_flags_and_input_schema():
    """Pinned against origin/main: only the edit batch tools change, and only by the new ``settings`` section."""
    assert set(MAIN_REGISTRY) == EXISTING_TOOLS
    for name, (scope, readonly, destructive, idempotent, digest) in MAIN_REGISTRY.items():
        tool = mcp_tools.TOOLS[name]
        assert (tool.scope, tool.readonly, tool.destructive, tool.idempotent) == (scope, readonly, destructive, idempotent), name
        schema = tool.input.model_json_schema()
        if name in ("validate_lab_edit", "apply_lab_edit"):
            assert "settings" in schema["$defs"]["LabEditBatch"]["properties"], name
            schema = _without_settings(schema)
        assert _schema_hash(schema) == digest, name


def test_the_input_shapes_are_as_documented():
    listed = {tool["name"]: tool["inputSchema"] for tool in mcp_tools.list_tools(principal("labs:write"))}
    guard = {"expected_revision", "expected_lab_id", "idempotency_key"}
    node = listed["update_node"]
    assert set(node["properties"]) == {"lab", "node_id", "changes"} | guard
    assert set(node["required"]) == {"lab", "node_id", "changes"}
    interface = listed["update_interface"]
    assert set(interface["properties"]) == {"lab", "node_id", "interface_index", "changes"} | guard
    assert set(interface["required"]) == {"lab", "node_id", "interface_index", "changes"}
    remove = listed["remove_node"]
    assert set(remove["properties"]) == {"lab", "node_id"} | guard and set(remove["required"]) == {"lab", "node_id"}
    assert set(NodeChanges.model_json_schema()["properties"]) == {
        "name", "image", "cpu", "ram", "ethernet", "console", "second_console", "icon", "delay",
    }
    assert set(McpNodeChanges.model_json_schema()["properties"]) == {
        *NodeChanges.model_json_schema()["properties"], "launch_options",
    }
    assert set(InterfaceChanges.model_json_schema()["properties"]) == {"planned_mac", "port_position"}
    assert NodeChanges.model_json_schema()["additionalProperties"] is False


@pytest.mark.parametrize("changes", [
    {}, {"cpu": None}, {"cpu": 0}, {"ethernet": 257}, {"console": "spice"}, {"extras": {"a": "b"}}, {"icon": "a/b.png"},
    {"launch_options": None}, {"launch_options": {}}, {"launch_options": {"qemu_options": "arbitrary"}},
    {"launch_options": {"qemu_nic": "other"}}, {"launch_options": {"nested_virt": "true"}},
])
async def test_node_changes_are_checked_before_anything_is_sent(client, lab_root, changes):
    write_lab(lab_root)
    result, body = await call("update_node", {"lab": LAB, "node_id": 1, "changes": changes})
    assert result["isError"] and body["code"] == 422


@pytest.mark.parametrize("changes", [{}, {"planned_mac": "01:00:5e:00:00:01"}, {"planned_mac": "nope"}, {"vlan": 1}])
async def test_interface_changes_are_checked_before_anything_is_sent(client, lab_root, changes):
    write_lab(lab_root)
    result, body = await call(
        "update_interface", {"lab": LAB, "node_id": 1, "interface_index": 0, "changes": changes},
    )
    assert result["isError"] and body["code"] == 422


# --- the batch helpers ----------------------------------------------------------------------------


def test_node_settings_batch_splits_the_name_from_the_settings():
    changes = NodeChanges(name="Edge", cpu=2, second_console=None)
    assert node_settings_batch(3, changes) == {
        "rename": [{"node_id": 3, "name": "Edge"}],
        "settings": [{"node_id": 3, "cpu": 2, "second_console": None}],
    }
    assert node_settings_batch({"id": 3, "name": "R3"}, NodeChanges(name="Edge")) == {
        "rename": [{"node_id": 3, "name": "Edge"}],
    }
    assert node_settings_batch(3, NodeChanges(delay=0)) == {"settings": [{"node_id": 3, "delay": 0}]}


def test_interface_settings_batch_names_the_interface():
    changes = InterfaceChanges(planned_mac="02:AB:00:00:00:01", port_position={"side": "top", "offset": 0.5})
    assert interface_settings_batch(3, 2, changes) == {"settings": [{"node_id": 3, "interfaces": [{
        "index": 2, "planned_mac": "02:ab:00:00:00:01", "port_position": {"side": "top", "offset": 0.5},
    }]}]}


def test_node_removal_batch_lists_every_link_with_its_endpoints_pinned():
    lab = {
        "nodes": {"1": {"id": 1, "name": "R1"}, "2": {"id": 2, "name": "R2"}, "3": {"id": 3, "name": "R3"}},
        "networks": {"1": {"id": 1, "name": "LAN"}, "2": {"id": 2, "implicit": True},
                     "3": {"id": 3, "implicit": True}},
        "links": [
            _link("lnk_001", 1, 0, 1), _link("lnk_002", 1, 1, 2), _link("lnk_003", 2, 0, 2),
            _link("lnk_004", 1, 2, 3), _link("lnk_005", 2, 1, 3), _link("lnk_006", 3, 0, 3),
        ],
    }
    batch = node_removal_batch(lab, 1)
    assert batch["remove"]["nodes"] == [{"node_id": 1, "name": "R1"}]
    # Node 1's own links, plus the one link each hidden bridge would be left with; bridge 3 keeps two.
    assert [link["link_id"] for link in batch["remove"]["links"]] == ["lnk_001", "lnk_002", "lnk_004", "lnk_003"]
    assert batch["remove"]["links"][0] == {
        "link_id": "lnk_001", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1},
    }
    with pytest.raises(ToolError) as missing:
        node_removal_batch(lab, 9)
    assert missing.value.code == 404


# --- through the application -----------------------------------------------------------------------


async def test_update_node_applies_a_rename_and_settings_as_one_revision(client, lab_root, trail):
    write_lab(lab_root)
    result, body = await call("update_node", {
        "lab": LAB, "node_id": 1, "changes": {"name": "Edge", "cpu": 3, "ram": 1024, "second_console": "vnc"},
    })
    assert "isError" not in result, body
    data = body
    assert data["revision"] == 8 and data["base_revision"] == 7
    assert [(c["field"], c["before"], c["after"]) for c in data["diff"]["changed"]] == [
        ("cpu", 1, 3), ("ram", 256, 1024), ("second_console", None, "vnc"),
    ]
    assert data["diff"]["renamed"] == [{"kind": "node", "id": 1, "from": "R1", "to": "Edge"}]
    assert data["diff"]["restart_required"] == []
    node = saved(lab_root)["nodes"]["1"]
    assert (node["name"], node["cpu"], node["ram"]) == ("Edge", 3, 1024)
    assert len(trail.audit) == 1 and trail.published == [(LAB, "topology_updated", {"revision": 8})]


async def test_update_node_sets_and_resets_launch_options_without_exposing_other_extras(client, lab_root, monkeypatch):
    as_token(monkeypatch)
    path = write_lab(lab_root)
    fixture = saved(lab_root)
    node = fixture["nodes"]["1"]
    node["extras"].update({"qemu_nic": "private-prior-value", "qemu_options": "-name private-raw-options"})
    path.write_text(json.dumps(fixture))
    target = {"lab": LAB, "node_id": 1}

    result, body = await call("update_node", {
        **target, "changes": {"launch_options": {"qemu_nic": "virtio-net-pci", "nested_virt": True}},
    })
    assert "isError" not in result, body
    assert body["revision"] == 8
    assert [(change["field"], change["before"], change["after"]) for change in body["diff"]["changed"]] == [
        ("launch_options.qemu_nic", None, "virtio-net-pci"), ("launch_options.nested_virt", None, True),
    ]
    assert "private-" not in str(result)
    _, data = await call("get_node", target, "labs:read")
    assert data["launch_options"] == {"qemu_nic": "virtio-net-pci", "nested_virt": True}
    assert "extras" not in data

    _, body = await call("update_node", {**target, "changes": {"launch_options": {"qemu_nic": None}}})
    assert body["revision"] == 9
    assert [(change["field"], change["after"]) for change in body["diff"]["changed"]] == [
        ("launch_options.qemu_nic", "e1000"),
    ]
    extras = saved(lab_root)["nodes"]["1"]["extras"]
    assert extras["qemu_nic"] == "e1000" and extras["nested_virt"] is True
    assert extras["uuid"] == node["extras"]["uuid"] and extras["qemu_options"] == "-name private-raw-options"


@pytest.mark.parametrize(("raw", "changes", "expected"), [
    ("-boot order=dc -name private-suffix", {"boot_order": "cd"}, "boot_order (-boot)"),
    ("-boot order=dc -name private-suffix", {"boot_order": None}, "boot_order (-boot)"),
    ("-cpu host,private-suffix", {"nested_virt": False}, "nested_virt (-cpu)"),
    ("-device test-device,id=private-suffix", {"qemu_nic": "e1000"}, "qemu_nic (-device)"),
    ('-name "private-suffix', {"architecture": "i386"}, "Fix the node's Extra QEMU args"),
])
async def test_launch_option_changes_refuse_shadowed_settings_without_exposing_raw_options(
    client, lab_root, monkeypatch, raw, changes, expected,
):
    as_token(monkeypatch)
    path = write_lab(lab_root)
    fixture = saved(lab_root)
    fixture["nodes"]["1"]["extras"]["qemu_options"] = raw
    path.write_text(json.dumps(fixture))
    before = path.read_bytes()
    result, body = await call("update_node", {
        "lab": LAB, "node_id": 1, "changes": {"launch_options": changes, "cpu": 2},
    })
    assert result["isError"] and (body["code"], body["reason"]) == (409, "launch_option_conflict"), body
    assert expected in body["message"] and "signed-in session" in body["message"]
    assert "private-suffix" not in str(result)
    assert path.read_bytes() == before


async def test_echoed_launch_option_does_not_block_unrelated_changes(client, lab_root):
    path = write_lab(lab_root)
    fixture = saved(lab_root)
    extras = fixture["nodes"]["1"]["extras"]
    extras.update({"boot_order": "cd", "qemu_options": "-boot order=dc"})
    path.write_text(json.dumps(fixture))

    result, body = await call("update_node", {
        "lab": LAB, "node_id": 1, "changes": {
            "launch_options": {"boot_order": "cd", "qemu_nic": "e1000"}, "cpu": 2,
        },
    })
    assert "isError" not in result, body
    assert [change["field"] for change in body["diff"]["changed"]] == ["launch_options.qemu_nic", "cpu"]
    assert saved(lab_root)["nodes"]["1"]["extras"] == {**extras, "qemu_nic": "e1000"}


async def test_launch_option_changes_need_a_stopped_qemu_node(client, lab_root, monkeypatch):
    path = write_lab(lab_root)
    fixture = saved(lab_root)
    fixture["nodes"]["2"]["type"] = "iol"
    path.write_text(json.dumps(fixture))
    before = path.read_bytes()
    monkeypatch.setattr(labs, "_node_is_running", lambda data, node_id: node_id == 1)
    for node_id, code, reason in [(1, 409, "node_running"), (2, 422, "invalid_edit")]:
        result, body = await call("update_node", {
            "lab": LAB, "node_id": node_id, "changes": {"launch_options": {"boot_order": "dc"}},
        })
        assert result["isError"] and (body["code"], body["reason"]) == (code, reason), body
    assert path.read_bytes() == before


async def test_update_node_reports_what_a_running_node_needs_a_restart_for(client, lab_root, monkeypatch):
    monkeypatch.setattr(labs, "_node_is_running", lambda data, node_id: node_id == 1)
    write_lab(lab_root)
    _, body = await call("update_node", {"lab": LAB, "node_id": 1, "changes": {"cpu": 2, "delay": 5}})
    assert body["diff"]["restart_required"] == [{"node_id": 1, "node": "R1", "fields": ["cpu", "delay"]}]
    result, refused = await call("update_node", {"lab": LAB, "node_id": 1, "changes": {"ethernet": 4}})
    assert result["isError"] and refused["code"] == 409 and refused["reason"] == "node_running"
    assert refused["message"] == "Stop R1 before changing ethernet."


async def test_update_node_and_update_interface_refuse_a_change_to_the_stored_values(client, lab_root):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    result, body = await call("update_node", {"lab": LAB, "node_id": 1, "changes": {"cpu": 1, "ram": 256}})
    assert result["isError"] and body["code"] == 422 and body["reason"] == "invalid_edit", body
    assert "nothing to change" in body["message"]
    result, body = await call("update_interface", {
        "lab": LAB, "node_id": 1, "interface_index": 0, "changes": {"planned_mac": None},
    })
    assert result["isError"] and body["reason"] == "invalid_edit", body
    assert (lab_root / LAB).read_bytes() == before


async def test_update_node_pins_the_revision_and_replays_a_lost_reply(client, lab_root):
    write_lab(lab_root)
    stale = {"lab": LAB, "node_id": 1, "changes": {"cpu": 2}, "expected_revision": 3}
    result, body = await call("update_node", stale)
    assert result["isError"] and body["code"] == 412 and body["revision"] == 7
    foreign = await call("update_node", {**stale, "expected_revision": 7, "expected_lab_id": "other-lab"})
    assert foreign[0]["isError"] and foreign[1]["reason"] == "lab_identity_changed"
    pinned = {**stale, "expected_revision": 7, "expected_lab_id": LAB_ID, "idempotency_key": "k-1"}
    first = await call("update_node", pinned)
    again = await call("update_node", pinned)
    assert first[1]["revision"] == 8 and again[1]["replayed"] is True
    assert saved(lab_root)["meta"]["revision"] == 8


async def test_update_node_refuses_what_the_node_route_refuses(client, lab_root):
    write_lab(lab_root)
    for changes, reason in (({"image": "ghost-9"}, "invalid_edit"), ({"icon": "Nothing.png"}, "invalid_edit")):
        result, body = await call("update_node", {"lab": LAB, "node_id": 1, "changes": changes})
        assert result["isError"] and body["code"] == 422 and body["reason"] == reason
    assert saved(lab_root)["meta"]["revision"] == 7


async def test_a_token_with_labs_write_may_update_a_node_through_edits(client, lab_root, monkeypatch):
    as_token(monkeypatch)
    write_lab(lab_root)
    result, body = await call("update_node", {"lab": LAB, "node_id": 1, "changes": {"cpu": 2, "ram": 512}})
    assert "isError" not in result, body
    assert saved(lab_root)["nodes"]["1"]["cpu"] == 2


async def test_update_interface_sets_a_planned_mac(client, lab_root):
    write_lab(lab_root)
    result, body = await call("update_interface", {
        "lab": LAB, "node_id": 2, "interface_index": 1,
        "changes": {"planned_mac": "02:00:00:00:00:21", "port_position": {"side": "right", "offset": 0.5}},
    })
    assert "isError" not in result, body
    assert [(c["index"], c["field"]) for c in body["diff"]["interfaces_changed"]] == [
        (1, "planned_mac"), (1, "port_position"),
    ]
    assert saved(lab_root)["nodes"]["2"]["interfaces"][1]["planned_mac"] == "02:00:00:00:00:21"
    missing, refused = await call("update_interface", {
        "lab": LAB, "node_id": 2, "interface_index": 7, "changes": {"planned_mac": None},
    })
    assert missing["isError"] and refused["code"] == 422


async def test_remove_node_takes_the_node_and_its_links_in_one_revision(client, lab_root, trail, bridges):
    write_lab(lab_root)
    result, body = await call("remove_node", {"lab": LAB, "node_id": 2})
    assert "isError" not in result, body
    diff = body["diff"]
    assert diff["removed"]["nodes"] == [{"id": 2, "name": "R2"}]
    assert [link["id"] for link in diff["removed"]["links"]] == ["lnk_002"]
    doc = saved(lab_root)
    assert "2" not in doc["nodes"] and [link["id"] for link in doc["links"]] == ["lnk_001"]
    assert doc["meta"]["revision"] == 8 and len(trail.audit) == 1


async def test_remove_node_takes_the_peer_link_of_a_node_to_node_connection(client, lab_root, bridges):
    write_peer_lab(lab_root)
    result, body = await call("remove_node", {"lab": LAB, "node_id": 2})
    assert "isError" not in result, body
    doc = saved(lab_root)
    assert doc["links"] == [] and "2" not in doc["networks"], "the hidden bridge goes with its last links"
    assert sorted(doc["nodes"]) == ["1"]


async def test_remove_node_reports_a_missing_node_and_a_stale_pin(client, lab_root, bridges):
    write_lab(lab_root)
    missing, body = await call("remove_node", {"lab": LAB, "node_id": 9})
    assert missing["isError"] and body["code"] == 404
    stale, refused = await call("remove_node", {"lab": LAB, "node_id": 2, "expected_revision": 2})
    assert stale["isError"] and refused["code"] == 412
    assert "2" in saved(lab_root)["nodes"]


async def test_remove_node_with_a_token_needs_a_signed_in_session(client, lab_root, trail, monkeypatch, bridges):
    as_token(monkeypatch)
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    result, body = await call("remove_node", {"lab": LAB, "node_id": 2})
    assert result["isError"] and body["code"] == 403 and body["reason"] == "session_required"
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


async def test_list_templates_entries_carry_the_console_profile_and_paired_entries_do_not(monkeypatch):
    snapshot = {
        "templates": [
            {"key": "vyos", "type": "qemu", "name": "VyOS", "console_profile": "vyos", "images": [{"image": "v-1"}]},
            {"key": "plain", "type": "qemu", "name": "Plain", "console_profile": None, "images": [{"image": "p-1"}]},
            {"key": "old", "type": "docker", "name": "Old", "images": [{"image": "o-1"}]},
        ],
        "paired_templates": [{"key": "pair", "name": "Pair", "valid": True}],
    }

    class Service:
        async def get_with_pending(self, _key):
            return snapshot, False

    monkeypatch.setattr(labs, "node_catalog_service", Service())
    args = SimpleNamespace(type=None, offset=0, limit=50)
    result = await mcp_tools._catalog(None, None, None, args)
    by_key = {entry["key"]: entry for entry in result["templates"]}
    assert by_key["vyos"]["console_profile"] == "vyos"
    assert by_key["plain"]["console_profile"] is None and by_key["old"]["console_profile"] is None
    assert by_key["pair"] == {"key": "pair", "name": "Pair", "type": "paired"}


async def test_the_node_catalog_snapshot_carries_each_templates_console_profile():
    from app.services.template_service import TemplateService

    templates = {t["key"]: t for t in TemplateService().build_node_catalog()["templates"]}
    assert templates["vyos"]["console_profile"] == "vyos"
    assert all("console_profile" in t for t in templates.values())


# --- list_node_disks (#701) ------------------------------------------------------------------------


async def test_list_node_disks_reads_a_legacy_node_through_the_route(client, lab_root):
    write_lab(lab_root)

    result, body = await call("list_node_disks", {"lab": LAB, "node_id": 1}, "labs:read")

    assert "isError" not in result, body
    assert body["node_id"] == 1
    assert body["layout"] == "legacy" and body["mode"] == "single" and body["host"] == "local"
    assert body["attached"] == [{
        "id": None, "bus": "virtio", "slot": 0, "slot_name": "virtioa", "boot": True,
        "backing": "qemu/router-1.0/hda.qcow2", "size_mib": None, "exists": False,
    }]
    assert body["detached"] == [] and body["orphans"] == []


async def test_list_node_disks_reads_a_managed_node_and_its_errors(client, lab_root):
    path = write_lab(lab_root)
    fixture = saved(lab_root)
    fixture["nodes"]["1"]["extras"]["disks"] = {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "sata", "slot": 0, "boot": True,
                      "backing": "qemu/router-1.0/hda.qcow2", "name": "virtioa.qcow2"}],
    }
    path.write_text(json.dumps(fixture))

    result, body = await call("list_node_disks", {"lab": LAB, "node_id": 1}, "labs:read")

    assert "isError" not in result, body
    assert body["layout"] == "managed" and body["mode"] == "single"
    assert body["attached"][0]["id"] == "a" * 32 and body["attached"][0]["bus"] == "sata"
    # slot_name follows the layout's bus and slot; the presentation file name
    # (virtioa.qcow2) is a separate fact kept for the argv.
    assert body["attached"][0]["slot_name"] == "sataa"

    fixture["nodes"]["1"]["extras"]["disks"]["attached"][0]["boot"] = False
    path.write_text(json.dumps(fixture))
    result, body = await call("list_node_disks", {"lab": LAB, "node_id": 1}, "labs:read")
    assert result["isError"] and body["code"] == 400 and "boot" in body["message"]


# --- node disk operations (#701 Lane 2) -----------------------------------------------------------


async def test_migrate_node_disks_proxies_the_route_and_reports_the_revision(client, lab_root):
    write_lab(lab_root)
    work = lab_root.parent / "tmp_dir" / LAB_ID / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"OVERLAY")

    result, body = await call(
        "migrate_node_disks", {"lab": LAB, "node_id": 1}, "labs:write",
    )

    assert "isError" not in result, body
    assert body["node_id"] == 1 and body["layout"] == "managed" and body["host"] == "local"
    assert body["revision"] == saved(lab_root)["meta"]["revision"]
    disk_id = body["attached"][0]["id"]
    assert (work / f"{disk_id}.qcow2").read_bytes() == b"OVERLAY"
    assert os.readlink(work / "virtioa.qcow2") == f"{disk_id}.qcow2"


async def test_migrate_node_disks_needs_labs_write(client, lab_root):
    write_lab(lab_root)

    result, body = await call("migrate_node_disks", {"lab": LAB, "node_id": 1}, "labs:read")

    assert result["isError"] and body["code"] == 403


async def test_delete_node_disk_proxies_the_confirm_query(client, lab_root, monkeypatch):
    from tests.test_node_disks_api import _migrated_multi

    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = lab_root.parent / "tmp_dir" / LAB_ID / "1"
    hdb = entries["hdb.qcow2"]

    result, body = await call(
        "delete_node_disk", {"lab": LAB, "node_id": 1, "disk_id": hdb["id"], "force": True},
        "labs:write",
    )

    assert "isError" not in result, body
    assert not (work / f"{hdb['id']}.qcow2").exists()
    assert not (work / "hdb.qcow2").exists()


async def test_a_disk_operation_refusal_maps_to_the_tools_error_envelope(client, lab_root, monkeypatch):
    from app.services.node_runtime_service import NodeRuntimeService

    write_lab(lab_root)
    running = {"kind": "qemu", "pid": 4242, "state": "running"}
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record", lambda self, *a, **k: running)

    result, body = await call("migrate_node_disks", {"lab": LAB, "node_id": 1}, "labs:write")

    assert result["isError"]
    assert body["code"] == 409 and body["reason"] == "node_running"


async def test_move_node_disk_carries_the_body_fields(client, lab_root, monkeypatch):
    from tests.test_node_disks_api import _migrated_multi, _layout_of

    entries = await _migrated_multi(client, lab_root, monkeypatch)
    hdb = entries["hdb.qcow2"]

    result, body = await call(
        "move_node_disk",
        {"lab": LAB, "node_id": 1, "disk_id": hdb["id"], "bus": "sata", "slot": 2},
        "labs:write",
    )

    assert "isError" not in result, body
    stored = {e["id"]: e for e in _layout_of(lab_root)["attached"]}
    assert (stored[hdb["id"]]["bus"], stored[hdb["id"]]["slot"]) == ("sata", 2)
    assert body["revision"] == saved(lab_root)["meta"]["revision"]
