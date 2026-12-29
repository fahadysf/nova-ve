from base64 import b64decode
from io import BytesIO
import os
from pathlib import Path
import struct
from types import SimpleNamespace
import subprocess
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import UploadFile

from app.dependencies import get_current_admin, get_current_user
from app.main import app
from app.routers import labs, listing
from app.schemas.node import NodeBatchCreate, NodeCreate, NodeFromTemplate, NodeUpdate
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeService
from app.services.template_service import (
    TemplateError,
    TemplateService,
    _validate_qemu_options,
    qemu_options_problem,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture()
def template_settings(tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    templates_dir = tmp_path / "templates"
    labs_dir.mkdir()
    images_dir.mkdir()
    tmp_dir.mkdir()
    templates_dir.mkdir()
    return SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=templates_dir,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
        SESSION_MAX_AGE=14400,
    )


@pytest.fixture()
def patched_template_settings(monkeypatch, template_settings):
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: template_settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)
    return template_settings


@pytest.fixture()
def prepared_template_data(patched_template_settings):
    _write_text(
        patched_template_settings.TEMPLATES_DIR / "qemu" / "csr.yml",
        """type: qemu
name: Cisco CSR1000v
cpu: 2
ram: 4096
ethernet: 4
console_type: telnet
icon_type: router
cpulimit: 1
""",
    )
    _write_text(
        patched_template_settings.LABS_DIR / "demo.json",
        """{
  "schema": 2,
  "id": "lab-templates",
  "meta": {"name": "demo"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {},
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}""",
    )
    image_dir = patched_template_settings.IMAGES_DIR / "qemu" / "csr1000v"
    image_dir.mkdir(parents=True, exist_ok=True)
    (image_dir / "hda.qcow2").write_text("image")
    return patched_template_settings


@pytest.mark.asyncio
async def test_list_templates_images_and_upload(prepared_template_data):
    current_user = SimpleNamespace(username="admin", role="admin")

    templates_response = await listing.list_templates("qemu", current_user=current_user)
    assert templates_response["code"] == 200
    assert templates_response["data"]["csr"]["ram"] == 4096

    images_response = await listing.list_images("qemu", "csr", current_user=current_user)
    assert images_response["code"] == 200
    assert "csr1000v" in images_response["data"]

    upload_response = await listing.upload_image(
        "qemu",
        "csr",
        image=UploadFile(filename="disk2.qcow2", file=__import__("io").BytesIO(b"qcow2")),
        image_name="csr1000v-alt",
        current_user=current_user,
    )
    assert upload_response["code"] == 200
    assert upload_response["data"]["image"] == "csr1000v-alt"
    assert (prepared_template_data.IMAGES_DIR / "qemu" / "csr1000v-alt" / "disk2.qcow2").exists()

    catalog = TemplateService().build_node_catalog()
    assert catalog["templates"][0]["defaults"]["icon"] == "Router.png"
    assert "Router.png" in catalog["icon_options"]


@pytest.mark.asyncio
async def test_image_upload_copies_bounded_chunks(prepared_template_data):
    class ChunkedImage(BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 1024 * 1024
            return super().read(size)

    contents = b"disk-block" * 150_000
    result = await listing.upload_image(
        "qemu",
        "csr",
        image=UploadFile(filename="hda.qcow2", file=ChunkedImage(contents)),
        image_name="csr-alternate",
        current_user=SimpleNamespace(username="admin", role="admin"),
    )

    assert result["code"] == 200
    assert result["data"]["files"] == ["hda.qcow2"]
    disk = prepared_template_data.IMAGES_DIR / "qemu" / "csr-alternate" / "hda.qcow2"
    assert disk.read_bytes() == contents


@pytest.mark.asyncio
async def test_multipart_image_upload_reports_published_size(prepared_template_data, monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr(listing.audit_service, "record", audit)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_admin,
        lambda: SimpleNamespace(username="admin", role="admin"),
    )
    contents = b"disk-block" * 150_000
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post(
            "/api/list/images/qemu/csr",
            data={"image_name": "csr-alternate"},
            files={"image": ("hda.qcow2", contents, "application/octet-stream")},
        )

    assert response.json()["code"] == 200
    disk = prepared_template_data.IMAGES_DIR / "qemu" / "csr-alternate" / "hda.qcow2"
    assert disk.read_bytes() == contents
    assert audit.await_args.kwargs["detail"]["bytes"] == len(contents)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [True, False])
