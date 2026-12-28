"""Verify the node, recording and console-run read tools of the MCP registry (#560)."""

import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.schemas.user import UserRead
from app.services import console_snippets as cs
from app.services import mcp_tools
from app.services.console_recording import lab_recordings_dir

LAB = "Shared/routing.json"
LAB_ID = "read-tools-lab"


def principal(*scopes, prefix=None, username="alice", folder="alice"):
    def permits_lab(path):
        return prefix is None or path == prefix or path.startswith(prefix + "/")

    return SimpleNamespace(
        user=UserRead(username=username, name=username.title(), email=f"{username}@example.test", folder=folder),
        id="test-credential", scopes=set(scopes), lab_prefix=prefix, permits_lab=permits_lab,
    )


def request():
    return Request({"type": "http", "app": app})


def content(result):
    return json.loads(result["content"][0]["text"])


async def call(who, name, args):
    return await mcp_tools.call_tool(request(), who, "opaque", name, args)


def document():
    nodes = {
        str(node_id): {
            "id": node_id, "name": f"R{node_id}", "type": "qemu", "template": "router", "image": "img-1",
            "cpu": 2, "ram": 2048, "ethernet": 3, "console": "telnet", "second_console": "vnc", "delay": 5,
            "icon": "Router.png", "config": node_id == 1, "status": 0,
            "interfaces": [{"index": index, "name": f"eth{index}"} for index in range(3)],
            "extras": {"secret": "hidden"},
        }
        for node_id in (1, 2, 3)
    }
    networks = {
        "1": {"id": 1, "name": "", "type": "linux_bridge", "implicit": True, "visibility": False},
        "2": {"id": 2, "name": "LAN", "type": "linux_bridge"},
    }
    links = [
        {"id": "lnk_001", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}},
        {"id": "lnk_002", "from": {"node_id": 2, "interface_index": 1}, "to": {"network_id": 1}},
        {"id": "lnk_003", "from": {"node_id": 1, "interface_index": 2}, "to": {"network_id": 2}},
    ]
    return {"schema": 2, "id": LAB_ID, "meta": {"revision": 3, "name": "Routing"},
            "nodes": nodes, "networks": networks, "links": links}


@pytest.fixture
def labs_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LABS_DIR", str(tmp_path / "labs"))
    monkeypatch.setenv("RECORDINGS_ENABLED", "true")
    get_settings.cache_clear()
    for path in (LAB, "bob/other.json"):
        destination = get_settings().LABS_DIR / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(document()))
    async def get_lab(self, filename):
        if filename in {LAB, "bob/other.json"}:
            return SimpleNamespace(owner="bob", id=LAB_ID)
        return None

    monkeypatch.setattr(mcp_tools.LabService, "get_lab_by_filename", get_lab)
    monkeypatch.setattr(
        mcp_tools.NodeRuntimeService, "enrich_nodes",
        lambda _, doc: {key: {**node, "status": 2, "cpu_usage": 7, "ram_usage": 512, "disk_usage": 4096}
                        for key, node in doc["nodes"].items()},
    )
    yield get_settings().LABS_DIR
    get_settings.cache_clear()


@pytest.fixture
def alice_session(monkeypatch):
    """Serve the real REST routes to ``alice`` (a plain user, not the lab owner)."""
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(
        username="alice", role="user", folder="alice", html5=True,
    ))


# --------------------------------------------------------------------------- get_node


@pytest.mark.asyncio
async def test_get_node_reports_settings_state_and_resolved_peers(labs_root):
    result = await call(principal("labs:read"), "get_node", {"lab": LAB, "node_id": 1})
    data = content(result)
    assert {key: data[key] for key in (
        "id", "name", "type", "template", "image", "cpu", "ram", "ethernet", "console", "second_console",
        "delay", "icon", "startup_config", "status", "runtime_state",
    )} == {
        "id": 1, "name": "R1", "type": "qemu", "template": "router", "image": "img-1", "cpu": 2, "ram": 2048,
        "ethernet": 3, "console": "telnet", "second_console": "vnc", "delay": 5, "icon": "Router.png",
        "startup_config": True, "status": 2, "runtime_state": "running",
    }
    assert data["resources"] == {"cpu_usage": 7, "ram_usage": 512, "disk_usage": 4096}
    assert data["interfaces"] == [
        {"index": 0, "name": "eth0", "link_id": "lnk_001",
         "peer": {"node_id": 2, "node": "R2", "interface_index": 1}},
        {"index": 1, "name": "eth1", "link_id": None, "peer": None},
        {"index": 2, "name": "eth2", "link_id": "lnk_003", "peer": {"network_id": 2, "network": "LAN"}},
    ]
    assert "hidden" not in str(result)


