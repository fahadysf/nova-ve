import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.services.lab_build_nodes import BuildNode, BuildPairedNode, build_nodes, validate_build_macs
from app.services.lab_service import _empty_lab_json


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    templates = tmp_path / "templates" / "docker"
    templates.mkdir(parents=True)
    (templates / "router.yml").write_text(
        "type: docker\nname: Test Router\nimage: router:latest\nethernet: 2\n"
        "cpu: 2\nram: 512\nconsole_type: vnc\nsecond_console: telnet\n"
    )
    user = tmp_path / "user"
    user.mkdir()
    settings = SimpleNamespace(TEMPLATES_DIR=templates.parent, IMAGES_DIR=tmp_path / "images",
                               USER_TEMPLATES_DIR=user)
    media = settings.IMAGES_DIR / "qemu" / "test.img"
    media.mkdir(parents=True)
    (media / "hda.qcow2").touch()
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.docker_image_service.DockerImageService.console_hints",
                        lambda self, image, *, strict: None)
    return user


def node(ref="r1", **overrides):
    return BuildNode(**({"ref": ref, "name": ref, "type": "docker", "template": "router",
                         "image": "router:latest", "left": 41, "top": -3} | overrides))


def test_standalone_defaults_overrides_and_interface(catalog):
    data = _empty_lab_json("lab", {})
    mac = "02:00:00:00:AA:BB"
    refs = build_nodes(data, [
        node(extras={"restart_policy": "always"}, interfaces=[{
            "index": 1, "planned_mac": mac, "port_position": {"side": "left", "offset": 0.2}
        }]), node("r2", ethernet=3, second_console=None),
    ])
    first = data["nodes"][str(refs["r1"])]
    assert (first["left"], first["top"], first["cpu"], first["ram"]) == (41, -3, 2, 512)
    assert (first["console"], first["second_console"], first["status"]) == ("vnc", "telnet", 0)
    assert first["extras"]["restart_policy"] == "always"
    assert first["interfaces"][1]["planned_mac"] == mac.lower()
    assert first["interfaces"][1]["port_position"] == {"side": "left", "offset": 0.2}
    second = data["nodes"][str(refs["r2"])]
    assert len(second["interfaces"]) == 3
    assert second["second_console"] is None


@pytest.mark.parametrize("override,problem", [
    ({"image": "missing:latest"}, "not available"),
    ({"extras": {"extra_args": "anything"}}, "unsupported build option"),
    ({"extras": {"restart_policy": "invented"}}, "catalog"),
    ({"interfaces": [{"index": 2}]}, "does not exist"),
])
def test_invalid_node_identifies_ref_and_location(catalog, override, problem):
    with pytest.raises(ValueError, match=r"nodes\[0\] \(r1\).*" + problem):
        build_nodes(_empty_lab_json("lab", {}), [node(**override)])


@pytest.mark.parametrize("override", [
    {"status": 2}, {"interfaces": [{"index": 0, "runtime": {"x": 1}}]},
    {"interfaces": [{"index": 0, "planned_mac": "ff:00:00:00:00:00"}]},
])
def test_unwritable_node_properties_are_rejected(override):
    with pytest.raises(ValidationError):
        node(**override)


def test_paired_appliance_expands_children_and_wiring(catalog):
    (catalog / "appliance.json").write_text(json.dumps({
        "name": "Appliance", "kind": "paired",
        "nodes": [{"id": key, "image": "test.img", "ethernet": 2} for key in ("a", "b")],
        "links": [{"from_node": "a", "from_iface": "eth0", "to_node": "b", "to_iface": "eth1"}],
    }))
    data = _empty_lab_json("lab", {})
    spec = BuildPairedNode(ref="pair", type="paired", template="appliance", left=100, top=75,
                           name_overrides={"a": "Control"})
    refs = build_nodes(data, [spec])
    a, b = (data["nodes"][str(refs[key])] for key in ("pair.a", "pair.b"))
    assert a["name"] == "Control"
    assert (a["left"], b["left"], b["top"]) == (100, 280, 75)
    assert len(data["networks"]) == 1 and len(data["links"]) == 2
    assert {(link["from"]["node_id"], link["from"]["interface_index"]) for link in data["links"]} == {
        (a["id"], 0), (b["id"], 1),
    }
    a["interfaces"][0]["planned_mac"] = b["interfaces"][1]["planned_mac"] = "02:00:00:00:00:01"
    with pytest.raises(ValueError, match="share MAC"):
        validate_build_macs(data)


def test_pinned_docker_image_must_be_available(catalog, monkeypatch):
    from app.services.docker_image_service import DockerImageError

    def missing(self, image, *, strict):
        assert strict
        raise DockerImageError("missing image")

    monkeypatch.setattr("app.services.docker_image_service.DockerImageService.console_hints", missing)
    with pytest.raises(ValueError, match="cannot verify it is installed locally"):
        build_nodes(_empty_lab_json("lab", {}), [node()])


def test_paired_disk_must_be_present(catalog):
    (catalog / "missing.json").write_text(json.dumps({
        "kind": "paired", "nodes": [{"id": x, "image": "absent"} for x in ("a", "b")],
        "links": [],
    }))
    spec = BuildPairedNode(ref="bad", type="paired", template="missing")
    with pytest.raises(ValueError, match="image 'absent' is not available"):
        build_nodes(_empty_lab_json("lab", {}), [spec])