async def test_image_upload_failure_preserves_existing_file(prepared_template_data, existing):
    class InterruptedImage(BytesIO):
        def read(self, size=-1):
            if self.tell() > 0:
                raise OSError("fixture read was interrupted")
            return super().read(2)

    image_name = "csr1000v" if existing else "csr-new"
    directory = prepared_template_data.IMAGES_DIR / "qemu" / image_name
    disk = directory / "hda.qcow2"
    if existing:
        disk.chmod(0o640)
    current_user = SimpleNamespace(username="admin", role="admin")
    interrupted = await listing.upload_image(
        "qemu", "csr", UploadFile(filename=disk.name, file=InterruptedImage(b"replacement")),
        image_name, current_user,
    )
    assert interrupted["code"] == 400
    if existing:
        assert disk.read_bytes() == b"image"
        assert list(directory.iterdir()) == [disk]
    else:
        assert not directory.exists()

    completed = await listing.upload_image(
        "qemu", "csr", UploadFile(filename=disk.name, file=BytesIO(b"replacement")),
        image_name, current_user,
    )
    assert completed["code"] == 200
    assert disk.read_bytes() == b"replacement"
    if existing:
        assert disk.stat().st_mode & 0o777 == 0o640
    assert list(directory.iterdir()) == [disk]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "getxattr"), reason="Linux access ACL support required")
async def test_image_upload_retains_existing_access_acl(prepared_template_data):
    disk = prepared_template_data.IMAGES_DIR / "qemu" / "csr1000v" / "hda.qcow2"
    unspecified = 0xFFFFFFFF
    other_uid = 65534 if os.getuid() != 65534 else 65533
    acl = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, permissions, uid)
        for tag, permissions, uid in [
            (1, 6, unspecified), (2, 4, other_uid), (4, 0, unspecified),
            (16, 4, unspecified), (32, 0, unspecified),
        ]
    )
    try:
        os.setxattr(disk, "system.posix_acl_access", acl)
    except OSError as exc:
        pytest.skip(f"File system does not support test ACLs: {exc}")

    result = await listing.upload_image(
        "qemu", "csr", UploadFile(filename=disk.name, file=BytesIO(b"replacement")),
        "csr1000v", SimpleNamespace(username="admin", role="admin"),
    )

    assert result["code"] == 200
    assert disk.read_bytes() == b"replacement"
    assert os.getxattr(disk, "system.posix_acl_access") == acl


@pytest.mark.asyncio
async def test_image_upload_reports_success_after_cleanup_error(prepared_template_data, monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr(listing.audit_service, "record", audit)
    remove = os.rmdir

    def fail_staging_cleanup(path, **kwargs):
        if str(path).startswith(".upload-"):
            raise PermissionError("fixture staging cleanup failed")
        return remove(path, **kwargs)

    with monkeypatch.context() as temporary:
        temporary.setattr(os, "rmdir", fail_staging_cleanup)
        result = await listing.upload_image(
            "qemu", "csr", UploadFile(filename="hda.qcow2", file=BytesIO(b"updated")),
            "csr1000v", SimpleNamespace(username="admin", role="admin"),
        )

    directory = prepared_template_data.IMAGES_DIR / "qemu" / "csr1000v"
    for staging in directory.glob(".upload-*"):
        staging.rmdir()
    assert result["code"] == 200
    assert (directory / "hda.qcow2").read_bytes() == b"updated"
    assert audit.await_args.kwargs["detail"]["bytes"] == len(b"updated")


@pytest.mark.asyncio
async def test_image_upload_requires_one_directory_component(prepared_template_data):
    response = await listing.upload_image(
        "qemu", "csr", UploadFile(filename="hda.qcow2", file=BytesIO(b"image")),
        "collection/image", SimpleNamespace(username="admin", role="admin"),
    )
    assert response["code"] == 400
    assert not (prepared_template_data.IMAGES_DIR / "qemu" / "collection").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", ["directory", "file"])
async def test_image_upload_refuses_linked_destinations(prepared_template_data, tmp_path, linked):
    isolated = tmp_path / "separate-storage"
    isolated.mkdir()
    original = isolated / "hda.qcow2"
    original.write_bytes(b"original")
    directory = prepared_template_data.IMAGES_DIR / "qemu" / "linked-image"
    if linked == "directory":
        directory.symlink_to(isolated, target_is_directory=True)
    else:
        directory.mkdir()
        (directory / original.name).symlink_to(original)

    response = await listing.upload_image(
        "qemu", "csr", UploadFile(filename=original.name, file=BytesIO(b"replacement")),
        "linked-image", SimpleNamespace(username="admin", role="admin"),
    )

    assert response["code"] == 400
    assert original.read_bytes() == b"original"
    assert list(directory.iterdir()) == [directory / original.name]


@pytest.mark.asyncio
async def test_canvas_icon_catalog_serving_and_override(prepared_template_data, monkeypatch):
    settings = prepared_template_data
    settings.USER_TEMPLATES_DIR = settings.TEMPLATES_DIR.parent / "user-templates"
    icons = settings.USER_TEMPLATES_DIR / "icons"
    icons.mkdir(parents=True)
    png = b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAIAAAABCAIAAAB7QOjdAAAADUlEQVR4nGP4DwQMDAAR9QP9WWIlXQAAAABJRU5ErkJggg=="
    )
    (icons / "default.png").write_bytes(png)
    (icons / "custom node.png").write_bytes(png)
    # #422: a static SVG is a registered icon; a malformed one is not served.
    (icons / "vector.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><rect width="8" height="8"/></svg>'
    )
    (icons / "unsupported.svg").write_text("<svg/>")
    (icons / "linked.png").symlink_to(icons / "default.png")
    template = settings.TEMPLATES_DIR / "qemu" / "csr.yml"
    template.write_text(template.read_text() + "icon: default.png\n")

    current_user = SimpleNamespace(username="admin", role="admin")
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: current_user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/list/icons/custom%20node.png")
        assert response.status_code == 200
        assert response.content == png
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        vector = await client.get("/api/list/icons/vector.svg")
        assert vector.status_code == 200
        assert vector.headers["content-type"] == "image/svg+xml"
        assert vector.headers["content-security-policy"] == "default-src 'none'; sandbox"
        for filename in ("missing.png", "linked.png", "unsupported.svg"):
            response = await client.get(f"/api/list/icons/{filename}")
            assert response.status_code == 404

    catalog = await labs.node_catalog("demo.json", current_user=current_user)
    assert catalog["data"]["templates"][0]["defaults"]["icon"] == "default.png"
    assert catalog["data"]["icon_assets"] == ["custom node.png", "default.png", "vector.svg"]

    created = await labs.create_node(
        "demo.json",
        NodeCreate(name="edge", type="qemu", template="csr", image="csr1000v", icon=""),
        current_user=current_user,
    )
    assert created["data"]["icon"] == ""

    for icon in ("custom node.png", ""):
        updated = await labs.update_node(
            "demo.json", 1, NodeUpdate(icon=icon), current_user=current_user
        )
        assert updated["data"]["icon"] == icon
        lab_data = LabService.read_lab_json_static("demo.json")
        assert lab_data["nodes"]["1"]["icon"] == icon


