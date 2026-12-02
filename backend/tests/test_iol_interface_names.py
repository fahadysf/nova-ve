# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""#580: IOL interfaces carry the names the device shows, ``e{bay}/{unit}``.

Covers the ``{bay}`` / ``{unit}`` placeholders and ``ports_per_bay`` of the
interface naming renderer, their validation, the shipped IOL template, the
paths that name new nodes (create from template, lab build), and the resize
that must name added interfaces like the node's existing ones.
"""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.routers.labs import (
    _build_node_payload,
    _default_interfaces,
    _resize_interfaces,
    _resize_node_interfaces,
    update_node,
)
from app.schemas.node import NodeCreate, NodeUpdate
from app.services import lab_build_nodes
from app.services.lab_build_nodes import BuildNode, build_nodes
from app.services.lab_service import _empty_lab_json
from app.services.template_service import (
    TemplateError,
    TemplateService,
    _paired_child_iface_names,
    _validate_interface_naming,
    render_interface_name,
)
from tests.test_interface_label_convention import REPO_ROOT, real_templates_service, template_settings  # noqa: F401
from tests.test_lab_routes import patched_route_settings, route_settings  # noqa: F401

IOL_NAMES = ["e0/0", "e0/1", "e0/2", "e0/3", "e1/0", "e1/1", "e1/2", "e1/3"]


class TestBayUnitPlaceholders:
    def test_default_four_ports_per_bay(self):
        assert [render_interface_name("e{bay}/{unit}", i) for i in range(8)] == IOL_NAMES

    def test_ports_per_bay_sets_the_bay_width(self):
        names = [render_interface_name("e{bay}/{unit}", i, 2) for i in range(5)]
        assert names == ["e0/0", "e0/1", "e1/0", "e1/1", "e2/0"]

    def test_one_port_per_bay(self):
        assert [render_interface_name("s{bay}/{unit}", i, 1) for i in range(3)] == ["s0/0", "s1/0", "s2/0"]

    def test_fixed_leading_names_do_not_shift_the_trailing_numbering(self):
        # Relative numbering, like {n}: the trailing entry counts from its first interface.
        names = [render_interface_name("Ma0,Et{bay}/{unit}", i) for i in range(6)]
        assert names == ["Ma0", "Et0/0", "Et0/1", "Et0/2", "Et0/3", "Et1/0"]

    def test_mixed_with_the_other_placeholders(self):
        assert render_interface_name("x{n}-{port}-{slot}-{bay}.{unit}", 5) == "x5-6-5-1.1"

    def test_existing_placeholders_ignore_ports_per_bay(self):
        for fmt in ("eth{n}", "Gi{port}", "Gi0/{slot}", "Ma0,Gi0/{n}"):
            assert [render_interface_name(fmt, i, 16) for i in range(5)] == [
                render_interface_name(fmt, i) for i in range(5)
            ]
        assert render_interface_name("eth{n}", 3) == "eth3"
        assert render_interface_name("Gi{port}", 3) == "Gi4"

    @pytest.mark.parametrize("bad", [0, -1, 65, True, "4", 4.0, None])
    def test_renderer_rejects_a_bad_bay_width(self, bad):
        with pytest.raises(ValueError, match="ports_per_bay"):
            render_interface_name("e{bay}/{unit}", 0, bad)


class TestValidation:
    def test_bay_and_unit_alone_count_as_placeholders(self):
        assert _validate_interface_naming({"format": "e{bay}/{unit}"}, "t.yml") == {"format": "e{bay}/{unit}"}
        assert _validate_interface_naming({"format": "u{unit}"}, "t.yml") == {"format": "u{unit}"}

    def test_ports_per_bay_is_kept_beside_a_string_format(self):
        result = _validate_interface_naming({"format": "e{bay}/{unit}", "ports_per_bay": 8}, "t.yml")
        assert result == {"format": "e{bay}/{unit}", "ports_per_bay": 8}

    def test_ports_per_bay_is_kept_beside_a_list_format(self):
        result = _validate_interface_naming({"format": ["Ma0", "Et{bay}/{unit}"], "ports_per_bay": 2}, "t.yml")
        assert result == {"format": "Ma0,Et{bay}/{unit}", "ports_per_bay": 2}

    @pytest.mark.parametrize("value", [1, 4, 64])
    def test_ports_per_bay_bounds_are_inclusive(self, value):
        result = _validate_interface_naming({"format": "e{bay}/{unit}", "ports_per_bay": value}, "t.yml")
        assert result["ports_per_bay"] == value

    @pytest.mark.parametrize("bad", [0, -4, 65, True, "4", 4.5, None])
    def test_bad_ports_per_bay_is_rejected(self, bad):
        with pytest.raises(TemplateError, match="ports_per_bay.*integer from 1 to 64"):
            _validate_interface_naming({"format": "e{bay}/{unit}", "ports_per_bay": bad}, "t.yml")

    def test_ports_per_bay_needs_a_format(self):
        with pytest.raises(TemplateError, match="only valid with 'format'"):
            _validate_interface_naming({"explicit": ["a", "b"], "ports_per_bay": 4}, "t.yml")

    def test_a_placeholder_in_a_fixed_list_entry_is_still_rejected(self):
        with pytest.raises(TemplateError, match="only the last list entry"):
            _validate_interface_naming({"format": ["Ma{bay}", "Et{unit}"]}, "t.yml")

    def test_a_format_without_any_placeholder_is_still_rejected(self):
        with pytest.raises(TemplateError, match="must contain at least one of"):
            _validate_interface_naming({"format": "loopback", "ports_per_bay": 4}, "t.yml")

    def test_the_paired_child_predictor_uses_the_bay_width(self):
        child = {"ethernet": 5, "interface_naming": {"format": "e{bay}/{unit}", "ports_per_bay": 2}}
        assert _paired_child_iface_names(child) == ["e0/0", "e0/1", "e1/0", "e1/1", "e2/0"]


class TestShippedIolTemplate:
    def test_the_template_names_ports_like_the_device(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        assert naming == {"format": "e{bay}/{unit}", "ports_per_bay": 4}
        assert [i["name"] for i in _default_interfaces("iol", 8, template_interface_naming=naming)] == IOL_NAMES

    def test_names_follow_the_runtime_bay_and_unit_split(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        for index in range(64):
            # runtime/iol.py writes NETMAP with bay = index // 4, unit = index % 4.
            assert render_interface_name(naming["format"], index, naming["ports_per_bay"]) == (
                f"e{index // 4}/{index % 4}"
            )

    def test_the_other_device_templates_are_unchanged(self, real_templates_service):
        for template_type in ("dynamips", "docker"):
            for key, template in real_templates_service.list_templates(template_type).items():
                naming = template.get("interface_naming") or {}
                assert "ports_per_bay" not in naming, key
                assert "{bay}" not in str(naming) and "{unit}" not in str(naming), key


class TestNewNodesGetDeviceNames:
    def test_create_from_template_names_the_interfaces(self, real_templates_service):
        template = real_templates_service.get_template("iol", "iol")
        request = NodeCreate(name="r1", type="iol", template="iol", image="i86bi-linux-l3.bin", ethernet=8)
        payload = _build_node_payload(node_id=1, request=request, template=template, name="r1", left=0, top=0)
        assert [i["name"] for i in payload["interfaces"]] == IOL_NAMES
        assert [i["index"] for i in payload["interfaces"]] == list(range(8))

    def test_a_node_scheme_still_wins_and_uses_four_ports_per_bay(self, real_templates_service):
        template = real_templates_service.get_template("iol", "iol")
        request = NodeCreate(
            name="r1", type="iol", template="iol", image="x.bin", ethernet=6,
            interface_naming_scheme="Ethernet{bay}/{unit}",
        )
        payload = _build_node_payload(node_id=1, request=request, template=template, name="r1", left=0, top=0)
        assert [i["name"] for i in payload["interfaces"]][-2:] == ["Ethernet1/0", "Ethernet1/1"]

    def test_the_lab_build_api_names_the_interfaces(self, real_templates_service, monkeypatch):
        monkeypatch.setattr(
            "app.services.template_service.TemplateService.validate_node_request",
            lambda self, template_type, key, image: self.get_template(template_type, key),
        )
        monkeypatch.setattr(lab_build_nodes, "_validate_media", lambda *args: None)
        data = _empty_lab_json("lab", {})
        refs = build_nodes(data, [
            BuildNode(ref="r1", name="r1", type="iol", template="iol", image="x.bin", ethernet=6,
                      interfaces=[{"index": 5, "planned_mac": "02:00:00:00:00:01"}]),
        ])
        interfaces = data["nodes"][str(refs["r1"])]["interfaces"]
        assert [i["name"] for i in interfaces] == IOL_NAMES[:6]
        assert interfaces[5]["planned_mac"] == "02:00:00:00:00:01"


class TestResize:
    def test_added_interfaces_continue_the_template_naming(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        existing = _default_interfaces("iol", 4, template_interface_naming=naming)
        existing[1]["network_id"] = 7
        grown = _resize_interfaces(existing, "iol", 8, template_interface_naming=naming)
        assert [i["name"] for i in grown] == IOL_NAMES
        assert grown[1]["network_id"] == 7

    def test_shrinking_keeps_the_stored_names(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        existing = _default_interfaces("iol", 8, template_interface_naming=naming)
        assert [i["name"] for i in _resize_interfaces(existing, "iol", 3, template_interface_naming=naming)] == IOL_NAMES[:3]

    def test_a_legacy_eth_node_keeps_eth_names_when_grown(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        legacy = _default_interfaces("iol", 4)
        assert [i["name"] for i in legacy] == ["eth0", "eth1", "eth2", "eth3"]
        grown = _resize_interfaces(legacy, "iol", 6, template_interface_naming=naming)
        assert [i["name"] for i in grown] == ["eth0", "eth1", "eth2", "eth3", "eth4", "eth5"]

    def test_a_renamed_interface_does_not_make_the_node_legacy(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        existing = _default_interfaces("iol", 2, template_interface_naming=naming)
        existing[0]["name"] = "uplink"
        grown = _resize_interfaces(existing, "iol", 4, template_interface_naming=naming)
        assert [i["name"] for i in grown] == ["uplink", "e0/1", "e0/2", "e0/3"]

    def test_a_node_scheme_names_the_added_interfaces(self):
        existing = _default_interfaces("qemu", 2, interface_naming_scheme="Gi{port}")
        grown = _resize_interfaces(existing, "qemu", 3, interface_naming_scheme="Gi{port}")
        assert [i["name"] for i in grown] == ["Gi1", "Gi2", "Gi3"]

    def test_the_stored_node_resize_reads_its_own_template(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        node = {
            "type": "iol", "template": "iol", "ethernet": 6,
            "interfaces": _default_interfaces("iol", 4, template_interface_naming=naming),
        }
        assert [i["name"] for i in _resize_node_interfaces(node)] == IOL_NAMES[:6]

    def test_the_stored_node_resize_follows_the_node_scheme(self, real_templates_service):
        node = {
            "type": "iol", "template": "iol", "ethernet": 6, "interface_naming_scheme": "Ethernet{bay}/{unit}",
            "interfaces": _default_interfaces("iol", 4, interface_naming_scheme="Ethernet{bay}/{unit}"),
        }
        assert [i["name"] for i in _resize_node_interfaces(node)][-2:] == ["Ethernet1/0", "Ethernet1/1"]

    def test_a_deleted_template_falls_back_to_eth(self, real_templates_service):
        node = {
            "type": "iol", "template": "gone", "ethernet": 3,
            "interfaces": [{"index": 0, "name": "e0/0", "network_id": 0}],
        }
        assert [i["name"] for i in _resize_node_interfaces(node)] == ["e0/0", "eth1", "eth2"]

    def test_a_template_whose_own_first_names_are_eth_is_not_legacy(self):
        # vtedge-style naming: ``eth0`` is a real template name, not a legacy one.
        naming = {"format": "eth0,ge0/{n}"}
        existing = _default_interfaces("qemu", 1, template_interface_naming=naming)
        assert [i["name"] for i in existing] == ["eth0"]
        grown = _resize_interfaces(existing, "qemu", 3, template_interface_naming=naming)
        assert [i["name"] for i in grown] == ["eth0", "ge0/0", "ge0/1"]

    def test_a_node_with_eth_names_the_template_would_change_is_legacy(self):
        naming = {"format": "eth0,ge0/{n}"}
        legacy = _default_interfaces("qemu", 2)
        grown = _resize_interfaces(legacy, "qemu", 3, template_interface_naming=naming)
        assert [i["name"] for i in grown] == ["eth0", "eth1", "eth2"]

    def test_a_one_interface_legacy_iol_node_stays_eth(self, real_templates_service):
        naming = real_templates_service.get_template("iol", "iol").interface_naming
        grown = _resize_interfaces(_default_interfaces("iol", 1), "iol", 3, template_interface_naming=naming)
        assert [i["name"] for i in grown] == ["eth0", "eth1", "eth2"]


class TestBlankNodeScheme:
    @pytest.mark.parametrize("blank", ["", "   "])
    def test_a_blank_scheme_falls_back_to_the_template_on_creation(self, blank):
        names = _default_interfaces(
            "iol", 3, interface_naming_scheme=blank, template_interface_naming={"format": "e{bay}/{unit}"}
        )
        assert [i["name"] for i in names] == ["e0/0", "e0/1", "e0/2"]

    def test_a_blank_stored_scheme_falls_back_to_the_template_on_growth(self):
        node = {
            "type": "qemu", "template": "gone", "ethernet": 3, "interface_naming_scheme": "",
            "interfaces": [{"index": 0, "name": "x0", "network_id": 0}],
        }
        assert [i["name"] for i in _resize_node_interfaces(node)] == ["x0", "eth1", "eth2"]
        with_template = _resize_interfaces(
            node["interfaces"], "qemu", 3, "", {"format": "Gi{port}"}
        )
        assert [i["name"] for i in with_template] == ["x0", "Gi2", "Gi3"]

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_the_schemas_normalise_a_blank_scheme_to_none(self, blank):
        assert NodeUpdate(interface_naming_scheme=blank).interface_naming_scheme is None
        request = NodeCreate(name="r", type="iol", template="iol", image="x", interface_naming_scheme=blank)
        assert request.interface_naming_scheme is None
        assert NodeUpdate(interface_naming_scheme=" Gi{port} ").interface_naming_scheme == "Gi{port}"


class TestShadowTemplates:
    @pytest.fixture()
    def shadow(self, template_settings, monkeypatch):
        builtin = template_settings.TEMPLATES_DIR
        shutil.copytree(REPO_ROOT / "backend" / "templates" / "iol", builtin / "iol")
        template_settings.USER_TEMPLATES_DIR = template_settings.LABS_DIR.parent / "user-templates"
        (template_settings.USER_TEMPLATES_DIR / "iol").mkdir(parents=True)
        monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)
        return template_settings.USER_TEMPLATES_DIR / "iol" / "iol.yml"

    OVERRIDE = "type: iol\nname: IOL (mine)\nram: 2048\nethernet: 4\nconsole_type: telnet\n"

    def test_an_override_without_naming_inherits_the_builtin_naming(self, shadow):
        shadow.write_text(self.OVERRIDE)
        template = TemplateService().get_template("iol", "iol")
        assert template.name == "IOL (mine)"
        assert template.interface_naming == {"format": "e{bay}/{unit}", "ports_per_bay": 4}
        names = _default_interfaces("iol", 5, template_interface_naming=template.interface_naming)
        assert [i["name"] for i in names] == IOL_NAMES[:5]

    def test_an_explicit_naming_wins_over_the_builtin(self, shadow):
        shadow.write_text(self.OVERRIDE + "interface_naming:\n  format: 'Gi{port}'\n")
        assert TemplateService().get_template("iol", "iol").interface_naming == {"format": "Gi{port}"}

    def test_an_explicit_null_naming_opts_out(self, shadow):
        shadow.write_text(self.OVERRIDE + "interface_naming:\n")
        assert TemplateService().get_template("iol", "iol").interface_naming is None


class TestUpdateNodeGrowth:
    @pytest.mark.asyncio
    async def test_raising_ethernet_through_the_node_route_continues_the_device_names(
        self, patched_route_settings
    ):
        shutil.copytree(REPO_ROOT / "backend" / "templates" / "iol", patched_route_settings.TEMPLATES_DIR / "iol")
        lab = patched_route_settings.LABS_DIR / "iol-grow.json"
        names = IOL_NAMES[:4]
        lab.write_text(json.dumps({
            "schema": 2, "id": "iolgrow", "meta": {"name": "iol-grow"},
            "viewport": {"x": 0, "y": 0, "zoom": 1.0},
            "nodes": {"1": {
                "id": 1, "name": "r1", "type": "iol", "template": "iol", "image": "x.bin", "cpu": 1, "ram": 1024,
                "ethernet": 4, "console": "telnet", "delay": 0, "extras": {}, "icon": "Router.png",
                "left": 1, "top": 1, "status": 0,
                "interfaces": [{"index": i, "name": n, "network_id": 0} for i, n in enumerate(names)],
            }},
            "networks": {}, "links": [], "defaults": {"link_style": "orthogonal"},
        }))
        response = await update_node(
            "iol-grow.json", 1, request=NodeUpdate(ethernet=6),
            current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
        )
        assert response["code"] == 200, response
        stored = json.loads(lab.read_text())["nodes"]["1"]["interfaces"]
        assert [i["name"] for i in stored] == IOL_NAMES[:6]