@pytest.mark.asyncio
async def test_get_node_resolves_the_peer_from_either_end_and_omits_missing_resources(labs_root, monkeypatch):
    monkeypatch.setattr(mcp_tools.NodeRuntimeService, "enrich_nodes", lambda _, doc: dict(doc["nodes"]))
    data = content(await call(principal("labs:read"), "get_node", {"lab": LAB, "node_id": 2}))
    assert data["interfaces"][1]["peer"] == {"node_id": 1, "node": "R1", "interface_index": 0}
    assert data["runtime_state"] == "stopped" and data["startup_config"] is False
    assert "resources" not in data


@pytest.mark.asyncio
async def test_get_node_unknown_node_and_foreign_labs_are_refused(labs_root):
    read = principal("labs:read")
    missing = await call(read, "get_node", {"lab": LAB, "node_id": 99})
    assert missing["isError"] and content(missing)["code"] == 404
    for lab in ("bob/other.json", "alice/../bob/other.json"):
        denied = await call(read, "get_node", {"lab": lab, "node_id": 1})
        assert denied["isError"] and content(denied)["code"] == 403
    fenced = await call(principal("labs:read", prefix="alice/other"), "get_node", {"lab": LAB, "node_id": 1})
    assert fenced["isError"] and content(fenced)["code"] == 403


# --------------------------------------------------------------------------- recordings


def seed_recording(root, node_id, name, owner, text):
    directory = lab_recordings_dir(root / LAB, LAB_ID) / str(node_id)
    directory.mkdir(parents=True, exist_ok=True)
    header = {"version": 2, "width": 80, "height": 24, "timestamp": 1763822400, "title": "Routing / R1",
              "nova": {"username": owner, "node_name": f"R{node_id}", "console": "primary"}}
    cast = directory / f"{name}.cast"
    cast.write_text(json.dumps(header) + "\n" + json.dumps([1.0, "o", text]) + "\n", encoding="utf-8")
    (directory / f"{name}.log").write_text(text, encoding="utf-8")
    return f"{node_id}--{cast.name}"


@pytest.mark.asyncio
async def test_list_recordings_is_compact_filtered_paged_and_confined(labs_root, alice_session):
    mine = seed_recording(labs_root, 1, "20261122-120000-aaaa1111", "alice", "one\n")
    also_mine = seed_recording(labs_root, 2, "20261122-130000-bbbb2222", "alice", "two\n")
    seed_recording(labs_root, 1, "20261122-140000-cccc3333", "bob", "private to bob\n")
    console = principal("console:config")

    data = content(await call(console, "list_recordings", {"lab": LAB}))
    assert {item["id"] for item in data["recordings"]} == {mine, also_mine}
    assert data["next_offset"] is None
    entry = next(item for item in data["recordings"] if item["id"] == mine)
    assert entry["node_id"] == 1 and entry["node_name"] == "R1" and entry["in_progress"] is False
    assert {"title", "filename", "cast_size"}.isdisjoint(entry)

    only_node_two = content(await call(console, "list_recordings", {"lab": LAB, "node_id": 2}))
    assert [item["id"] for item in only_node_two["recordings"]] == [also_mine]
    first = content(await call(console, "list_recordings", {"lab": LAB, "limit": 1}))
    assert len(first["recordings"]) == 1 and first["next_offset"] == 1
    second = content(await call(console, "list_recordings", {"lab": LAB, "limit": 1, "offset": 1}))
    assert second["next_offset"] is None and second["recordings"] != first["recordings"]

    denied = await call(console, "list_recordings", {"lab": "bob/other.json"})
    assert denied["isError"] and content(denied)["code"] == 403
    refused = await call(principal("console:config", prefix="alice/other"), "list_recordings", {"lab": LAB})
    assert refused["isError"] and content(refused)["code"] == 403


