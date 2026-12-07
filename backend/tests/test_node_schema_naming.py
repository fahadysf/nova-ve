"""Tests for US-105 — node-type-aware interface naming (schema + router layer)."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.routers.labs import _default_interfaces, _resize_interfaces
from app.schemas.node import (
    MGMT_MODES,
    NodeBase,
    NodeBatchCreate,
    NodeCreate,
    NodeFromTemplate,
    NodeUpdate,
    resolve_mgmt_host_cidr,
    validate_mgmt_dhcp_target,
)
from app.services.template_service import (
    TemplateError,
    _validate_interface_naming,
    render_interface_name,
)


# ---------------------------------------------------------------------------
# render_interface_name unit tests
# ---------------------------------------------------------------------------

class TestRenderInterfaceName:
    def test_n_placeholder_zero_based(self):
        assert render_interface_name("eth{n}", 0) == "eth0"
        assert render_interface_name("eth{n}", 3) == "eth3"

    def test_slot_alias_for_n(self):
        assert render_interface_name("Gi0/{slot}", 2) == "Gi0/2"

    def test_port_placeholder_one_based(self):
        assert render_interface_name("Gi{port}", 0) == "Gi1"
        assert render_interface_name("Gi{port}", 3) == "Gi4"

    def test_combined_placeholders(self):
        # Unlikely but supported — both {n} and {port} in same format
        assert render_interface_name("{n}-{port}", 0) == "0-1"

    def test_no_placeholder_passthrough(self):
        # A format without any placeholder is valid (already caught by _validate_interface_naming)
        # but render_interface_name doesn't add extra validation — it just returns the string.
        assert render_interface_name("loopback", 5) == "loopback"


# ---------------------------------------------------------------------------
# _default_interfaces priority tests
# ---------------------------------------------------------------------------

class TestDefaultInterfaces:
    def test_fallback_qemu_no_scheme(self):
        ifaces = _default_interfaces("qemu", 3)
        assert [i["name"] for i in ifaces] == ["eth0", "eth1", "eth2"]

    def test_fallback_docker_no_scheme(self):
        ifaces = _default_interfaces("docker", 2)
        assert [i["name"] for i in ifaces] == ["eth0", "eth1"]

    def test_node_scheme_overrides_fallback(self):
        ifaces = _default_interfaces("qemu", 3, interface_naming_scheme="xe-0/0/{n}")
        assert [i["name"] for i in ifaces] == ["xe-0/0/0", "xe-0/0/1", "xe-0/0/2"]

    def test_node_scheme_overrides_template(self):
        ifaces = _default_interfaces(
            "qemu",
            2,
            interface_naming_scheme="eth{n}",
            template_interface_naming={"format": "Gi{port}"},
        )
        assert [i["name"] for i in ifaces] == ["eth0", "eth1"]

    def test_template_format_used_when_no_node_scheme(self):
        ifaces = _default_interfaces(
            "qemu",
            3,
            interface_naming_scheme=None,
            template_interface_naming={"format": "Gi{port}"},
        )
        assert [i["name"] for i in ifaces] == ["Gi1", "Gi2", "Gi3"]

    def test_template_explicit_names_fall_back_for_extra_ports(self):
        ifaces = _default_interfaces(
            "qemu",
            3,
            template_interface_naming={"explicit": ["fa0/0", "fa0/1"]},
        )
        assert [i["name"] for i in ifaces] == ["fa0/0", "fa0/1", "eth2"]

    def test_resize_preserves_saved_qemu_names(self):
        ifaces = _resize_interfaces([{"name": "Gi1", "network_id": 7}], "qemu", 2)
        assert [i["name"] for i in ifaces] == ["Gi1", "eth1"]
        assert ifaces[0]["network_id"] == 7

    def test_interface_structure(self):
        ifaces = _default_interfaces("docker", 1)
        assert ifaces[0] == {
            "index": 0,
            "name": "eth0",
            "planned_mac": None,
            "port_position": None,
            "network_id": 0,
        }

    def test_zero_count(self):
        assert _default_interfaces("qemu", 0) == []


# ---------------------------------------------------------------------------
# NodeBase / NodeCreate / NodeBatchCreate — model_validator tests
# ---------------------------------------------------------------------------

def _make_node_base(**kwargs):
    defaults = dict(
        id=1,
        name="n1",
        type="docker",
        template="alpine",
        image="alpine:latest",
        console="telnet",
    )
    defaults.update(kwargs)
    return NodeBase(**defaults)


class TestNodeBaseValidator:
    def test_docker_none_scheme_accepted(self):
        node = _make_node_base(type="docker", interface_naming_scheme=None)
        assert node.interface_naming_scheme is None

    def test_docker_eth_n_scheme_accepted(self):
        node = _make_node_base(type="docker", interface_naming_scheme="eth{n}")
        assert node.interface_naming_scheme == "eth{n}"

    def test_docker_custom_scheme_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            _make_node_base(type="docker", interface_naming_scheme="Gi{port}")
        assert "Docker nodes use eth{n} naming" in str(exc_info.value)

    def test_qemu_any_scheme_accepted(self):
        node = _make_node_base(type="qemu", interface_naming_scheme="xe-0/0/{n}")
        assert node.interface_naming_scheme == "xe-0/0/{n}"

    def test_iol_any_scheme_accepted(self):
        node = _make_node_base(type="iol", interface_naming_scheme="Gi{port}")
        assert node.interface_naming_scheme == "Gi{port}"

    def test_default_is_none(self):
        node = _make_node_base(type="qemu")
        assert node.interface_naming_scheme is None


class TestNodeCreateValidator:
    def test_docker_rejects_custom_scheme(self):
        with pytest.raises(ValidationError) as exc_info:
            NodeCreate(
                name="n1",
                type="docker",
                template="alpine",
                image="alpine:latest",
                interface_naming_scheme="Gi{port}",
            )
        assert "Docker nodes use eth{n} naming" in str(exc_info.value)

    def test_docker_accepts_eth_n(self):
        nc = NodeCreate(
            name="n1",
            type="docker",
            template="alpine",
            image="alpine:latest",
            interface_naming_scheme="eth{n}",
        )
        assert nc.interface_naming_scheme == "eth{n}"

    def test_qemu_accepts_arbitrary_scheme(self):
        nc = NodeCreate(
            name="n1",
            type="qemu",
            template="vyos",
            image="vyos-1.4",
            interface_naming_scheme="eth{n}",
        )
        assert nc.interface_naming_scheme == "eth{n}"

    @pytest.mark.parametrize("console_mode", ["telnet", "vnc", "rdp", "ssh", "http", "https"])
    def test_qemu_accepts_all_six_consoles(self, console_mode):
        nc = NodeCreate(
            name="n1",
            type="qemu",
            template="win",
            image="win",
            console=console_mode,
        )
        assert nc.console == console_mode

    def test_docker_accepts_rdp_console(self):
        nc = NodeCreate(
            name="rdp-container",
            type="docker",
            template="docker",
            image="example/rdp:latest",
            console="rdp",
        )
        assert nc.console == "rdp"


class TestNodeBatchCreateValidator:
    def test_docker_rejects_custom_scheme(self):
        with pytest.raises(ValidationError) as exc_info:
            NodeBatchCreate(
                name_prefix="R",
                type="docker",
                template="alpine",
                image="alpine:latest",
                interface_naming_scheme="Gi{n}",
            )
        assert "Docker nodes use eth{n} naming" in str(exc_info.value)

    def test_qemu_accepts_scheme(self):
        nb = NodeBatchCreate(
            name_prefix="R",
            type="qemu",
            template="vyos",
            image="vyos-1.4",
            interface_naming_scheme="eth{n}",
        )
        assert nb.interface_naming_scheme == "eth{n}"

    @pytest.mark.parametrize("console_mode", ["telnet", "vnc", "rdp", "ssh", "http", "https"])
    def test_qemu_accepts_all_six_consoles(self, console_mode):
        nb = NodeBatchCreate(
            name_prefix="win",
            type="qemu",
            template="win",
            image="win",
            console=console_mode,
        )
        assert nb.console == console_mode

    def test_docker_accepts_rdp_console(self):
        nb = NodeBatchCreate(
            name_prefix="rdp-container",
            type="docker",
            template="docker",
            image="example/rdp:latest",
            console="rdp",
        )
        assert nb.console == "rdp"


class TestNodeFromTemplateValidator:
    @pytest.mark.parametrize("console_mode", ["telnet", "vnc", "rdp", "ssh", "http", "https"])
    def test_qemu_accepts_all_six_console_overrides(self, console_mode):
        request = NodeFromTemplate(
            template_type="qemu",
            template_key="win",
            name="win",
            image="win",
            console=console_mode,
        )
        assert request.console == console_mode

    def test_docker_accepts_rdp_console_override(self):
        request = NodeFromTemplate(
            template_type="docker",
            template_key="docker",
            name="rdp-container",
            image="example/rdp:latest",
            console="rdp",
        )
        assert request.console == "rdp"

    def test_iol_rejects_ssh_console_override(self):
        with pytest.raises(ValidationError) as exc_info:
            NodeFromTemplate(
                template_type="iol",
                template_key="iol",
                name="iol-1",
                image="i86bi.bin",
                console="ssh",
            )
        assert "Console mode 'ssh' is not supported for iol nodes" in str(exc_info.value)


class TestNodeExtrasValidation:
    def test_rejects_invalid_rdp_security(self):
        with pytest.raises(ValidationError, match="rdp_security"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="win",
                image="win",
                extras={"rdp_security": "bogus"},
            )

    def test_rejects_port_forward_target_port_zero(self):
        with pytest.raises(ValidationError, match="target_port"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={"port_forwards": [{"protocol": "tcp", "host_port": 0, "target_port": 0}]},
            )

    def test_rejects_port_forward_privileged_host_port(self):
        with pytest.raises(ValidationError, match="host_port"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={"port_forwards": [{"protocol": "tcp", "host_port": 80, "target_port": 80}]},
            )

    def test_rejects_more_than_32_port_forwards(self):
        rules = [
            {"id": f"r{i}", "protocol": "tcp", "host_port": 0, "target_port": 8000 + i}
            for i in range(33)
        ]
        with pytest.raises(ValidationError, match="32"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={"port_forwards": rules},
            )

    def test_rejects_duplicate_console_role_and_udp_console_role(self):
        with pytest.raises(ValidationError, match="console_role"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={
                    "port_forwards": [
                        {"protocol": "tcp", "host_port": 0, "target_port": 22, "console_role": "primary"},
                        {"protocol": "tcp", "host_port": 0, "target_port": 2222, "console_role": "primary"},
                    ]
                },
            )
        with pytest.raises(ValidationError, match="tcp"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={
                    "port_forwards": [
                        {"protocol": "udp", "host_port": 0, "target_port": 22, "console_role": "primary"},
                    ]
                },
            )

    def test_rejects_mgmt_nic_position_first_when_ethernet_zero(self):
        with pytest.raises(ValidationError, match="ethernet"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                ethernet=0,
                extras={"mgmt_access": "true", "mgmt_nic_position": "first"},
            )

    def test_rejects_qemu_loopback_target_ip(self):
        with pytest.raises(ValidationError, match="target_ip"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={
                    "port_forwards": [
                        {"protocol": "tcp", "host_port": 0, "target_port": 22, "target_ip": "127.0.0.1"}
                    ]
                },
            )

    def test_omitted_ethernet_allows_mgmt_nic_index_for_template_resolution(self):
        nc = NodeCreate(
            name="n1",
            type="qemu",
            template="linux",
            image="linux",
            extras={"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": 3},
        )
        assert nc.extras["mgmt_nic_index"] == 3

    @pytest.mark.parametrize("bad_val", [True, False, 1.5])
    def test_rejects_bool_and_float_for_ports_and_mgmt_nic_index(self, bad_val):
        with pytest.raises(ValidationError):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={"port_forwards": [{"protocol": "tcp", "host_port": bad_val, "target_port": 22}]},
            )
        with pytest.raises(ValidationError):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={"port_forwards": [{"protocol": "tcp", "host_port": 0, "target_port": bad_val}]},
            )
        with pytest.raises(ValidationError):
            NodeCreate(
                name="n1",
                type="qemu",
                template="linux",
                image="linux",
                extras={"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": bad_val},
            )

    def test_rejects_empty_rdp_security_and_normalizes_ignore_cert_and_port_forwards(self):
        with pytest.raises(ValidationError, match="rdp_security"):
            NodeCreate(
                name="n1",
                type="qemu",
                template="win",
                image="win",
                extras={"rdp_security": ""},
            )
        nc = NodeCreate(
            name="n1",
            type="qemu",
            template="win",
            image="win",
            extras={
                "rdp_ignore_cert": False,
                "port_forwards": [{"protocol": "tcp", "host_port": 0, "target_port": 3389, "target_ip": " 10.0.0.2 "}],
            },
        )
        assert nc.extras["rdp_ignore_cert"] == "false"
        assert nc.extras["port_forwards"][0]["target_ip"] == "10.0.0.2"

    def test_node_update_allows_docker_loopback_target_ip(self):
        upd = NodeUpdate(
            extras={
                "port_forwards": [
                    {"protocol": "tcp", "host_port": 0, "target_port": 8080, "target_ip": "127.0.0.1"}
                ]
            }
        )
        assert upd.extras["port_forwards"][0]["target_ip"] == "127.0.0.1"

    def test_oob_mgmt_mode_static_and_dhcp_server_validation_and_normalization(self):
        assert MGMT_MODES == frozenset({"dhcp_client", "dhcp_server", "static"})
        assert resolve_mgmt_host_cidr("192.168.1.99/24") == ("192.168.1.99/24", "192.168.1.99", "192.168.1.1/24")
        assert resolve_mgmt_host_cidr("192.168.1.1/24") == ("192.168.1.1/24", "192.168.1.1", "192.168.1.254/24")
        assert resolve_mgmt_host_cidr("10.0.0.1/30") == ("10.0.0.1/30", "10.0.0.1", "10.0.0.2/30")
        assert resolve_mgmt_host_cidr("10.0.0.2/30") == ("10.0.0.2/30", "10.0.0.2", "10.0.0.1/30")
        assert resolve_mgmt_host_cidr("192.168.1.99/24", "192.168.1.50") == (
            "192.168.1.99/24",
            "192.168.1.99",
            "192.168.1.50/24",
        )
        assert resolve_mgmt_host_cidr("1.0.0.1/1") == ("1.0.0.1/1", "1.0.0.1", "1.0.0.0/1")
        assert resolve_mgmt_host_cidr("128.0.0.1/1") == ("128.0.0.1/1", "128.0.0.1", "128.0.0.2/1")
        assert resolve_mgmt_host_cidr("128.0.0.2/1") == ("128.0.0.2/1", "128.0.0.2", "128.0.0.1/1")
        assert resolve_mgmt_host_cidr("126.255.255.254/1") == (
            "126.255.255.254/1",
            "126.255.255.254",
            "1.0.0.0/1",
        )
        assert validate_mgmt_dhcp_target("") == "gateway"
        assert validate_mgmt_dhcp_target("GATEWAY") == "gateway"
        assert validate_mgmt_dhcp_target(" 10.10.20.1 ") == "10.10.20.1"

        for bad_cidr in (
            "",
            "192.168.1.99",
            "192.168.1.0/24",
            "192.168.1.255/24",
            "192.168.1.1/31",
            "192.168.1.1/32",
            "127.0.0.1/24",
            "169.254.1.2/16",
            "224.0.0.1/24",
            "0.0.0.1/24",
            "240.0.0.1/24",
        ):
            with pytest.raises(ValueError):
                resolve_mgmt_host_cidr(bad_cidr)

        for bad_host in ("192.168.1.99", "192.168.1.0", "192.168.1.255", "192.168.2.1", "not-ip"):
            with pytest.raises(ValueError):
                resolve_mgmt_host_cidr("192.168.1.99/24", bad_host)

        for bad_target in ("127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "255.255.255.255", "240.0.0.1", "bad"):
            with pytest.raises(ValueError):
                validate_mgmt_dhcp_target(bad_target)

        nc = NodeCreate(
            name="fad",
            type="qemu",
            template="fortiadc",
            image="fortiadc",
            extras={
                "mgmt_access": "true",
                "mgmt_mode": " STATIC ",
                "mgmt_static_cidr": " 192.168.1.99/24 ",
                "mgmt_host_ip": " 192.168.1.50 ",
            },
        )
        assert nc.extras["mgmt_mode"] == "static"
        assert nc.extras["mgmt_static_cidr"] == "192.168.1.99/24"
        assert nc.extras["mgmt_host_ip"] == "192.168.1.50"

        with pytest.raises(ValidationError, match="mgmt_mode"):
            NodeCreate(
                name="d1",
                type="docker",
                template="alpine",
                image="alpine",
                extras={"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.99/24"},
            )
        with pytest.raises(ValidationError, match="mgmt_mode"):
            NodeCreate(
                name="d2",
                type="docker",
                template="alpine",
                image="alpine",
                extras={"mgmt_access": "false", "mgmt_mode": "dhcp_server"},
            )

        upd = NodeUpdate(
            extras={
                "mgmt_access": "true",
                "mgmt_mode": "static",
                "mgmt_static_cidr": "192.168.1.99/24",
            }
        )
        assert upd.extras["mgmt_mode"] == "static"
        upd_ws = NodeUpdate(
            extras={
                "mgmt_access": "true",
                "mgmt_mode": "static",
                "mgmt_static_cidr": "192.168.1.99/24",
                "mgmt_host_ip": "   ",
            }
        )
        assert upd_ws.extras["mgmt_host_ip"] == ""

    def test_from_template_and_batch_create_oob_three_modes_validation(self):
        nft = NodeFromTemplate(
            template_type="qemu",
            template_key="fortiadc",
            name="fad-1",
            image="fortiadc",
            extras={
                "mgmt_access": "true",
                "mgmt_mode": "static",
                "mgmt_static_cidr": "192.168.1.99/24",
                "mgmt_host_ip": "  ",
            },
        )
        assert nft.extras["mgmt_host_ip"] == ""

        nbc = NodeBatchCreate(
            name_prefix="fad",
            count=2,
            type="qemu",
            template="fortiadc",
            image="fortiadc",
            extras={
                "mgmt_access": "true",
                "mgmt_mode": "dhcp_server",
                "mgmt_dhcp_target": " 10.10.0.1 ",
            },
        )
        assert nbc.extras["mgmt_dhcp_target"] == "10.10.0.1"

        with pytest.raises(ValidationError, match="mgmt_mode"):
            NodeFromTemplate(
                template_type="docker",
                template_key="alpine",
                name="d-ft",
                image="alpine",
                extras={"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.99/24"},
            )

        with pytest.raises(ValidationError, match="mgmt_mode"):
            NodeBatchCreate(
                name_prefix="d",
                count=2,
                type="docker",
                template="alpine",
                image="alpine",
                extras={"mgmt_access": "true", "mgmt_mode": "dhcp_server"},
            )

        disabled = NodeCreate(
            name="q-off",
            type="qemu",
            template="linux",
            image="linux",
            extras={
                "mgmt_access": "false",
                "mgmt_mode": "static",
                "mgmt_static_cidr": "bad-cidr",
                "mgmt_host_ip": "bad-ip",
                "mgmt_dhcp_target": "bad-target",
            },
        )
        assert disabled.extras["mgmt_mode"] == "static"

        with pytest.raises(ValidationError, match="mgmt_static_cidr"):
            NodeCreate(
                name="q-on-bad",
                type="qemu",
                template="linux",
                image="linux",
                extras={"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "bad-cidr"},
            )


# ---------------------------------------------------------------------------
# _validate_interface_naming — list-form 'format' (#179)
# ---------------------------------------------------------------------------

class TestValidateInterfaceNamingFormatList:
    """The YAML ``format`` field accepts either a string (historical shape)
    or a list of fixed names ending in a placeholder entry (#179). Lists
    normalize to a comma-separated string so downstream consumers
    (``render_interface_name``) stay unchanged."""

    def test_string_format_accepted_unchanged(self):
        result = _validate_interface_naming({"format": "eth{n}"}, source="vyos.yml")
        assert result == {"format": "eth{n}"}

    def test_list_format_accepted_and_normalized_to_comma_string(self):
        result = _validate_interface_naming(
            {"format": ["fxp0", "ge-0/0/{n}"]}, source="juniper-vmx.yml"
        )
        assert result == {"format": "fxp0,ge-0/0/{n}"}

    def test_list_format_three_fixed_then_template(self):
        result = _validate_interface_naming(
            {"format": ["mgmt0", "mgmt1", "ge-0/0/{port}"]},
            source="multi-mgmt.yml",
        )
        assert result == {"format": "mgmt0,mgmt1,ge-0/0/{port}"}

    def test_list_format_strips_whitespace_in_items(self):
        result = _validate_interface_naming(
            {"format": [" fxp0 ", "  ge-0/0/{n}  "]}, source="ws.yml"
        )
        assert result == {"format": "fxp0,ge-0/0/{n}"}

    def test_list_format_round_trip_via_render(self):
        normalized = _validate_interface_naming(
            {"format": ["fxp0", "ge-0/0/{n}"]}, source="vmx.yml"
        )["format"]
        assert render_interface_name(normalized, 0) == "fxp0"
        assert render_interface_name(normalized, 1) == "ge-0/0/0"
        assert render_interface_name(normalized, 4) == "ge-0/0/3"

    def test_list_format_empty_list_rejected(self):
        with pytest.raises(TemplateError, match="non-empty list"):
            _validate_interface_naming({"format": []}, source="empty.yml")

    def test_list_format_no_placeholder_anywhere_rejected(self):
        with pytest.raises(TemplateError, match="last list entry must contain"):
            _validate_interface_naming(
                {"format": ["fxp0", "fxp1"]}, source="explicit-only.yml"
            )

    def test_list_format_placeholder_in_non_last_entry_rejected(self):
        with pytest.raises(TemplateError, match="only the last list entry"):
            _validate_interface_naming(
                {"format": ["ge-0/0/{n}", "extra"]}, source="bad-mid.yml"
            )

    def test_list_format_placeholder_in_middle_three_entries_rejected(self):
        with pytest.raises(TemplateError, match="only the last list entry"):
            _validate_interface_naming(
                {"format": ["fxp0", "mgmt{n}", "ge-0/0/{n}"]}, source="bad-mid3.yml"
            )

    def test_list_format_non_string_item_rejected(self):
        with pytest.raises(TemplateError, match="non-empty strings"):
            _validate_interface_naming(
                {"format": ["fxp0", 42]}, source="non-str.yml"
            )

    def test_list_format_blank_item_rejected(self):
        with pytest.raises(TemplateError, match="non-empty strings"):
            _validate_interface_naming(
                {"format": ["fxp0", "   ", "ge-0/0/{n}"]}, source="blank.yml"
            )

    def test_string_format_without_placeholder_rejected(self):
        with pytest.raises(TemplateError, match="must contain at least one of"):
            _validate_interface_naming({"format": "loopback"}, source="bad-str.yml")
