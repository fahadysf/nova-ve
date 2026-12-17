# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Composable startup-config capability axes on templates and nodes (#693)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.routers.lab_startup_config import StartupCapability
from app.services import lab_startup_config as startup
from app.services.node_runtime_service import NodeRuntimeService
from app.services.template_service import (
    ConfigCapabilities,
    TemplateError,
    TemplateService,
    _validate_config_capabilities,
    invalidate_template_cache,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILTIN_TEMPLATES = REPO_ROOT / "backend" / "templates"

NONE_AXES = {"save": "none", "snapshot": "none", "checkpoint": "none"}


@pytest.fixture(autouse=True)
def _clear_template_cache():
    invalidate_template_cache()
    yield
    invalidate_template_cache()


def _validate(payload, template_type="qemu", *, profile="ios", recipe=True):
    from app.services.node_config_backup import ConfigBackupFileSpec, ConfigBackupRecipe

    backup = (
        ConfigBackupRecipe(notes="test", files=(ConfigBackupFileSpec(path="/etc/config.cfg"),))
        if recipe
        else None
    )
    return _validate_config_capabilities(
        payload,
        template_type,
        console_profile=profile,
        config_backup=backup,
        source="test.yml",
    )


def test_missing_config_block_defaults_every_axis_to_none():
    assert _validate(None) == ConfigCapabilities()
    assert _validate("").as_dict() == NONE_AXES
    assert _validate({}).as_dict() == NONE_AXES


def test_partial_block_fills_unset_axes_with_none():
    assert _validate({"save": "console"}).as_dict() == {
        "save": "console",
        "snapshot": "none",
        "checkpoint": "none",
    }


def test_composable_console_save_and_disk_snapshot():
    caps = _validate({"save": "console", "snapshot": "disk"})
    assert caps.as_dict() == {"save": "console", "snapshot": "disk", "checkpoint": "none"}


@pytest.mark.parametrize("payload", [["console"], "console", 42])
def test_non_mapping_config_rejected(payload):
    with pytest.raises(TemplateError, match="must be an object"):
        _validate(payload)


def test_unknown_axis_rejected():
    with pytest.raises(TemplateError, match="unknown field"):
        _validate({"save": "console", "push_at_boot": True})


@pytest.mark.parametrize(
    ("axis", "value"),
    [
        ("save", "push"),
        ("save", "native_nvram"),
        ("snapshot", "image"),
        ("checkpoint", "full"),
        ("checkpoint", True),
    ],
)
def test_unknown_axis_value_rejected(axis, value):
    with pytest.raises(TemplateError, match=rf"config\.{axis} on test\.yml must be one of"):
        _validate({axis: value})


def test_multi_disk_checkpoint_reserved():
    with pytest.raises(TemplateError, match="multi-disk.*reserved"):
        _validate({"checkpoint": "multi-disk"})


def test_console_save_requires_profile():
    with pytest.raises(TemplateError, match="requires a console_profile"):
        _validate({"save": "console"}, profile=None)


def test_disk_snapshot_requires_recipe():
    with pytest.raises(TemplateError, match="requires a config_backup recipe"):
        _validate({"snapshot": "disk"}, recipe=False)


@pytest.mark.parametrize("payload", [{"save": "native-nvram"}, {"snapshot": "nvram"}])
def test_nvram_axes_refused_on_qemu(payload):
    with pytest.raises(TemplateError, match="only valid for iol/iou or dynamips"):
        _validate(payload, "qemu")


@pytest.mark.parametrize("payload", [{"save": "container"}, {"snapshot": "container"}])
def test_container_axes_refused_on_qemu(payload):
    with pytest.raises(TemplateError, match="only valid for docker"):
        _validate(payload, "qemu")


def test_disk_checkpoint_refused_on_docker():
    with pytest.raises(TemplateError, match="only valid for qemu"):
        _validate({"checkpoint": "disk"}, "docker", profile=None, recipe=False)


def test_iou_alias_resolves_nvram_axes():
    caps = _validate({"save": "native-nvram", "snapshot": "nvram"}, "iou")
    assert caps.save == "native-nvram"
    assert caps.snapshot == "nvram"


@pytest.mark.parametrize(
    ("template_type", "key", "expected"),
    [
        ("qemu", "vyos", {"save": "console", "snapshot": "disk", "checkpoint": "none"}),
        ("qemu", "csr", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "csr1000v", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "csr1000vng", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "c8000v", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "cat9kv", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "vios", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "viosl2", {"save": "console", "snapshot": "none", "checkpoint": "none"}),
        ("iol", "iol", {"save": "native-nvram", "snapshot": "nvram", "checkpoint": "none"}),
        ("dynamips", "c7200", {"save": "native-nvram", "snapshot": "nvram", "checkpoint": "none"}),
        ("docker", "docker", {"save": "container", "snapshot": "none", "checkpoint": "none"}),
        ("docker", "browser", {"save": "container", "snapshot": "none", "checkpoint": "none"}),
        ("docker", "desktop", {"save": "container", "snapshot": "none", "checkpoint": "none"}),
        ("docker", "mgmt-server", {"save": "container", "snapshot": "none", "checkpoint": "none"}),
        ("qemu", "linux", NONE_AXES),
        ("qemu", "paloalto", NONE_AXES),
    ],
)
def test_builtin_template_assignments(monkeypatch, template_type, key, expected):
    settings = SimpleNamespace(
        TEMPLATES_DIR=BUILTIN_TEMPLATES,
        USER_TEMPLATES_DIR=None,
        IMAGES_DIR=BUILTIN_TEMPLATES.parent / "images",
    )
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    svc = TemplateService()
    template = svc.get_template(template_type, key)
    assert template.config_capabilities.as_dict() == expected
    assert template.as_response()["config"] == expected
    assert svc.config_capabilities_for_node({"type": template_type, "template": key}).as_dict() == expected


def test_user_override_inherits_builtin_config_axes(monkeypatch, tmp_path):
    builtin = tmp_path / "builtin"
    user = tmp_path / "user"
    (builtin / "qemu").mkdir(parents=True)
    (user / "qemu").mkdir(parents=True)
    (builtin / "qemu" / "vyos.yml").write_text(
        "type: qemu\nname: VyOS\nconsole_profile: vyos\n"
        "config_backup:\n  files:\n    - path: /boot/*/rw/config.boot\n"
        "config:\n  save: console\n  snapshot: disk\n"
    )
    (user / "qemu" / "vyos.yml").write_text("type: qemu\nname: VyOS Custom\nram: 2048\n")
    settings = SimpleNamespace(TEMPLATES_DIR=builtin, USER_TEMPLATES_DIR=user, IMAGES_DIR=tmp_path)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    template = TemplateService().get_template("qemu", "vyos")
    assert template.name == "VyOS Custom"
    assert template.config_capabilities.as_dict() == {
        "save": "console",
        "snapshot": "disk",
        "checkpoint": "none",
    }


def test_user_override_with_explicit_config_inherits_profile_and_recipe(monkeypatch, tmp_path):
    builtin = tmp_path / "builtin"
    user = tmp_path / "user"
    (builtin / "qemu").mkdir(parents=True)
    (user / "qemu").mkdir(parents=True)
    (builtin / "qemu" / "vyos.yml").write_text(
        "type: qemu\nname: VyOS\nconsole_profile: vyos\n"
        "config_backup:\n  files:\n    - path: /boot/*/rw/config.boot\n"
        "config:\n  save: console\n  snapshot: disk\n"
    )
    (user / "qemu" / "vyos.yml").write_text(
        "type: qemu\nname: VyOS Custom\n"
        "config:\n  save: console\n  snapshot: disk\n"
    )
    settings = SimpleNamespace(TEMPLATES_DIR=builtin, USER_TEMPLATES_DIR=user, IMAGES_DIR=tmp_path)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    template = TemplateService().get_template("qemu", "vyos")
    assert template.console_profile == "vyos"
    assert template.config_backup is not None
    assert template.config_capabilities.as_dict() == {
        "save": "console",
        "snapshot": "disk",
        "checkpoint": "none",
    }


def test_enrich_nodes_uses_shared_capability_map_without_per_node_deepcopy(monkeypatch, tmp_path):
    settings = SimpleNamespace(
        TEMPLATES_DIR=BUILTIN_TEMPLATES,
        USER_TEMPLATES_DIR=None,
        IMAGES_DIR=tmp_path,
        TMP_DIR=tmp_path / "runtime",
        LABS_DIR=tmp_path / "labs",
    )
    for directory in (settings.TMP_DIR, settings.LABS_DIR):
        directory.mkdir()
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    calls = []
    original = TemplateService.config_capabilities_map

    def counting_map(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(TemplateService, "config_capabilities_map", counting_map)
    monkeypatch.setattr(
        TemplateService,
        "get_template",
        lambda *args, **kwargs: pytest.fail("enrich_nodes must not deep-copy templates per node"),
    )
    monkeypatch.setattr(
        TemplateService,
        "_load_templates",
        lambda *args, **kwargs: pytest.fail("enrich_nodes must not deep-copy templates per node"),
    )
    NodeRuntimeService.reset_registry()
    try:
        lab_data = {
            "id": "lab-1",
            "nodes": {
                "1": {"id": 1, "type": "qemu", "template": "vyos"},
                "2": {"id": 2, "type": "iol", "template": "iol"},
            },
        }
        enriched = NodeRuntimeService().enrich_nodes(lab_data)
        assert enriched["1"]["config_capabilities"]["snapshot"] == "disk"
        assert enriched["2"]["config_capabilities"]["snapshot"] == "nvram"
        assert len(calls) == 2
    finally:
        NodeRuntimeService.reset_registry()


def test_user_override_clearing_profile_cannot_inherit_console_save(monkeypatch, tmp_path):
    builtin = tmp_path / "builtin"
    user = tmp_path / "user"
    (builtin / "qemu").mkdir(parents=True)
    (user / "qemu").mkdir(parents=True)
    (builtin / "qemu" / "csr.yml").write_text(
        "type: qemu\nname: CSR\nconsole_profile: ios\nconfig:\n  save: console\n"
    )
    (user / "qemu" / "csr.yml").write_text("type: qemu\nname: CSR\nconsole_profile: null\n")
    settings = SimpleNamespace(TEMPLATES_DIR=builtin, USER_TEMPLATES_DIR=user, IMAGES_DIR=tmp_path)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    with pytest.raises(TemplateError, match="requires a console_profile"):
        TemplateService().get_template("qemu", "csr")


def test_paired_child_config_axes_validated(monkeypatch, tmp_path):
    user = tmp_path / "user"
    user.mkdir()
    (user / "bundle.yml").write_text(
        "kind: paired\nname: Bundle\nnodes:\n"
        "  - id: r1\n    kind: qemu\n    name: R1\n    image: csr1000v-1\n"
        "    console_profile: ios\n"
        "    config:\n      save: console\n"
        "links: []\n"
    )
    settings = SimpleNamespace(TEMPLATES_DIR=tmp_path / "builtin", USER_TEMPLATES_DIR=user, IMAGES_DIR=tmp_path)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    svc = TemplateService()
    child = svc.get_template("qemu", "bundle__r1")
    assert child.config_capabilities.save == "console"

    (user / "bundle.yml").write_text(
        "kind: paired\nname: Bundle\nnodes:\n"
        "  - id: r1\n    kind: qemu\n    name: R1\n    image: csr1000v-1\n"
        "    config:\n      save: console\n"
        "links: []\n"
    )
    invalidate_template_cache()
    with pytest.raises(TemplateError, match="bundle__r1 does not exist"):
        svc.get_template("qemu", "bundle__r1")


def test_enrich_node_surfaces_declared_axes_and_unknown_template_defaults(monkeypatch, tmp_path):
    settings = SimpleNamespace(
        TEMPLATES_DIR=BUILTIN_TEMPLATES,
        USER_TEMPLATES_DIR=None,
        IMAGES_DIR=tmp_path,
        TMP_DIR=tmp_path / "runtime",
        LABS_DIR=tmp_path / "labs",
    )
    for directory in (settings.TMP_DIR, settings.LABS_DIR):
        directory.mkdir()
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    NodeRuntimeService.reset_registry()
    try:
        service = NodeRuntimeService()
        vyos = service.enrich_node("lab-1", 1, {"id": 1, "type": "qemu", "template": "vyos"})
        assert vyos["config_capabilities"] == {"save": "console", "snapshot": "disk", "checkpoint": "none"}
        gone = service.enrich_node("lab-1", 2, {"id": 2, "type": "qemu", "template": "deleted-template"})
        assert gone["config_capabilities"] == NONE_AXES
    finally:
        NodeRuntimeService.reset_registry()


def test_startup_capability_reports_declared_axes_and_reasons(monkeypatch, tmp_path):
    settings = SimpleNamespace(
        TEMPLATES_DIR=BUILTIN_TEMPLATES,
        USER_TEMPLATES_DIR=None,
        IMAGES_DIR=tmp_path,
        CONSOLE_SNIPPETS_ENABLED=True,
    )
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.lab_startup_config.get_settings", lambda: settings)
    lab_data = {
        "nodes": {
            "1": {"id": 1, "type": "qemu", "template": "vyos", "image": "vyos-1.4"},
            "2": {"id": 2, "type": "iol", "template": "iol", "image": "iol-l3"},
        }
    }
    service = startup.StartupConfigService()
    vyos = service.capability(lab_file=tmp_path / "lab.json", lab_id="lab-1", lab_data=lab_data, node_id=1, username="admin")
    assert vyos["supported"] is False
    assert vyos["reason"] == "startup_config_unsupported"
    assert vyos["config"] == {"save": "console", "snapshot": "disk", "checkpoint": "none"}
    assert vyos["config_reasons"] == {"save": None, "snapshot": None, "checkpoint": "checkpoint_engine_pending"}

    iol = service.capability(lab_file=tmp_path / "lab.json", lab_id="lab-1", lab_data=lab_data, node_id=2, username="admin")
    assert iol["config"] == {"save": "native-nvram", "snapshot": "nvram", "checkpoint": "none"}
    parsed = StartupCapability.model_validate(vyos)
    assert parsed.config["snapshot"] == "disk"