def test_canvas_icon_rejects_a_symlinked_registry(patched_template_settings, tmp_path):
    settings = patched_template_settings
    settings.USER_TEMPLATES_DIR = tmp_path / "user-templates"
    settings.USER_TEMPLATES_DIR.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.png").touch()
    (settings.USER_TEMPLATES_DIR / "icons").symlink_to(outside, target_is_directory=True)

    service = TemplateService()
    assert service.list_icon_assets() == []
    assert service.icon_asset("outside.png") is None


@pytest.mark.asyncio
async def test_api_node_creation_inherits_omitted_custom_icon(prepared_template_data):
    template = prepared_template_data.TEMPLATES_DIR / "qemu" / "csr.yml"
    template.write_text(template.read_text() + "icon: missing.png\n")
    current_user = SimpleNamespace(username="admin", role="admin")

    created = await labs.create_node(
        "demo.json",
        NodeCreate(name="edge", type="qemu", template="csr", image="csr1000v"),
        current_user=current_user,
    )
    assert created["data"]["icon"] == ""

    batch = await labs.create_nodes_batch(
        "demo.json",
        NodeBatchCreate(type="qemu", template="csr", image="csr1000v"),
        current_user=current_user,
    )
    assert batch["data"]["nodes"][0]["icon"] == ""

    from_template = await labs.create_node_from_template(
        "demo.json",
        NodeFromTemplate(template_type="qemu", template_key="csr", name="template-edge", image="csr1000v"),
        current_user=current_user,
    )
    assert from_template["data"]["icon"] == ""

    saved = LabService.read_lab_json_static("demo.json")
    assert len(saved["nodes"]) == 3
    assert all(node["icon"] == "" for node in saved["nodes"].values())
    catalog = TemplateService().build_node_catalog()
    assert catalog["templates"][0]["defaults"]["icon"] == "missing.png"
    assert "missing.png" not in catalog["icon_assets"]


