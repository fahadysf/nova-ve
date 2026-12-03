# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Console snippet definition library (#429): storage service + admin API.

Seeds a temporary built-in directory and ``USER_SNIPPETS_DIR`` and exercises
list/detail/export, validated create/edit/delete, all-or-nothing imports,
broken-file handling, permissions and the audit trail.
"""

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.main import app
from app.routers import snippet_library as snippet_library_api
from app.services import snippet_library
from app.services.snippet_definitions import MAX_SNIPPET_BYTES, parse_snippet_definition
from app.services.snippet_library import invalidate_snippet_cache

BASE = "/api/library/snippets"
MAX_UPLOAD = snippet_library_api.MAX_IMPORT_UPLOAD_BYTES

# The shipped running-configuration recipe (its prompt, error and restore
# lines are what a different platform changes).
RUNNING = """version: 1
id: ios-running-config
name: Capture running configuration
description: CLI-visible running configuration
console: primary
images: [iosv*, csr1000v*]
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
steps:
  - command: terminal length 0
  - command: show running-config
    capture: running-config
    ends_with: '^end$'
restore:
  - command: terminal length 24
    label: terminal length
"""
# A typed example: one string variable with a default.
INTERFACE = """version: 1
id: ios-interface-config
name: Capture interface configuration
console: primary
variables:
  interface:
    type: string
    description: Interface name as entered on the device
    default: GigabitEthernet0/0
prompt: '(?m)^[A-Za-z0-9_.-]+#[ ]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
steps:
  - command: terminal length 0
  - command: show running-config interface {{interface}}
    capture: interface-config
"""
CLOCK = """version: 1
id: show-clock
name: Show clock
console: second
prompt: '(?m)^[A-Za-z0-9_.-]+>[ \\t]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
steps:
  - command: show clock
    capture: clock