@pytest.mark.asyncio
async def test_read_recording_strips_control_text_and_pages_by_characters(labs_root, alice_session):
    raw = "\x1b[31mred\x1b[0m line\r\n\x07router# show run\x00\r\n" + "x" * 50
    recording = seed_recording(labs_root, 1, "20261122-120000-aaaa1111", "alice", raw)
    foreign = seed_recording(labs_root, 1, "20261122-140000-cccc3333", "bob", "secret\n")
    console = principal("console:config")
    clean = "red line\nrouter# show run\n" + "x" * 50

    whole = content(await call(console, "read_recording", {"lab": LAB, "recording_id": recording}))
    assert whole == {"recording_id": recording, "text": clean, "offset": 0, "next_offset": None,
                     "total_chars": len(clean), "truncated": False}
    page = content(await call(console, "read_recording", {
        "lab": LAB, "recording_id": recording, "offset": 4, "limit": 10,
    }))
    assert page["text"] == clean[4:14] and page["offset"] == 4 and page["next_offset"] == 14
    tail = content(await call(console, "read_recording", {
        "lab": LAB, "recording_id": recording, "offset": 14, "limit": 20000,
    }))
    assert tail["text"] == clean[14:] and tail["next_offset"] is None

    refused = await call(console, "read_recording", {"lab": LAB, "recording_id": foreign})
    assert refused["isError"] and content(refused)["code"] == 403
    absent = await call(console, "read_recording", {"lab": LAB, "recording_id": "1--nope.cast"})
    assert absent["isError"] and content(absent)["code"] == 404


@pytest.mark.asyncio
async def test_read_recording_redacts_secret_looking_values(labs_root, alice_session):
    raw = "R1#show running-config\r\nusername a secret 9 $9$SeCrEtHaSh\r\nenable password Plain-Pw\r\nR1#"
    recording = seed_recording(labs_root, 1, "20261122-120000-aaaa1111", "alice", raw)

    data = content(await call(principal("console:config"), "read_recording", {"lab": LAB, "recording_id": recording}))

    assert "username a secret [redacted]" in data["text"] and "enable password [redacted]" in data["text"]
    assert "SeCrEtHaSh" not in data["text"] and "Plain-Pw" not in data["text"]
    assert data["total_chars"] == len(data["text"])
    # The stored log keeps the original text.
    log = lab_recordings_dir(labs_root / LAB, LAB_ID) / "1" / "20261122-120000-aaaa1111.log"
    assert "SeCrEtHaSh" in log.read_text()


@pytest.mark.asyncio
async def test_read_recording_keeps_platform_rules_for_a_removed_node(labs_root, alice_session):
    raw = '          value "Bearer FakeHdr7";\r\n"FakeHdr8"}\r\nadmin@PA-VM# '
    recording = seed_recording(labs_root, 9, "20261122-120000-aaaa1111", "alice", raw)

    data = content(await call(principal("console:config"), "read_recording", {"lab": LAB, "recording_id": recording}))

    assert "FakeHdr7" not in data["text"] and "FakeHdr8" not in data["text"]


@pytest.mark.asyncio
async def test_read_recording_drops_the_first_line_of_a_truncated_log(labs_root, alice_session, monkeypatch):
    async def rest(request, credential, method, path, **kwargs):
        return {"data": {"text": "cret 9 TOPSECRET\nR1#show clock\nR1#", "truncated": True}}

    monkeypatch.setattr(mcp_tools, "_rest", rest)

    data = content(await call(principal("console:config"), "read_recording", {
        "lab": LAB, "recording_id": "1--20261122-120000-aaaa1111.cast",
    }))

    assert data["text"] == "R1#show clock\nR1#" and data["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"recording_id": "../1--x.cast"}, {"recording_id": "1--x.cast/../../y"}, {"recording_id": "x--y.cast"},
    {"recording_id": "1--x.txt"}, {"recording_id": "1--x.cast", "offset": -1},
    {"recording_id": "1--x.cast", "limit": 0}, {"recording_id": "1--x.cast", "limit": 20001},
])
async def test_read_recording_rejects_malformed_requests(labs_root, arguments):
    result = await call(principal("console:config"), "read_recording", {"lab": LAB, **arguments})
    assert result["isError"] and content(result)["code"] == 422


# --------------------------------------------------------------------------- console runs