def test_builtin_paloalto_template_matches_eve_pnetlab_image_layout(
    monkeypatch, template_settings
):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)

    image_dir = template_settings.IMAGES_DIR / "qemu" / "paloalto-10.1.1"
    image_dir.mkdir(parents=True)
    (image_dir / "virtioa.qcow2").write_text("image")

    service = TemplateService()
    templates = service.list_templates("qemu")
    paloalto = templates["paloalto"]

    assert paloalto["name"] == "PaloAlto"
    assert paloalto["icon"] == "Firewall.png"
    assert paloalto["cpu"] == 4
    assert paloalto["ram"] == 8192
    assert paloalto["ethernet"] == 4
    assert paloalto["console_type"] == "telnet"
    assert paloalto["second_console"] == "https"
    assert paloalto["extras"]["mgmt_access"] == "true"
    assert paloalto["extras"]["mgmt_nic_position"] == "first"
    # virtio-net-pci default (was e1000): modern PAN-OS ships virtio
    # drivers and virtio NICs avoid the e1000 device-limit issues.
    assert paloalto["extras"]["qemu_nic"] == "virtio-net-pci"
    assert "qemu_version" not in paloalto["extras"]
    assert paloalto["capabilities"] == {
        "hotplug": True,
        "max_nics": 25,
        "machine": "q35",
    }
    # Same port order as the EVE-NG template (management first, then the
    # data ports numbered from 1); only the label is the four-letter short
    # form of ``ethernet1/1``.
    assert service.interface_naming("qemu", "paloalto") == {
        "format": "mgmt,e1/{port}"
    }
    assert "paloalto-10.1.1" in service.list_images("qemu", "paloalto")


def test_builtin_vyos_template_defaults_to_virtio_nic(
    monkeypatch, template_settings
):
    """vyos ships virtio drivers; the template pins virtio-net-pci instead
    of relying on the global e1000 fallback. Panorama (same PAN-OS
    family) pins it too."""
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)

    service = TemplateService()
    templates = service.list_templates("qemu")

    assert templates["vyos"]["extras"]["qemu_nic"] == "virtio-net-pci"
    assert templates["panorama"]["extras"]["qemu_nic"] == "virtio-net-pci"


def test_builtin_panorama_template_defaults(monkeypatch, template_settings):
    """#698 — the Panorama settings verified booting on QEMU 10.2.1: serial
    (telnet) console, 8 vCPU / 32 GiB, and qemu_options without the
    ``-machine …,accel=kvm`` repeat that overrode the runtime's kvm/tcg
    fallback."""
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)

    panorama = TemplateService().list_templates("qemu")["panorama"]

    assert panorama["cpu"] == 8
    assert panorama["ram"] == 32768
    assert panorama["console_type"] == "telnet"
    assert panorama["extras"]["qemu_nic"] == "virtio-net-pci"
    assert panorama["extras"]["qemu_options"] == "-rtc base=utc -cpu host"


@pytest.mark.parametrize(
    "options",
    ["-accel=kvm -rtc base=utc -cpu host", "-cpu=host", "-machine=pc", "-rtc=base=utc"],
)
def test_qemu_options_validation_rejects_equals_joined_values(options):
    """#698 — joined ``-flag=value`` spellings are rejected by QEMU itself, so
    saving/loading a template with one fails naming template + option."""
    with pytest.raises(TemplateError) as excinfo:
        _validate_qemu_options(options, "template 'panorama' (/templates/panorama.yml)")
    message = str(excinfo.value)
    assert "panorama" in message
    assert options.split()[0] in message


def test_qemu_options_validation_accepts_separate_argument_values():
    """The Panorama template's options (separate-argument spelling) pass."""
    _validate_qemu_options("-rtc base=utc -cpu host", "template 'panorama'")
    assert qemu_options_problem("-rtc base=utc -cpu host") is None
    assert qemu_options_problem("") is None
    assert qemu_options_problem(None) is None


def test_qemu_options_validation_rejects_machine_accel_only_when_saving():
    """Shipped templates carry ``-machine …,accel=kvm`` and must keep loading;
    a user save that pins accel= is refused because the runtime already
    passes ``-machine …,accel=<kvm|tcg>`` (#698)."""
    options = "-machine type=pc,accel=kvm -cpu host"
    _validate_qemu_options(options, "builtin fortinet")
    with pytest.raises(TemplateError, match="accel"):
        _validate_qemu_options(options, "template 'x'", reject_machine_accel=True)


def test_builtin_fortinet_template_matches_fgt_image_aliases(
    monkeypatch, template_settings
):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr(
        "app.services.template_service.get_settings", lambda: template_settings
    )

    image_names = [
        "fortinet-FGT-v7.4.3",
        "fortinet-5.2",
        "FortiGate-VM64-KVM-7.4",
        "vendor-FGT-v7.2.8",
        "fortinet-FMG-v7.4",
        "fortinet-FAZ-v7.4",
        "paloalto-10.1.1",
    ]
    for image_name in image_names:
        image_dir = template_settings.IMAGES_DIR / "qemu" / image_name
        image_dir.mkdir(parents=True)
        (image_dir / "virtioa.qcow2").write_text("image")

    service = TemplateService()
    fortinet = service.list_templates("qemu")["fortinet"]
    images = service.list_images("qemu", "fortinet")

    assert fortinet["name"] == "Fortinet FortiGate"
    assert "fortinet-fgt-*" in fortinet["image_aliases"]
    assert fortinet["second_console"] == "https"
    assert fortinet["extras"]["mgmt_access"] == "true"
    assert fortinet["extras"]["mgmt_nic_position"] == "first"
    assert set(images) == set(image_names[:4])