"""
ADMIN = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")
EDITOR = SimpleNamespace(username="editor", role="editor", html5=True, folder="/")


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """A built-in directory with the shipped recipe and an empty custom directory."""
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    (builtin / "ios-running-config.yml").write_text(RUNNING)
    settings = SimpleNamespace(
        USER_SNIPPETS_DIR=tmp_path / "snippets",
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=tmp_path / "user-templates",
    )
    for path in (settings.LABS_DIR, settings.IMAGES_DIR, settings.TMP_DIR,
                 settings.TEMPLATES_DIR, settings.USER_TEMPLATES_DIR):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(snippet_library, "BUILTIN_SNIPPETS_DIR", builtin)
    monkeypatch.setattr(snippet_library, "MAX_CUSTOM_SNIPPETS", 3)
    for module in (
        "app.services.snippet_library.get_settings",
        "app.services.template_service.get_settings",
        "app.services.image_library_service.get_settings",
        "app.services.icon_library_service.get_settings",
    ):
        monkeypatch.setattr(module, lambda: settings)
    invalidate_snippet_cache()
    yield SimpleNamespace(settings=settings, builtin=builtin, custom=settings.USER_SNIPPETS_DIR)
    invalidate_snippet_cache()


async def _client(user) -> AsyncClient:
    app.dependency_overrides[get_current_user] = lambda: user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest_asyncio.fixture()
async def client(store):
    """Signed in as an administrator; the real admin gate still applies."""
    async with await _client(ADMIN) as c:
        yield c
    app.dependency_overrides.clear()


def _upload(text, overwrite=None):
    data = {} if overwrite is None else {"overwrite": overwrite}
    return {"files": {"file": ("snippets.yml", text)}, "data": data}


def _audited(audit_events, event):
    return [entry for entry in audit_events if entry.event == event]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _entries(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def _plant(store, filename: str, text: str) -> Path:
    """Put a file in the custom directory by hand, outside the service.

    The directory is created by the first save, so it may not exist yet.
    """
    store.custom.mkdir(exist_ok=True)
    path = store.custom / filename
    path.write_text(text)
    invalidate_snippet_cache()
    return path


# ------------------------------------------------------------ authorization

@pytest.mark.asyncio
async def test_library_routes_are_admin_only(store):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as anonymous:
        for response in (
            await anonymous.get(BASE),
            await anonymous.post(BASE, json={"yaml": CLOCK}),
            await anonymous.delete(f"{BASE}/ios-running-config"),
        ):
            assert response.status_code == 401
    async with await _client(EDITOR) as editor:
        refused = await editor.get(BASE)
        assert refused.status_code == 403
        created = await editor.post(BASE, json={"yaml": CLOCK})
        assert created.status_code == 403
    assert not store.custom.exists()


@pytest.mark.asyncio
async def test_import_refuses_non_admin_before_parsing_the_form(store, monkeypatch):
    from starlette.requests import Request

    def unexpected_form(*args, **kwargs):
        pytest.fail("The upload body was parsed before administrator authorization.")

    monkeypatch.setattr(Request, "form", unexpected_form)
    async with await _client(EDITOR) as editor:
        response = await editor.post(f"{BASE}/import", **_upload(CLOCK))
    assert response.status_code == 403
    assert not store.custom.exists()


# ------------------------------------------------------------------ reading

@pytest.mark.asyncio
async def test_list_and_read_builtins_as_read_only(client, store):
    listed = (await client.get(BASE)).json()
    assert listed["code"] == 200
    data = listed["data"]
    assert data["limits"] == {
        "max_file_bytes": MAX_SNIPPET_BYTES,
        "max_definitions": 3,
        "max_import_documents": 64,
    }
    assert data["schema_version"] == 1
    assert data["invalid"] == []
    (entry,) = data["snippets"]
    shipped = parse_snippet_definition(RUNNING)
    assert entry == {
        "id": "ios-running-config",
        "name": "Capture running configuration",
        "description": "CLI-visible running configuration",
        "console": "primary",
        "images": ["iosv*", "csr1000v*"],
        "source": "builtin",
        "revision": shipped.revision,
        "variables": [],
        "captures": ["running-config"],
        "step_count": 2,
        "read_only": True,
        "updated_iso": entry["updated_iso"],
        "used_by": [],
    }

    detail = (await client.get(f"{BASE}/ios-running-config")).json()["data"]
    assert detail == {**entry, "yaml": RUNNING}

    for missing in ("ghost", "Bad_ID"):
        response = await client.get(f"{BASE}/{missing}")
        assert response.json()["code"] == 404


@pytest.mark.asyncio
async def test_exports_are_attachments_with_the_file_bytes(client, store):
    one = await client.get(f"{BASE}/ios-running-config/export")
    assert one.status_code == 200
    assert one.content == RUNNING.encode()
    assert one.headers["content-type"].startswith("application/x-yaml")
    assert one.headers["content-disposition"] == 'attachment; filename="ios-running-config.yml"'
    assert one.headers["cache-control"] == "private, no-store"
    assert one.headers["x-content-type-options"] == "nosniff"

    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    everything = await client.get(f"{BASE}/export")
    assert everything.headers["content-disposition"] == f'attachment; filename="{snippet_library.EXPORT_FILENAME}"'
    assert everything.text == f"---\n{RUNNING}---\n{CLOCK}"
    # A full export imports back unchanged and exports identically again.
    assert (await client.post(f"{BASE}/import", **_upload(everything.text))).json()["data"] == {"imported": []}
    assert (await client.get(f"{BASE}/export")).text == everything.text


# ------------------------------------------------------------------ writing

@pytest.mark.asyncio
async def test_create_replace_and_delete_a_custom_definition(client, store, audit_events):
    created = await client.post(BASE, json={"yaml": INTERFACE})
    assert created.json()["code"] == 200
    detail = created.json()["data"]
    assert detail["id"] == "ios-interface-config"
    assert detail["source"] == "custom"
    assert detail["read_only"] is False
    assert detail["revision"] == parse_snippet_definition(INTERFACE).revision
    assert detail["variables"] == [
        {
            "name": "interface",
            "type": "string",
            "description": "Interface name as entered on the device",
            "default": "GigabitEthernet0/0",
            "required": False,
            "min": None,
            "max": None,
            "min_length": None,
            "max_length": None,
            "pattern": None,
        }
    ]
    assert detail["captures"] == ["interface-config"]
    assert detail["step_count"] == 2
    assert detail["yaml"] == INTERFACE
    # Owner-only file in an owner-only directory; the text is stored as sent.
    path = store.custom / "ios-interface-config.yml"
    assert path.read_text() == INTERFACE
    assert _mode(path) == 0o600
    assert _mode(store.custom) == 0o700
    (event,) = _audited(audit_events, "snippet.create")
    assert (event.actor, event.target_id, event.target_name) == ("admin", "ios-interface-config", "Capture interface configuration")
    # Metadata only — never the definition text.
    assert event.detail == {"revision": detail["revision"], "source": "custom"}
    assert "yaml" not in str(event.detail)

    renamed = INTERFACE.replace("Capture interface configuration", "Capture one interface")
    replaced = await client.post(BASE, json={"yaml": renamed})
    assert replaced.json()["code"] == 200
    assert replaced.json()["data"]["name"] == "Capture one interface"
    assert [entry.event for entry in _audited(audit_events, "snippet.update")] == ["snippet.update"]

    edited = await client.put(f"{BASE}/ios-interface-config", json={"yaml": INTERFACE})
    assert edited.json()["data"]["name"] == "Capture interface configuration"
    assert path.read_text() == INTERFACE

    listed = (await client.get(BASE)).json()["data"]["snippets"]
    assert [(entry["id"], entry["source"]) for entry in listed] == [
        ("ios-running-config", "builtin"),
        ("ios-interface-config", "custom"),
    ]

    removed = await client.delete(f"{BASE}/ios-interface-config")
    assert removed.json()["data"] == {"id": "ios-interface-config"}
    assert not path.exists()
    assert _audited(audit_events, "snippet.delete")[0].detail == {
        "revision": detail["revision"], "source": "custom",
    }
    assert (await client.get(f"{BASE}/ios-interface-config")).json()["code"] == 404


@pytest.mark.asyncio
async def test_builtins_are_read_only(client, store, audit_events):
    before = (store.builtin / "ios-running-config.yml").read_bytes()
    for response in (
        await client.post(BASE, json={"yaml": RUNNING.replace("Capture running", "Replace running")}),
        await client.put(f"{BASE}/ios-running-config", json={"yaml": RUNNING}),
        await client.delete(f"{BASE}/ios-running-config"),
    ):
        assert response.json()["code"] == 409
        assert response.json()["data"] == {"reason": "read_only"}
    assert (store.builtin / "ios-running-config.yml").read_bytes() == before
    assert not store.custom.exists()
    assert [entry.event for entry in audit_events if entry.event.startswith("snippet.")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "yaml",
    [
        "version: 1\n",
        "version: 1\nid: export\nname: Reserved\nconsole: primary\nprompt: 'x#'\nerrors: ['% ']\nsteps:\n  - command: show clock\n",
        "version: 1\nid: show-clock\nname: Show clock\nconsole: primary\nprompt: 'x#'\nerrors: ['% ']\nsteps:\n  - wait: 0\n",
        "version: 1\nid: show-clock\nname: Show clock\nconsole: primary\nprompt: 'x#'\nerrors: ['% ']\nsteps:\n  - command: show {{interface}}\n",
        "version: 1\nid: show-clock\nname: Show clock\nconsole: primary\nprompt: '(a+)+$'\nerrors: ['% ']\nsteps:\n  - command: show clock\n",
        CLOCK + "---\n" + CLOCK.replace("show-clock", "other-clock"),
        CLOCK + "extra: true\n",
        CLOCK.replace("show clock", "show clock\nreboot"),
        "version: 1\nid: show-clock\nname: show-clock\nconsole: primary\nprompt: 'x#'\nerrors: ['% ']\nsteps:\n  - command: show clock\nerrors: ['% ']\n",
    ],
)
async def test_invalid_definitions_are_refused_without_writing(client, store, audit_events, yaml):
    response = await client.post(BASE, json={"yaml": yaml})
    assert response.json()["code"] == 422, response.json()
    assert response.json()["message"]
    assert not store.custom.exists()
    assert _audited(audit_events, "snippet.create") == []


@pytest.mark.asyncio
async def test_request_shape_is_validated_before_the_library(client, store):
    for body in ({}, {"yaml": ""}, {"yaml": 1}):
        response = await client.post(BASE, json=body)
        assert response.status_code == 422, body
    assert not store.custom.exists()


@pytest.mark.asyncio
async def test_edit_must_name_the_same_existing_custom_id(client, store):
    assert (await client.put(f"{BASE}/show-clock", json={"yaml": CLOCK})).json()["code"] == 404
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    mismatch = await client.put(f"{BASE}/show-clock", json={"yaml": CLOCK.replace("show-clock", "other-clock")})
    assert mismatch.json()["code"] == 422
    assert "other-clock" in mismatch.json()["message"]
    assert (store.custom / "show-clock.yml").read_text() == CLOCK


@pytest.mark.asyncio
async def test_library_limit_and_unconfigured_directory(client, store, monkeypatch):
    for definition in (CLOCK, CLOCK.replace("show-clock", "clock-two"), CLOCK.replace("show-clock", "clock-three")):
        assert (await client.post(BASE, json={"yaml": definition})).json()["code"] == 200
    fourth = await client.post(BASE, json={"yaml": CLOCK.replace("show-clock", "clock-four")})
    assert fourth.json()["code"] == 409
    assert fourth.json()["data"] == {"reason": "limit_reached"}
    # Replacing an existing definition is not a new one.
    assert (await client.post(BASE, json={"yaml": CLOCK.replace("Show clock", "Show the clock")})).json()["code"] == 200
    over = await client.post(f"{BASE}/import", **_upload(CLOCK.replace("show-clock", "clock-five")))
    assert over.json()["data"] == {"reason": "limit_reached"}
    assert len(_entries(store.custom)) == 3

    monkeypatch.setattr("app.services.snippet_library.get_settings", lambda: SimpleNamespace())
    assert [entry["id"] for entry in (await client.get(BASE)).json()["data"]["snippets"]] == ["ios-running-config"]
    refused = await client.post(BASE, json={"yaml": CLOCK})
    assert refused.json()["code"] == 400
    assert "USER_SNIPPETS_DIR" in refused.json()["message"]


@pytest.mark.asyncio
async def test_failed_write_leaves_the_previous_definition_and_no_temporary_files(client, store, monkeypatch):
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    original = (store.custom / "show-clock.yml").read_bytes()

    real_replace = os.replace

    def failing_replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(snippet_library.os, "replace", failing_replace)
    failed = await client.post(BASE, json={"yaml": CLOCK.replace("Show clock", "Changed")})
    assert failed.json()["code"] == 500
    assert (store.custom / "show-clock.yml").read_bytes() == original
    assert _entries(store.custom) == ["show-clock.yml"]

    monkeypatch.setattr(snippet_library.os, "replace", real_replace)
    recovered = await client.post(BASE, json={"yaml": CLOCK.replace("Show clock", "Changed")})
    assert recovered.json()["code"] == 200
    assert _entries(store.custom) == ["show-clock.yml"]


# ------------------------------------------------------------------ imports

@pytest.mark.asyncio
async def test_import_writes_every_document_or_none(client, store, audit_events):
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    unchanged = (store.custom / "show-clock.yml").read_bytes()

    broken = CLOCK + "---\n" + INTERFACE.replace("ios-interface-config", "Bad_ID")
    refused = await client.post(f"{BASE}/import", **_upload(broken))
    assert refused.json()["code"] == 422
    assert "id must match" in refused.json()["message"]
    assert _entries(store.custom) == ["show-clock.yml"]
    assert (store.custom / "show-clock.yml").read_bytes() == unchanged
    assert _audited(audit_events, "snippet.import") == []

    stream = "---\n" + INTERFACE + "---\n" + CLOCK.replace("Show clock", "Clock, replaced")
    imported = await client.post(f"{BASE}/import", **_upload(stream, "1"))
    assert imported.json()["data"] == {"imported": ["ios-interface-config", "show-clock"]}
    assert _entries(store.custom) == ["ios-interface-config.yml", "show-clock.yml"]
    # Definitions are stored so that they parse back to the same revision.
    for name, text in (("ios-interface-config", INTERFACE), ("show-clock", CLOCK.replace("Show clock", "Clock, replaced"))):
        revision = parse_snippet_definition(
            (store.custom / f"{name}.yml").read_text()
        ).revision
        assert revision == parse_snippet_definition(text).revision
    (event,) = _audited(audit_events, "snippet.import")
    assert event.detail == {
        "imported": ["ios-interface-config", "show-clock"], "count": 2, "overwrite": True,
    }

    # A definition already present with the same revision is left alone.
    assert (await client.post(f"{BASE}/import", **_upload(stream))).json()["data"] == {"imported": []}
    # Only what differs is reported as imported.
    mixed = "---\n" + INTERFACE + "---\n" + CLOCK
    assert (await client.post(f"{BASE}/import", **_upload(mixed, "1"))).json()["data"] == {"imported": ["show-clock"]}


@pytest.mark.asyncio
async def test_import_and_export_preserve_a_strict_echo_requirement(client, store):
    strict = CLOCK + "require_echo: true\n"
    assert (await client.post(f"{BASE}/import", **_upload(strict))).json()["data"] == {
        "imported": ["show-clock"],
    }

    exported = await client.get(f"{BASE}/show-clock/export")
    assert exported.status_code == 200
    definition = parse_snippet_definition(exported.text)
    assert definition.require_echo
    assert definition.revision == parse_snippet_definition(strict).revision


@pytest.mark.asyncio
async def test_import_needs_overwrite_to_replace_a_different_definition(client, store):
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    changed = CLOCK.replace("Show clock", "Changed")
    conflict = await client.post(f"{BASE}/import", **_upload(changed, "0"))
    assert conflict.json()["code"] == 409
    assert conflict.json()["data"] == {"reason": "exists", "ids": ["show-clock"]}
    assert (store.custom / "show-clock.yml").read_text() == CLOCK

    forced = await client.post(f"{BASE}/import", **_upload(changed, "1"))
    assert forced.json()["data"] == {"imported": ["show-clock"]}
    assert parse_snippet_definition((store.custom / "show-clock.yml").read_text()).name == "Changed"

    # A broken file that occupies the name needs the same consent.
    _plant(store, "broken.yml", "version: 1\nid: Broken\n")
    repair = CLOCK.replace("show-clock", "broken")
    assert (await client.post(f"{BASE}/import", **_upload(repair))).json()["data"]["reason"] == "exists"
    assert (store.custom / "broken.yml").read_text() == "version: 1\nid: Broken\n"
    assert (await client.post(f"{BASE}/import", **_upload(repair, "1"))).json()["data"] == {"imported": ["broken"]}


@pytest.mark.asyncio
async def test_import_keeps_builtins_read_only(client, store):
    # The shipped recipe inside an export is skipped, not rewritten.
    assert (await client.post(f"{BASE}/import", **_upload(RUNNING + "---\n" + CLOCK, "1"))).json()["data"] == {
        "imported": ["show-clock"],
    }
    assert _entries(store.custom) == ["show-clock.yml"]

    changed = RUNNING.replace("Capture running", "Replace running")
    refused = await client.post(f"{BASE}/import", **_upload(CLOCK.replace("show-clock", "other") + "---\n" + changed, "1"))
    assert refused.json()["code"] == 409
    assert refused.json()["data"] == {"reason": "read_only"}
    assert _entries(store.custom) == ["show-clock.yml"]


@pytest.mark.asyncio
async def test_import_rejects_unusable_uploads_without_writing(client, store):
    too_big = "#" * (MAX_SNIPPET_BYTES + 1)
    cases = [
        (_upload(too_big), 413),
        (_upload(CLOCK, "yes"), 422),
        (_upload(""), 422),
        (_upload("---\n"), 422),
    ]
    for request, code in cases:
        response = await client.post(f"{BASE}/import", **request)
        assert response.json()["code"] == code, request
    missing = await client.post(f"{BASE}/import", files={"other": ("a.yml", CLOCK)})
    assert missing.json()["code"] == 422
    assert not store.custom.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        # A part header line that does not end with CRLF: the multipart
        # library's own framing error, which Starlette does not translate.
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.yml"\r\n\rversion: 1\r\n--b--\r\n',
        # Headers cut short before the blank line ends them.
        b"--b\r\nContent-Disposition: form-data; name=\"file\"\r\n",
        # A part with headers but no blank line before the next boundary.
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.yml"\r\n--b--\r\n',
    ],
)
async def test_import_answers_malformed_multipart_bodies_with_the_normal_rejection(client, store, body):
    response = await client.post(
        f"{BASE}/import", content=body, headers={"Content-Type": "multipart/form-data; boundary=b"}
    )
    assert response.json()["code"] == 422, response.json()
    assert not store.custom.exists()


@pytest.mark.asyncio
async def test_import_bounds_the_whole_request_body_before_parsing(client, store, monkeypatch):
    from starlette.requests import Request

    # A declared size over the bound is refused from the header alone.
    async def unexpected_stream(self):
        pytest.fail("The request body was read before its declared size was checked.")
        yield b""  # pragma: no cover

    with monkeypatch.context() as patcher:
        patcher.setattr(Request, "stream", unexpected_stream)
        response = await client.post(
            f"{BASE}/import",
            content=b"x" * 16,
            headers={
                "Content-Length": str(MAX_UPLOAD + 1),
                "Content-Type": "multipart/form-data; boundary=x",
            },
        )
    assert response.json()["code"] == 413
    assert not store.custom.exists()

    def unexpected_form(*args, **kwargs):
        pytest.fail("The request body was parsed before its size was bounded.")

    with monkeypatch.context() as patcher:
        patcher.setattr(Request, "form", unexpected_form)
        refused = await client.post(f"{BASE}/import", **_upload("#" * (MAX_UPLOAD + 1)))
    assert refused.json()["code"] == 413
    assert not store.custom.exists()


@pytest.mark.asyncio
async def test_import_refuses_a_file_that_is_not_utf8(client, store):
    response = await client.post(f"{BASE}/import", **_upload(b"\xff\xfe\x00bad"))
    assert response.json()["code"] == 422
    assert "UTF-8" in response.json()["message"]
    assert not store.custom.exists()


# ------------------------------------------------------- files that failed

@pytest.mark.asyncio
async def test_broken_files_are_reported_and_can_be_inspected_and_removed(client, store):
    _plant(store, "broken.yml", "version: 1\nid: Broken\n")
    _plant(store, "misnamed.yml", CLOCK)
    invalid_filter = CLOCK.replace("id: show-clock", "id: bad-regex").replace(
        "console: second", "console: second\nimages: ['regex:/x{4294967295}/']",
    )
    _plant(store, "bad-regex.yml", invalid_filter)
    _plant(store, "ios-running-config.yml", RUNNING)
    (store.custom / "linked.yml").symlink_to(store.builtin / "ios-running-config.yml")
    (store.builtin / "shipped-broken.yml").write_text("version: 1\nid: no\n")
    invalidate_snippet_cache()

    data = (await client.get(BASE)).json()["data"]
    assert {entry["filename"] for entry in data["invalid"]} == {
        "bad-regex.yml", "broken.yml", "misnamed.yml", "ios-running-config.yml", "shipped-broken.yml",
    }
    assert [entry["id"] for entry in data["snippets"]] == ["ios-running-config"]
    reasons = {entry["filename"]: entry["reason"] for entry in data["invalid"]}
    assert "is missing" in reasons["broken.yml"]
    assert "images[0] is not a valid regular expression" in reasons["bad-regex.yml"]
    assert reasons["misnamed.yml"] == "The file is named misnamed.yml but declares id 'show-clock'."
    assert "built-in" in reasons["ios-running-config.yml"]
    assert {entry["source"] for entry in data["invalid"] if entry["filename"] == "shipped-broken.yml"} == {"builtin"}

    raw = await client.get(f"{BASE}/files/broken.yml/export")
    assert raw.content == b"version: 1\nid: Broken\n"
    assert raw.headers["content-disposition"] == 'attachment; filename="broken.yml"'
    assert (await client.get(f"{BASE}/files/linked.yml/export")).json()["code"] == 404
    assert (await client.get(f"{BASE}/files/ghost.yml/export")).json()["code"] == 404

    # A broken custom file that shadows a built-in is removable like any
    # other broken file, and stops being reported once a real one replaces it.
    shadow = await client.delete(f"{BASE}/files/ios-running-config.yml")
    assert shadow.json()["data"] == {"filename": "ios-running-config.yml"}

    # A valid definition goes through its id route, the files route included.
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    valid = await client.delete(f"{BASE}/files/show-clock.yml")
    assert valid.json()["code"] == 409
    assert valid.json()["data"] == {"reason": "valid"}
    assert (store.custom / "show-clock.yml").exists()

    removed = await client.delete(f"{BASE}/files/broken.yml")
    assert removed.json()["data"] == {"filename": "broken.yml"}
    assert not (store.custom / "broken.yml").exists()
    shipped = await client.delete(f"{BASE}/files/shipped-broken.yml")
    assert shipped.json()["code"] == 409
    assert shipped.json()["data"] == {"reason": "read_only"}
    assert (store.builtin / "shipped-broken.yml").exists()
    assert (await client.delete(f"{BASE}/files/broken.yml")).json()["code"] == 404


@pytest.mark.asyncio
async def test_saving_over_a_broken_file_repairs_it(client, store):
    _plant(store, "show-clock.yml", "not: a definition\n")
    assert [entry["filename"] for entry in (await client.get(BASE)).json()["data"]["invalid"]] == ["show-clock.yml"]
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    assert (await client.get(BASE)).json()["data"]["invalid"] == []


# --------------------------------------------------- cache and applicability

@pytest.mark.asyncio
async def test_library_never_consults_template_allowlists(client, store):
    (store.settings.TEMPLATES_DIR / "qemu").mkdir()
    (store.settings.TEMPLATES_DIR / "qemu" / "csr.yml").write_text(
        "type: qemu\nname: CSR\nconsole_type: telnet\nconsole_snippets: [ios-running-config]\n"
    )
    (store.settings.USER_TEMPLATES_DIR / "veos.yml").write_text(
        "type: qemu\nname: vEOS\nconsole_snippets: [ios-running-config, show-clock]\n"
    )
    assert (await client.post(BASE, json={"yaml": CLOCK})).json()["code"] == 200
    entries = {entry["id"]: entry for entry in (await client.get(BASE)).json()["data"]["snippets"]}
    assert {"ios-running-config", "show-clock"} <= entries.keys()
    assert all(entry["used_by"] == [] for entry in entries.values())
    # Deleting a definition does not edit a legacy template on disk.
    assert (await client.delete(f"{BASE}/show-clock")).json()["code"] == 200
    assert "show-clock" in (store.settings.USER_TEMPLATES_DIR / "veos.yml").read_text()


def test_load_is_cached_by_file_identity_and_invalidated_by_writes(store):
    service = snippet_library.SnippetLibraryService()
    first = service.load()
    assert service.load() is first
    assert snippet_library.find_definition("ios-running-config") is first.definitions[0]

    # A file changed outside the service changes the identity and reloads.
    _plant(store, "show-clock.yml", CLOCK)
    reloaded = service.load()
    assert reloaded is not first
    assert snippet_library.find_definition("show-clock").definition.name == "Show clock"
    assert service.save(CLOCK.replace("Show clock", "Changed"))[0]["name"] == "Changed"
    assert snippet_library.find_definition("show-clock").definition.name == "Changed"
    assert snippet_library.find_definition("missing") is None
    assert snippet_library.find_definition("../etc/passwd") is None


def test_definitions_are_shared_as_immutable_records(store):
    state = snippet_library.SnippetLibraryService().load()
    (record,) = state.definitions
    assert record.source == "builtin"
    assert record.path == store.builtin / "ios-running-config.yml"
    assert record.definition.matches_image("csr1000v-universalk9.16.qcow2")
    assert not record.definition.matches_image("vios")