def seed_run(root, run_id, node_id, status, started, *, captures=()):
    directory = cs.runs_root(root / LAB, LAB_ID) / run_id
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": cs.RUN_SCHEMA, "id": run_id, "lab_id": LAB_ID, "node_id": node_id, "node_name": f"R{node_id}",
        "actor": "alice", "snippet_id": "show-version", "snippet_name": "Show version", "status": status,
        "reason": "prompt_timeout" if status == "failed" else None, "started_at": started,
        "finished_at": started, "plan": [{"command": "show version"}], "variables": {"secret": "hidden"},
        "artifacts": [{"name": name, "size": 12} for name in captures],
    }
    (directory / cs.RUN_RECORD_NAME).write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.asyncio
async def test_list_console_runs_is_compact_filtered_and_paged(labs_root, alice_session):
    seed_run(labs_root, "a" * 32, 1, "succeeded", "2026-11-22T12:00:00+00:00", captures=("version.txt",))
    seed_run(labs_root, "b" * 32, 2, "failed", "2026-11-22T13:00:00+00:00")
    console = principal("console:config")

    data = content(await call(console, "list_console_runs", {"lab": LAB}))
    assert data["next_offset"] is None
    assert [run["id"] for run in data["runs"]] == ["b" * 32, "a" * 32]
    assert data["runs"][0] == {
        "id": "b" * 32, "node_id": 2, "node_name": "R2", "snippet_id": "show-version", "status": "failed",
        "reason": "prompt_timeout", "started_at": "2026-11-22T13:00:00+00:00",
        "finished_at": "2026-11-22T13:00:00+00:00", "captures": [],
    }
    assert data["runs"][1]["captures"] == ["version.txt"]
    assert "hidden" not in json.dumps(data)

    only_one = content(await call(console, "list_console_runs", {"lab": LAB, "node_id": 1}))
    assert [run["id"] for run in only_one["runs"]] == ["a" * 32]
    first = content(await call(console, "list_console_runs", {"lab": LAB, "limit": 1}))
    assert [run["id"] for run in first["runs"]] == ["b" * 32] and first["next_offset"] == 1

    denied = await call(console, "list_console_runs", {"lab": "bob/other.json"})
    assert denied["isError"] and content(denied)["code"] == 403


@pytest.mark.asyncio
async def test_read_console_capture_and_get_console_run_redact_any_runs_text(labs_root, alice_session):
    run_id = "c" * 32
    seed_run(labs_root, run_id, 2, "failed", "2026-11-22T12:00:00+00:00", captures=("running-config",))
    directory = cs.runs_root(labs_root / LAB, LAB_ID) / run_id
    record = json.loads((directory / cs.RUN_RECORD_NAME).read_text())
    record["artifacts"] = [{"name": "running-config", "filename": "running-config.txt", "size": 60}]
    record["message"] = "Step 2 reported an error: snmp-server community Comm-Str1ng RO"
    (directory / cs.RUN_RECORD_NAME).write_text(json.dumps(record), encoding="utf-8")
    (directory / "running-config.txt").write_text(
        "hostname R2\nusername a secret 9 $9$XyZsEcReT\nend\n", encoding="utf-8",
    )
    console = principal("console:config")

    capture = content(await call(console, "read_console_capture", {
        "lab": LAB, "run_id": run_id, "capture": "running-config",
    }))
    run = content(await call(console, "get_console_run", {"lab": LAB, "run_id": run_id}))

    assert "username a secret [redacted]" in capture["text"] and "XyZsEcReT" not in capture["text"]
    assert "hostname R2" in capture["text"]
    assert "Comm-Str1ng" not in run["message"] and "[redacted]" in run["message"]
    # A safe subset of the record: never the plan, sent commands or variables.
    assert run == {
        "id": run_id, "node_id": 2, "node_name": "R2", "snippet_id": "show-version", "status": "failed",
        "reason": "prompt_timeout", "started_at": "2026-11-22T12:00:00+00:00",
        "finished_at": "2026-11-22T12:00:00+00:00", "captures": ["running-config"], "message": run["message"],
    }
    assert "hidden" not in json.dumps(run)
    # Stored files keep the original text.
    assert "XyZsEcReT" in (directory / "running-config.txt").read_text()