def test_templates_without_a_default_web_panel_leave_management_ports_available(
    monkeypatch, template_settings
):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr(
        "app.services.template_service.get_settings", lambda: template_settings
    )

    templates = TemplateService().list_templates("qemu")
    for key in (
        "arubacx", "mikrotik", "vsrxng", "vtsmart", "vtbond", "vtedge",
        "asav", "vsrx", "vsrx30", "vtmgmt", "c9800cl", "aruba",
    ):
        template = templates[key]
        assert template["second_console"] is None, key
        assert "mgmt_access" not in template["extras"], key


def test_builtin_juniper_pair_halves_share_setup_notes(monkeypatch, template_settings):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr(
        "app.services.template_service.get_settings", lambda: template_settings
    )

    templates = TemplateService().list_templates("qemu")

    vmx_notes = templates["vmxvcp"]["setup_notes"]
    assert vmx_notes and vmx_notes == templates["vmxvfp"]["setup_notes"]
    assert "VCP em1 to VFP em1" in vmx_notes
    vqfx_notes = templates["vqfxre"]["setup_notes"]
    assert vqfx_notes and vqfx_notes == templates["vqfxpfe"]["setup_notes"]
    assert "RE em1 to PFE em1" in vqfx_notes
    # Templates that say nothing about setup keep an empty string.
    assert templates["fortinet"]["setup_notes"] == ""

    catalog = {entry["key"]: entry for entry in TemplateService().build_node_catalog()["templates"]}
    assert catalog["vmxvcp"]["setup_notes"] == vmx_notes


def test_setup_notes_inherited_by_user_override_and_validated(monkeypatch, template_settings, tmp_path):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    template_settings.USER_TEMPLATES_DIR = tmp_path / "user-templates"
    builtin = (template_settings.TEMPLATES_DIR / "qemu" / "vmxvcp.yml").read_text()

    def without_setup_notes_block(text: str) -> str:
        lines: list[str] = []
        skipping = False
        for line in text.splitlines():
            if line.startswith("setup_notes:"):
                skipping = True
                continue
            if skipping and (line.startswith("  ") or not line.strip()):
                continue
            skipping = False
            lines.append(line)
        return "\n".join(lines) + "\n"

    bare = without_setup_notes_block(builtin)
    target = template_settings.USER_TEMPLATES_DIR / "qemu" / "vmxvcp.yml"
    _write_text(target, bare.replace("ram: 2048", "ram: 4096"))
    monkeypatch.setattr(
        "app.services.template_service.get_settings", lambda: template_settings
    )

    # An override that says nothing about setup notes keeps the builtin's.
    inherited = TemplateService().get_template("qemu", "vmxvcp")
    assert "VCP em1 to VFP em1" in inherited.setup_notes

    # An explicit blank clears them.
    _write_text(target, bare + 'setup_notes: ""\n')
    assert TemplateService().get_template("qemu", "vmxvcp").setup_notes == ""

    # Non-string and oversized values are refused at load.
    _write_text(target, bare + "setup_notes: 42\n")
    with pytest.raises(TemplateError, match="setup_notes"):
        TemplateService().get_template("qemu", "vmxvcp")
    _write_text(target, bare + 'setup_notes: "' + "x" * 4001 + '"\n')
    with pytest.raises(TemplateError, match="setup_notes"):
        TemplateService().get_template("qemu", "vmxvcp")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "template, image, primary, scheme, port, static_ip",
    [
        ("opnsense", "opnsense-26.7", "telnet", "https", 443, "192.168.1.1"),
        ("cpsg", "cpsg-R81.20", "telnet", "https", 443, "10.0.0.111"),
        ("fortiadc", "fortinet-FAD-v700-build0347", "telnet", "https", 443, "192.168.1.99"),
        ("fortianalyzer", "fortinet-FAZ-v8.0.0.F-build0105", "telnet", "https", 443, None),
        ("fortimanager", "fortinet-FMG-v8.0.0.F-build0105", "telnet", "https", 443, None),
        ("fortiweb", "fortinet-FWB-v700-build0638", "telnet", "https", 443, None),
        ("huaweiusg6kv", "huaweiusg6kv-V500R005C10SPC300", "vnc", "https", 8443, "192.168.0.1"),
        ("vwlc", "vwlc-8.10.196", "telnet", "http", 80, "192.168.1.1"),
    ],
)
async def test_builtin_web_console_routes_through_the_first_mgmt_nic(
    monkeypatch, prepared_template_data, template, image, primary, scheme, port, static_ip
):
    settings = prepared_template_data
    settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    instance_id = settings.TMP_DIR / "instance_id"
    _write_text(instance_id, "web-console-template-test")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance_id))
    _write_text(settings.IMAGES_DIR / "qemu" / image / "virtioa.qcow2", "image")

    response = await labs.create_node(
        "demo.json",
        NodeCreate(name=template, type="qemu", template=template, image=image),
        current_user=SimpleNamespace(username="admin", role="admin"),
    )

    assert response["code"] == 200, response
    lab = LabService.read_lab_json_static("demo.json")
    node = lab["nodes"][str(response["data"]["id"])]
    assert (node["console"], node["second_console"]) == (primary, scheme)

    service = NodeRuntimeService()
    mgmt = service._qemu_mgmt_plan(lab["id"], node)
    assert mgmt is not None
    assert mgmt["index"] == 0
    if static_ip:
        assert mgmt["mode"] == "static"
        assert node["extras"]["mgmt_static_cidr"] == f"{static_ip}/24"
    else:
        assert mgmt["mode"] == "dhcp_client"
        mgmt.update(bridge="novemgmtc0de", gateway_cidr="172.16.4.1/24", ip="172.16.4.9")

    [forward] = service._plan_qemu_port_forwards(
        node=node, attachments=[], mgmt=mgmt, allocate_ports=False
    )

    assert (forward["console_role"], forward["protocol"], forward["target_port"]) == ("second", "tcp", port)
    assert (forward["interface_index"], forward["target_ip"]) == (0, static_ip or "172.16.4.9")
    if static_ip:
        assert (forward["mode"], forward["oob_netns"], forward["oob_dhcp_lease"]) == (
            "oob_netns", mgmt["netns"], False
        )
    else:
        assert (forward["mode"], forward["bind_bridge"]) == ("proxy", mgmt["bridge"])


def test_builtin_iol_template_matches_imported_i86bi_linux_folders(
    monkeypatch, template_settings
):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr(
        "app.services.template_service.get_settings", lambda: template_settings
    )

    image_names = [
        "i86bi_Linux-L3-AdvEnterpriseK9-M2-157-18-May-2018",
        "i86bi-linux-l2-adventerprisek9-15.2",
        "L2-ADVENTERPRISEK9-M-15.2-20150703",
        "L3-ADVENTERPRISEK9-M-15.4-2T",
        "c7200-adventerprisek9",
    ]
    for image_name in image_names:
        image_dir = template_settings.IMAGES_DIR / "iol" / image_name
        image_dir.mkdir(parents=True)
        (image_dir / f"{image_name}.bin").write_text("image")

    service = TemplateService()
    iol = service.list_templates("iol")["iol"]
    images = service.list_images("iol", "iol")

    assert iol["name"] == "IOL"
    assert "l2-adventerprisek9-*" in iol["image_aliases"]
    assert set(images) == set(image_names[:-1])


@pytest.mark.parametrize(
    ("template_key", "matching", "other"),
    [
        ("winserver", ["WinServer-2019"], ["win-11-x64", "backup-winserver-2019"]),
        ("win", ["win-11-x64", "Win10-rs5-ltsc"], ["winserver-2019"]),
        ("vios", ["iosv-159-3", "vios-15.5"], ["iosvl2-2020", "viosl2-15.2"]),
        ("viosl2", ["iosvl2-2020", "viosl2-15.2"], ["iosv-159-3", "vios-15.5"]),
        ("xrv9k", ["iosxrv9000-7-11-1", "xrv9k-24.3"], ["xrv-6.1"]),
        ("xrv", ["xrv-6.1"], ["iosxrv9000-7-11-1", "xrv9k-24.3"]),
        ("csr1000vng", ["csr1000vng-universalk9.16.12"], ["csr1000v-universalk9-15.4"]),
        ("fmc7", ["fmc7-7.7.0"], ["ftd7-FTD-7.7.0", "firepower6-FMC-7.0.0"]),
        ("aruba", ["aruba-VMC_8.4.0"], ["arubacx-10.14", "arubamm-8.12.0"]),
        ("pfsense", ["pfsense-CE-2.6", "pfSense_plus-24.11", "pfSense CE 2.7.2"], ["opnsense-25.1"]),
        (
            "fortiadc",
            ["fortinet-FAD-v700-build0347", "fortiadc-7.0"],
            ["fortinet-FGT-v7.6.2", "fortinet-FAZ-v7.6.2", "fortinet-FMG-v7.6.2", "fortinet-FWB-v700"],
        ),
        (
            "fortianalyzer",
            ["fortinet-FAZ-v7.6.2.F-build3415", "fortianalyzer-7.6"],
            ["fortinet-FGT-v7.6.2", "fortinet-FMG-v7.6.2", "fortinet-FAD-v700", "fortinet-FWB-v700"],
        ),
        (
            "fortimanager",
            ["fortinet-FMG-v7.6.2.F-build3415", "fortimanager-7.6"],
            ["fortinet-FGT-v7.6.2", "fortinet-FAZ-v7.6.2", "fortinet-FAD-v700", "fortinet-FWB-v700"],
        ),
        (
            "fortiweb",
            ["fortinet-FWB-v700-build0638", "fortiweb-7.0"],
            ["fortinet-FGT-v7.6.2", "fortinet-FAZ-v7.6.2", "fortinet-FMG-v7.6.2", "fortinet-FAD-v700"],
        ),
        (
            "c8000v",
            ["c8000v-17.16.01a", "cat8000v-17.12.01", "csr8000v-17.9.01"],
            ["csr1000v-universalk9-15.4", "csr1000vng-universalk9.16.12"],
        ),
    ],
)
def test_builtin_qemu_image_patterns_match_the_appliance_family(
    monkeypatch, template_settings, template_key, matching, other
):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)
    for image_name in [*matching, *other]:
        _write_text(template_settings.IMAGES_DIR / "qemu" / image_name / "virtioa.qcow2", "image")

    assert set(TemplateService().list_images("qemu", template_key)) == set(matching)