@pytest.mark.asyncio
async def test_node_logs_and_cancelled_run_messages_are_redacted(labs_root, alice_session, monkeypatch):
    long_tail = "x" * 40000 + "\nenable secret 5 $1$AbCdEf\nsnmp-server community Pr1vate RO\nrouter ospf 1\n"

    async def fake_rest(_request, _credential, method, path, **_):
        if path.endswith("/logs"):
            return {"data": {"logs": long_tail}}
        if path.endswith("/cancel"):
            return {"data": {"id": "c" * 32, "node_id": 2, "status": "cancelled", "headless": True,
                             "unresolved_settings": ["paging"], "plan": [{"command": "show x Var-S3cret"}],
                             "sent": [{"index": 0}], "variables": {"key": "Var-S3cret"},
                             "artifacts": [{"name": "c1", "filename": "c1.txt"}],
                             "message": "Step 1 reported an error: tacacs-server key S3cretKey"}}
        raise AssertionError(path)

    monkeypatch.setattr(mcp_tools, "_rest", fake_rest)
    console = principal("console:config")

    logs = content(await call(console, "get_node_logs", {"lab": LAB, "node_id": 2}))
    cancelled = content(await call(console, "cancel_console_run", {"lab": LAB, "run_id": "c" * 32}))

    assert logs["truncated"] is True and "router ospf 1" in logs["logs"]
    assert "$1$AbCdEf" not in logs["logs"] and "Pr1vate" not in logs["logs"]
    assert not logs["logs"].startswith("x")  # the cut first line is dropped
    assert "S3cretKey" not in cancelled["message"] and "[redacted]" in cancelled["message"]
    assert set(cancelled) == {"id", "node_id", "status", "headless", "unresolved_settings", "captures", "message"}
    assert cancelled["captures"] == ["c1"] and "Var-S3cret" not in json.dumps(cancelled)


@pytest.mark.asyncio
async def test_console_run_text_is_redacted_off_the_event_loop(labs_root, alice_session, monkeypatch):
    threads = []
    real = mcp_tools._redact_console_text

    def redact(*args):
        import threading
        threads.append(threading.current_thread() is threading.main_thread())
        return real(*args)

    monkeypatch.setattr(mcp_tools, "_redact_console_text", redact)
    recording = seed_recording(labs_root, 1, "20261122-120000-aaaa1111", "alice", "enable secret 5 x\r\n" * 2000)

    data = content(await call(principal("console:config"), "read_recording", {"lab": LAB, "recording_id": recording}))

    assert "enable secret [redacted]" in data["text"] and threads == [False]


@pytest.mark.asyncio
async def test_console_text_that_cannot_be_redacted_is_not_returned(labs_root, alice_session, monkeypatch):
    def broken(_text):
        raise mcp_tools.console_profiles.ConsoleProfileError("profiles do not load")

    monkeypatch.setattr(mcp_tools.console_profiles, "redact_generic", broken)
    recording = seed_recording(labs_root, 1, "20261122-120000-aaaa1111", "alice", "enable secret 5 x\r\n")

    result = await call(principal("console:config"), "read_recording", {"lab": LAB, "recording_id": recording})

    assert result["isError"] and content(result)["code"] == 503 and "enable secret" not in json.dumps(result)


# --------------------------------------------------------------------------- discovery


@pytest.mark.asyncio
async def test_scopes_gate_the_new_tools_and_their_output_schemas_are_valid(labs_root):
    read = {tool["name"]: tool for tool in mcp_tools.list_tools(principal("labs:read"))}
    assert "get_node" in read
    assert not {"list_recordings", "read_recording", "list_console_runs"} & read.keys()
    denied = await call(principal("labs:read"), "list_recordings", {"lab": LAB})
    assert denied["isError"] and content(denied)["code"] == 403

    both = {tool["name"]: tool for tool in mcp_tools.list_tools(principal("labs:read", "console:config"))}
    assert {"get_node", "list_recordings", "read_recording", "list_console_runs"} <= both.keys()
    for name in ("get_node", "list_recordings", "read_recording", "list_console_runs"):
        tool = both[name]
        assert tool["annotations"] == {
            "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
        }
        assert tool["inputSchema"]["type"] == "object" and tool["inputSchema"]["additionalProperties"] is False
        assert json.loads(json.dumps(tool["outputSchema"]))["type"] == "object"
    schema = both["get_node"]["outputSchema"]
    assert "NodeDetail" in schema["$defs"] and schema["required"] == ["data"]
    result = await call(principal("labs:read"), "get_node", {"lab": LAB, "node_id": 1})
    detail = mcp_tools.NodeDetail.model_validate(content(result))
    assert [type(face.peer).__name__ for face in detail.interfaces] == ["NodePeer", "NoneType", "NetworkPeer"]