def test_node_saved_under_a_replaced_template_key_still_resolves(monkeypatch, template_settings):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)
    service = TemplateService()

    csr = service.get_template("qemu", "csr8000v")
    catalyst = service.get_template("qemu", "catalyst8000v")

    assert csr.key == "c8000v"
    assert csr.console_profile == "ios"
    assert catalyst.key == "c8000v"


def test_node_catalog_lists_the_keys_that_resolve_to_a_template(monkeypatch, template_settings):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)

    catalog = TemplateService().build_node_catalog()

    assert {entry["key"]: entry["key_aliases"] for entry in catalog["templates"] if entry["key_aliases"]} == {
        "c8000v": ["catalyst8000v", "csr8000v"]
    }


def test_user_template_wins_over_the_key_another_template_is_reached_by(monkeypatch, template_settings, tmp_path):
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    template_settings.USER_TEMPLATES_DIR = tmp_path / "user-templates"
    builtin = (template_settings.TEMPLATES_DIR / "qemu" / "csr.yml").read_text()
    _write_text(template_settings.USER_TEMPLATES_DIR / "qemu" / "csr8000v.yml", builtin)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)

    template = TemplateService().get_template("qemu", "csr8000v")

    assert template.source == "user"


@pytest.mark.asyncio
async def test_create_node_uses_template_defaults_and_validates_image(prepared_template_data):
    current_user = SimpleNamespace(username="admin", role="admin")

    create_response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="csr-edge",
            type="qemu",
            template="csr",
            image="csr1000v",
        ),
        current_user=current_user,
    )
    assert create_response["code"] == 200
    assert create_response["data"]["cpu"] == 2
    assert create_response["data"]["ram"] == 4096
    assert create_response["data"]["ethernet"] == 4
    assert create_response["data"]["icon"] == "Router.png"
    assert create_response["data"]["delay"] == 0

    lab_data = LabService.read_lab_json_static("demo.json")
    assert lab_data["nodes"]["1"]["image"] == "csr1000v"
    assert lab_data["nodes"]["1"]["extras"]["disk_bus"] == "virtio"

    missing_image_response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="csr-missing",
            type="qemu",
            template="csr",
            image="missing-image",
        ),
        current_user=current_user,
    )
    assert missing_image_response["code"] == 400
    assert "not available" in missing_image_response["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("template_bus", "override", "expected"),
    [("auto", {}, "auto"), ("auto", {"disk_bus": "virtio"}, "virtio"), ("ide", {"disk_bus": "auto"}, "auto")],
)
async def test_disk_bus_precedence_survives_unrelated_edits(prepared_template_data, template_bus, override, expected):
    with (prepared_template_data.TEMPLATES_DIR / "qemu" / "csr.yml").open("a") as template:
        template.write(f"disk_bus: {template_bus}\n")
    user = SimpleNamespace(username="admin", role="admin")
    created = await labs.create_node(
        "demo.json",
        NodeCreate(name="csr", type="qemu", template="csr", image="csr1000v", extras=override),
        current_user=user,
    )
    assert created["code"] == 200, created
    assert created["data"]["extras"]["disk_bus"] == expected

    updated = await labs.update_node(
        "demo.json", created["data"]["id"], NodeUpdate(extras={"qemu_nic": "e1000"}), current_user=user,
    )
    assert updated["code"] == 200, updated
    assert updated["data"]["extras"]["disk_bus"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disk_file", "override", "expected"),
    [
        ("virtioa.qcow2", {}, "auto"),
        ("disk.qcow2", {}, "ide"),
        ("virtioa.qcow2", {"disk_bus": "ide"}, "ide"),
    ],
)
async def test_template_pinned_disk_bus_yields_to_image_filename(
    prepared_template_data, disk_file, override, expected
):
    image_dir = prepared_template_data.IMAGES_DIR / "qemu" / "csr1000v"
    (image_dir / "hda.qcow2").unlink()
    (image_dir / disk_file).write_text("image")
    with (prepared_template_data.TEMPLATES_DIR / "qemu" / "csr.yml").open("a") as template:
        template.write("disk_bus: ide\n")

    created = await labs.create_node(
        "demo.json",
        NodeCreate(name="csr", type="qemu", template="csr", image="csr1000v", extras=override),
        current_user=SimpleNamespace(username="admin", role="admin"),
    )

    assert created["code"] == 200, created
    assert created["data"]["extras"]["disk_bus"] == expected


@pytest.mark.asyncio
async def test_create_node_applies_template_explicit_interface_names(prepared_template_data):
    template_path = prepared_template_data.TEMPLATES_DIR / "qemu" / "csr.yml"
    with template_path.open("a") as template_file:
        template_file.write("interface_naming:\n  explicit: [management, uplink]\n")

    response = await labs.create_node(
        "demo.json",
        NodeCreate(name="csr", type="qemu", template="csr", image="csr1000v"),
        current_user=SimpleNamespace(username="admin", role="admin"),
    )

    assert response["code"] == 200
    assert [port["name"] for port in response["data"]["interfaces"]] == [
        "management", "uplink", "eth2", "eth3"
    ]


@pytest.mark.asyncio
async def test_batch_create_uses_prefix_positions_and_optional_icon(prepared_template_data):
    current_user = SimpleNamespace(username="admin", role="admin")

    create_response = await labs.create_nodes_batch(
        "demo.json",
        NodeBatchCreate(
            name_prefix="csr",
            count=3,
            type="qemu",
            template="csr",
            image="csr1000v",
            left=100,
            top=120,
            icon="Server.png",
        ),
        current_user=current_user,
    )
    assert create_response["code"] == 200
    created = create_response["data"]["nodes"]
    assert [node["name"] for node in created] == ["csr-1", "csr-2", "csr-3"]
    assert created[0]["left"] == 100
    assert created[1]["left"] == 280
    assert created[2]["left"] == 460
    assert all(node["icon"] == "Server.png" for node in created)


@pytest.mark.asyncio
async def test_list_images_includes_only_marked_docker_images(
    monkeypatch, patched_template_settings
):
    """The node-creation modal only sees images carrying a marker tag.

    Unmarked system images (e.g. ``postgres``) must not appear so the modal
    is not polluted by guacamole/system containers; the only thing that
    qualifies is an image with a ``nova-ve-lab/`` reverse tag.
    """
    _write_text(
        patched_template_settings.TEMPLATES_DIR / "docker" / "docker.yml",
        """type: docker
name: Docker Host
cpu: 1
ram: 1024
ethernet: 1
console_type: telnet
icon_type: server
cpulimit: 1
""",
    )

    # Two rows share an image ID — one is the original tag, one is the marker.
    docker_ls_stdout = "\n".join(
        [
            '{"ID":"sha256:a1","Repository":"nova-ve/alpine-telnet","Tag":"latest","Size":"5MB","CreatedAt":"t1"}',
            '{"ID":"sha256:a1","Repository":"nova-ve-lab/nova-ve/alpine-telnet","Tag":"latest","Size":"5MB","CreatedAt":"t1"}',
            # Unmarked image must not surface.
            '{"ID":"sha256:b2","Repository":"postgres","Tag":"16-alpine","Size":"80MB","CreatedAt":"t2"}',
        ]
    )

    def fake_run(cmd, capture_output=False, text=False, check=False, env=None, timeout=None):
        assert "docker" in cmd[0]
        assert timeout == 5
        return SimpleNamespace(returncode=0, stdout=docker_ls_stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    current_user = SimpleNamespace(username="admin", role="admin")
    images_response = await listing.list_images("docker", "docker", current_user=current_user)

    assert images_response["code"] == 200
    assert "nova-ve/alpine-telnet:latest" in images_response["data"]
    assert images_response["data"]["nova-ve/alpine-telnet:latest"]["source"] == "docker"
    assert "postgres:16-alpine" not in images_response["data"]


def test_builtin_fortinet_management_templates_default_to_vendor_minimum_ram(
    monkeypatch, template_settings
):
    """FortiManager and FortiAnalyzer VMs need 8 GB per Fortinet sizing (#539)."""
    template_settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: template_settings)

    definitions = {
        template.key: template
        for template in TemplateService()._load_templates()
        if template.type == "qemu"
    }

    assert definitions["fortimanager"].ram == 8192
    assert definitions["fortianalyzer"].ram == 8192
    assert definitions["fortiadc"].ram == 4096
    assert definitions["fortiweb"].ram == 4096
