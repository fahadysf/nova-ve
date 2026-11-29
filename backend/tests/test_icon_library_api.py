# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Icon library API tests (#422).

Administrators upload PNG/SVG icons to the shared icon directory and assign
them to templates by filename; every signed-in user keeps browsing them
through the existing icon endpoint. Fixtures are benign icons generated
in-process and plainly malformed files.
"""

import inspect
import io
import os
import struct
import zlib
from types import SimpleNamespace

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.main import app
from app.services.icon_assets import MAX_ICON_UPLOAD_BYTES
from app.services.icon_library_service import IconLibraryService
from app.services.template_service import TemplateService


# ---------------------------------------------------------------- fixtures

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/>'
    '<path d="M12 7v5l3 2"/></svg>'
).encode()
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _scanlines(width: int, height: int, bits_per_pixel: int, interlace: int, *, noise: bool = False) -> bytes:
    """A complete decoded PNG stream: every scanline prefixed by filter 0."""
    if interlace == 0:
        lines = [(width, height)]
    else:
        lines = [
            ((width - left + step - 1) // step, (height - top + row_step - 1) // row_step)
            for left, top, step, row_step in _ADAM7
        ]
    rows = []
    for count, rows_in_pass in lines:
        length = (count * bits_per_pixel + 7) // 8
        payload = b"" if noise else bytes((index * 37) & 0xFF for index in range(length))
        rows.extend(b"\x00" + (os.urandom(length) if noise else payload) for _ in range(rows_in_pass))
    return b"".join(rows)


def _png(
    width: int = 8,
    height: int = 8,
    *,
    depth: int = 8,
    colour: int = 6,
    interlace: int = 0,
    palette: bool = False,
    raw: bytes | None = None,
    noise: bool = False,
) -> bytes:
    """A well-formed PNG (valid CRCs, IHDR → [PLTE] → IDAT → IEND).

    ``raw`` replaces the decoded stream to model an image whose structure is
    fine but whose pixel data is incomplete, oversized or malformed.
    """
    if raw is None:
        raw = _scanlines(width, height, _CHANNELS[colour] * depth, interlace, noise=noise)
    chunks = [_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, colour, 0, 0, interlace))]
    if palette:
        chunks.append(_chunk(b"PLTE", bytes(index & 0xFF for index in range(3 * min(1 << depth, 256)))))
    chunks.append(_chunk(b"IDAT", zlib.compress(raw)))
    return PNG_SIGNATURE + b"".join(chunks) + _chunk(b"IEND", b"")


@pytest.fixture()
def icon_settings(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=tmp_path / "user-templates",
    )
    for path in (
        settings.LABS_DIR,
        settings.IMAGES_DIR,
        settings.TMP_DIR,
        settings.TEMPLATES_DIR,
        settings.USER_TEMPLATES_DIR,
    ):
        path.mkdir(parents=True, exist_ok=True)
    for module in (
        "app.services.template_service.get_settings",
        "app.services.image_library_service.get_settings",
        "app.services.icon_library_service.get_settings",
    ):
        monkeypatch.setattr(module, lambda: settings)
    return settings


def _icons(settings):
    return settings.USER_TEMPLATES_DIR / "icons"


def _seed_template(settings, name="veos", body=None):
    path = settings.TEMPLATES_DIR / "qemu" / f"{name}.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        body
        or "type: qemu\nname: vEOS\ncpu: 1\nram: 1024\nethernet: 4\n"
        "console_type: telnet\nicon_type: router\ncpulimit: 1\n"
    )
    return path


async def _client(user) -> AsyncClient:
    """Signed in as ``user``; the real administrator gate still applies."""
    app.dependency_overrides[get_current_user] = lambda: user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


ADMIN = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")
EDITOR = SimpleNamespace(username="editor", role="editor", html5=True, folder="/")


@pytest_asyncio.fixture()
async def client(icon_settings):
    async with await _client(ADMIN) as c:
        yield c
    app.dependency_overrides.clear()


def _upload(client, filename, content):
    return client.post("/api/library/icons", files={"file": (filename, content)})


# ------------------------------------------------------------ authorization

@pytest.mark.asyncio
async def test_icon_routes_require_a_signed_in_user_and_admin_to_write(icon_settings):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as anonymous:
        for request in (
            anonymous.get("/api/library/icons"),
            anonymous.post("/api/library/icons", files={"file": ("x.svg", ICON_SVG)}),
        ):
            response = await request
            assert response.status_code == 401
    assert not _icons(icon_settings).exists()

    async with await _client(EDITOR) as editor:
        listed = await editor.get("/api/library/icons")
        assert listed.status_code == 200
        assert listed.json()["data"]["icons"] == []
        refused = await editor.post("/api/library/icons", files={"file": ("x.svg", ICON_SVG)})
        assert refused.status_code == 403
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
async def test_upload_rejects_non_admin_before_parsing_the_form(icon_settings, monkeypatch):
    from starlette.requests import Request

    def unexpected_form(*args, **kwargs):
        pytest.fail("The upload body was parsed before administrator authorization.")

    monkeypatch.setattr(Request, "form", unexpected_form)
    try:
        async with await _client(EDITOR) as editor:
            response = await editor.post("/api/library/icons", files={"file": ("x.svg", ICON_SVG)})
        assert response.status_code == 403
        assert not _icons(icon_settings).exists()
    finally:
        app.dependency_overrides.clear()


# ----------------------------------------------------------- upload + read

@pytest.mark.asyncio
async def test_upload_png_and_svg_then_list_and_read(client, icon_settings, audit_events):
    png, svg = _png(16, 8), ICON_SVG
    uploaded_png = await _upload(client, "cloud node.png", png)
    uploaded_svg = await _upload(client, "WAN Cloud.svg", svg)
    assert uploaded_png.json()["code"] == 200
    assert uploaded_svg.json()["code"] == 200
    assert uploaded_png.json()["data"] == {
        "filename": "cloud node.png",
        "media_type": "image/png",
        "size": len(png),
        "width": 16,
        "height": 8,
        "mtime_iso": uploaded_png.json()["data"]["mtime_iso"],
        "used_by": [],
    }
    assert uploaded_svg.json()["data"]["width"] == 24
    assert uploaded_svg.json()["data"]["media_type"] == "image/svg+xml"
    icons = _icons(icon_settings)
    assert (icons / "cloud node.png").read_bytes() == png
    assert (icons / "WAN Cloud.svg").read_bytes() == svg
    assert sorted(path.name for path in icons.iterdir()) == ["WAN Cloud.svg", "cloud node.png"]
    uploads = [entry for entry in audit_events if entry.event == "icon.upload"]
    assert [(entry.actor, entry.target_id, entry.detail["media_type"]) for entry in uploads] == [
        ("admin", "cloud node.png", "image/png"),
        ("admin", "WAN Cloud.svg", "image/svg+xml"),
    ]

    listed = (await client.get("/api/library/icons")).json()["data"]
    assert [icon["filename"] for icon in listed["icons"]] == ["WAN Cloud.svg", "cloud node.png"]
    assert listed["categories"] == [
        {"icon_type": "router", "filename": "Router.png"},
        {"icon_type": "server", "filename": "Server.png"},
        {"icon_type": "switch", "filename": "Switch.png"},
        {"icon_type": "firewall", "filename": "Firewall.png"},
        {"icon_type": "host", "filename": "Server.png"},
    ]
    assert listed["limits"]["max_bytes"] >= len(png)
    assert listed["limits"]["formats"] == ["image/png", "image/svg+xml"]

    # Any signed-in user previews through the existing icon endpoint.
    async with await _client(EDITOR) as editor:
        raster = await editor.get("/api/list/icons/cloud%20node.png")
        vector = await editor.get("/api/list/icons/WAN%20Cloud.svg")
        assert (await editor.get("/api/list/icons/missing.svg")).status_code == 404
    assert raster.status_code == 200 and raster.content == png
    assert raster.headers["content-type"] == "image/png"
    assert raster.headers["x-content-type-options"] == "nosniff"
    assert vector.status_code == 200 and vector.content == svg
    assert vector.headers["content-type"] == "image/svg+xml"
    assert vector.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert vector.headers["x-content-type-options"] == "nosniff"
    assert vector.headers["cache-control"] == "private"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "form",
    [
        {"width": 3, "height": 2, "depth": 1, "colour": 0},
        {"width": 5, "height": 4, "depth": 16, "colour": 2},
        {"width": 7, "height": 3, "depth": 4, "colour": 3, "palette": True},
        {"width": 9, "height": 3, "depth": 8, "colour": 3, "palette": True},
        {"width": 9, "height": 10, "depth": 8, "colour": 4},
        {"width": 9, "height": 10, "depth": 8, "colour": 6, "interlace": 1},
        {"width": 1024, "height": 1024},
    ],
)
async def test_upload_accepts_common_png_forms(client, icon_settings, form):
    content = _png(**form)
    response = await _upload(client, "shape.png", content)
    assert response.json()["code"] == 200, response.json()
    assert (response.json()["data"]["width"], response.json()["data"]["height"]) == (form["width"], form["height"])
    assert (_icons(icon_settings) / "shape.png").read_bytes() == content


@pytest.mark.asyncio
async def test_icon_upload_and_assignment_reach_the_node_catalog(client, icon_settings):
    _seed_template(icon_settings)
    await _upload(client, "veos.svg", ICON_SVG)
    assert TemplateService().build_node_catalog()["icon_assets"] == ["veos.svg"]
    response = await client.patch("/api/library/templates/qemu/veos", json={"icon": "veos.svg"})
    assert response.json()["code"] == 200
    catalog = TemplateService().build_node_catalog()
    assert catalog["templates"][0]["defaults"]["icon"] == "veos.svg"
    assert catalog["icon_options"][-1:] == ["veos.svg"]


# ------------------------------------------------------------- rejections

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("notes.png", b"not an image at all"),
        ("vector.svg", _png()),
        ("picture.jpg", b"\xff\xd8\xff\xe0truncated jpeg"),
        ("vector.txt", ICON_SVG),
        ("truncated.png", _png()[:-6]),
        ("bad-crc.png", _png()[:-1] + b"\x00"),
        ("truncated.svg", ICON_SVG[:-len("</svg>")]),
        ("no-namespace.svg", b'<svg viewBox="0 0 24 24"/>'),
        ("wrong-root.svg", b'<html xmlns="http://www.w3.org/2000/svg"><body/></html>'),
        ("doctype.svg", b'<!DOCTYPE svg [<!ENTITY a "b">]><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>'),
        ("stylesheet.svg", b'<?xml version="1.0"?><?xml-stylesheet href="other.xsl"?><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>'),
    ],
)
async def test_upload_rejects_malformed_or_mismatched_files(client, icon_settings, filename, content):
    response = await _upload(client, filename, content)
    assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        # Structure and CRCs are fine; the decoded image is not what the header promises.
        _png(8, 8, raw=b"\x00" + bytes(32) * 7),  # one scanline short
        _png(8, 8, raw=b"\x00" + bytes(32) * 9),  # one scanline too many
        _png(8, 8, raw=b"\x05" + bytes(32) + (b"\x00" + bytes(32)) * 7),  # undefined filter type
        _png(4, 4, depth=4, colour=3),  # palette image without a PLTE chunk
        _png(8, 8, raw=b"") ,  # no image data at all
    ],
)
async def test_upload_rejects_png_with_an_incomplete_or_bad_decoded_image(client, icon_settings, content):
    response = await _upload(client, "broken.png", content)
    assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
async def test_upload_rejects_png_with_broken_chunk_structure(client, icon_settings):
    header = _chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0))
    compressed = zlib.compress(_scanlines(8, 8, 32, 0))
    halfway = len(compressed) // 2
    for chunks in (
        # IDAT chunks must be consecutive.
        (header, _chunk(b"IDAT", compressed[:halfway]), _chunk(b"tEXt", b"Comment\x00x"), _chunk(b"IDAT", compressed[halfway:])),
        # A critical chunk this decoder does not know cannot be skipped.
        (header, _chunk(b"TeST", b""), _chunk(b"IDAT", compressed)),
        # Image data before the palette.
        (header, _chunk(b"IDAT", compressed), _chunk(b"PLTE", bytes(3 * 16))),
    ):
        response = await _upload(client, "order.png", PNG_SIGNATURE + b"".join(chunks) + _chunk(b"IEND", b""))
        assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()


def _chunk_types(data: bytes) -> list[bytes]:
    types = []
    offset = len(PNG_SIGNATURE)
    while offset + 12 <= len(data):
        types.append(data[offset + 4 : offset + 8])
        offset += 12 + int.from_bytes(data[offset : offset + 4], "big")
    return types


@pytest.mark.asyncio
async def test_upload_publishes_a_png_without_its_metadata(client, icon_settings):
    image = _png(8, 8)
    header, image_data, end = image[len(PNG_SIGNATURE) : 33], image[33:-12], image[-12:]
    gamma, pixels = _chunk(b"gAMA", struct.pack(">I", 45455)), _chunk(b"pHYs", struct.pack(">IIB", 2835, 2835, 1))
    # Ordinary export metadata: colour profile, texts, time, EXIF, a private chunk —
    # compressed or not, none of it belongs in a delivered icon.
    metadata = b"".join(
        (
            _chunk(b"iCCP", b"ICC Profile\x00\x00" + zlib.compress(b"profile")),
            _chunk(b"tEXt", b"Software\x00An editor"),
            _chunk(b"zTXt", b"Comment\x00\x00" + zlib.compress(b"hello")),
            _chunk(b"iTXt", b"Note\x00\x00\x00en\x00A note\x00text"),
            _chunk(b"tIME", struct.pack(">HBBBBB", 2026, 11, 29, 7, 30, 0)),
            _chunk(b"eXIf", b"II*\x00" + bytes(30)),
            _chunk(b"prVt", b"private"),
        )
    )
    response = await _upload(
        client, "exported.png", PNG_SIGNATURE + header + gamma + metadata + pixels + image_data + end
    )
    assert response.json()["code"] == 200, response.json()
    expected = PNG_SIGNATURE + header + gamma + pixels + image_data + end
    assert response.json()["data"]["size"] == len(expected)
    stored = (_icons(icon_settings) / "exported.png").read_bytes()
    # Only fixed-size, uncompressed colour data survives next to the image itself.
    assert _chunk_types(stored) == [b"IHDR", b"gAMA", b"pHYs", b"IDAT", b"IEND"]
    assert stored == expected
    served = await client.get("/api/list/icons/exported.png")
    assert served.content == stored and served.headers["content-type"] == "image/png"
    assert (response.json()["data"]["width"], response.json()["data"]["height"]) == (8, 8)


@pytest.mark.asyncio
async def test_upload_rejects_animated_png(client, icon_settings):
    frame = _png(4, 4)
    header, image_data, end = frame[len(PNG_SIGNATURE) : 33], frame[33:-12], frame[-12:]
    for animation in (
        _chunk(b"acTL", struct.pack(">II", 2, 0)) + image_data,
        image_data + _chunk(b"fcTL", bytes(26)) + _chunk(b"fdAT", struct.pack(">I", 1) + image_data[16:]),
    ):
        response = await _upload(client, "anim.png", PNG_SIGNATURE + header + animation + end)
        assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "svg"),
    [
        ("active.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><script/></svg>'),
        ("handler.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="1" height="1" onload=""/></svg>'),
        ("link.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><a href="https://example.invalid/"><path d="M0 0h1v1z"/></a></svg>'),
        ("image.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><image href="https://example.invalid/a.png"/></svg>'),
        ("external-use.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><use href="https://example.invalid/a.svg#b"/></svg>'),
        ("bare-use.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><use href="other.svg"/></svg>'),
        ("external-paint.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="1" height="1" fill="url(https://example.invalid/a.svg#p)"/></svg>'),
        ("data-paint.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="1" height="1" fill="url(data:image/png;base64,AAAA)"/></svg>'),
        ("href-on-path.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path id="a" d="M0 0h1v1z"/><path d="M0 0h1v1z" href="#a"/></svg>'),
        ("style-sheet.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><style>@import url(https://example.invalid/a.css);</style><path d="M0 0h1v1z"/></svg>'),
        ("style-url.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M0 0h1v1z" style="fill:url(https://example.invalid/a.svg#p)"/></svg>'),
        ("style-escape.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M0 0h1v1z" style="fill:u\\72 l(#a)"/></svg>'),
        ("animate.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="1" height="1"/><animate attributeName="width" to="2"/></svg>'),
        ("foreign.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><foreignObject width="1" height="1"/></svg>'),
        ("text.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><text x="0" y="1">R1</text></svg>'),
        ("dangling-paint.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="1" height="1" fill="url(#missing)"/></svg>'),
        # <use> clones subtrees (nestable without bound), so it is not part of the subset.
        ("use.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path id="shape" d="M0 0h1v1z"/><use href="#shape"/></svg>'),
        ("symbol.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><symbol id="s"><rect width="1" height="1"/></symbol></svg>'),
        # References other than a paint naming a gradient.
        ("paint-to-shape.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path id="shape" d="M0 0h1v1z"/><rect width="1" height="1" fill="url(#shape)"/></svg>'),
        ("href-to-shape.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path id="shape" d="M0 0h1v1z"/><linearGradient id="g" href="#shape"/></svg>'),
        ("clip.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><clipPath id="box"><rect width="1" height="1"/></clipPath><g clip-path="url(#box)"><circle cx="0" cy="0" r="1"/></g></svg>'),
        ("mask.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="1" height="1" mask="url(#m)"/></svg>'),
        ("pattern.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><pattern id="p" width="1" height="1"><rect width="1" height="1"/></pattern></svg>'),
        ("no-viewbox.svg", '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1z"/></svg>'),
        ("huge-viewbox.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100000 24"><path d="M0 0h1v1z"/></svg>'),
        ("percent-size.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="100%"><path d="M0 0h1v1z"/></svg>'),
        ("other-namespace.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><html:body xmlns:html="http://www.w3.org/1999/xhtml"/></svg>'),
    ],
)
async def test_upload_rejects_active_or_referencing_svg(client, icon_settings, filename, svg):
    response = await _upload(client, filename, svg)
    assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "svg"),
    [
        ("paint.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><linearGradient id="paint"><stop offset="0" stop-color="#112233"/></linearGradient><rect width="1" height="1" fill="url(#paint)"/></svg>'),
        ("stroke.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><radialGradient id="fade"><stop offset="0"/></radialGradient><circle cx="1" cy="1" r="1" stroke="url(#fade)"/></svg>'),
        ("inherit.svg", '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><linearGradient id="base"><stop offset="0"/></linearGradient><linearGradient id="child" href="#base" x1="0" x2="1"/></svg>'),
        ("xlink-inherit.svg", '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 24 24"><linearGradient id="base"><stop offset="0"/></linearGradient><radialGradient id="child" xlink:href="#base" r="1"/></svg>'),
        ("declared.svg", '<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24"><title>Plain</title><path d="M0 0h1v1z" style="fill: rgb(1, 2, 3)" transform="translate(1,2) scale(-1, 1)"/></svg>'),
    ],
)
async def test_upload_accepts_static_svg_with_gradient_references(client, icon_settings, filename, svg):
    response = await _upload(client, filename, svg)
    assert response.json()["code"] == 200, response.json()
    assert (response.json()["data"]["width"], response.json()["data"]["height"]) == (24, 24)
    served = await client.get(f"/api/list/icons/{filename}")
    assert served.status_code == 200 and served.content == svg.encode()


@pytest.mark.asyncio
async def test_upload_rejects_oversized_and_out_of_bounds_icons(client, icon_settings):
    too_large = _png(512, 512, noise=True)
    assert len(too_large) > 256 * 1024
    response = await _upload(client, "noise.png", too_large)
    assert response.json()["code"] == 413
    response = await _upload(client, "wide.png", _png(2048, 1))
    assert response.json()["code"] == 422
    response = await _upload(client, "empty.png", b"")
    assert response.json()["code"] == 422
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
async def test_upload_bounds_the_whole_request_body_before_parsing(client, icon_settings, monkeypatch):
    from starlette.requests import Request

    # A declared size over the bound is refused from the header alone.
    async def unexpected_stream(self):
        pytest.fail("The request body was read before its declared size was checked.")
        yield b""  # pragma: no cover

    with monkeypatch.context() as patcher:
        patcher.setattr(Request, "stream", unexpected_stream)
        response = await client.post(
            "/api/library/icons",
            content=b"x" * 16,
            headers={"Content-Length": str(MAX_ICON_UPLOAD_BYTES + 1), "Content-Type": "multipart/form-data; boundary=x"},
        )
    assert response.json()["code"] == 413
    assert not _icons(icon_settings).exists()

    # Without a Content-Length the stream itself is cut off at the bound,
    # before the parser — and anything it would spool — is involved.
    def unexpected_form(*args, **kwargs):
        pytest.fail("The request body was parsed before its size was bounded.")

    oversized = io.BytesIO(_png(512, 512, noise=True))
    with monkeypatch.context() as patcher:
        patcher.setattr(Request, "form", unexpected_form)
        refused = await client.post("/api/library/icons", files={"file": ("noise.png", oversized)})
    assert refused.json()["code"] == 413
    assert not _icons(icon_settings).exists()

    # A streaming upload within the bound is accepted.
    accepted = await client.post("/api/library/icons", files={"file": ("tiny.png", io.BytesIO(_png(4, 4)))})
    assert accepted.json()["code"] == 200, accepted.json()
    assert (_icons(icon_settings) / "tiny.png").read_bytes() == _png(4, 4)


def _multipart(filename: str, content: bytes, boundary: bytes = b"iconboundary") -> bytes:
    """A one-file multipart body, built by hand so it can be streamed without
    a Content-Length exactly like a chunked upload."""
    return (
        b"--" + boundary + b"\r\n"
        + f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + content
        + b"\r\n--" + boundary + b"--\r\n"
    )


async def _in_chunks(data: bytes, size: int = 64 * 1024):
    for start in range(0, len(data), size):
        yield data[start : start + size]


@pytest.mark.asyncio
async def test_streaming_upload_without_content_length_is_bounded(icon_settings):
    seen = {}

    async def recording_app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/api/library/icons":
            seen["headers"] = {name.decode(): value.decode() for name, value in scope["headers"]}
            seen["received"] = 0

            async def counting_receive():
                message = await receive()
                seen["received"] += len(message.get("body", b""))
                return message

            await app(scope, counting_receive, send)
            return
        await app(scope, receive, send)

    boundary = b"iconboundary"
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"}
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    try:
        async with AsyncClient(transport=ASGITransport(app=recording_app), base_url="http://testserver") as streaming:
            png = _png(4, 4)
            accepted = await streaming.post("/api/library/icons", content=_in_chunks(_multipart("tiny.png", png, boundary)), headers=headers)
            assert accepted.json()["code"] == 200, accepted.json()
            assert "content-length" not in seen["headers"]
            assert seen["received"] == len(_multipart("tiny.png", png, boundary))

            noise = _png(512, 512, noise=True)
            refused = await streaming.post("/api/library/icons", content=_in_chunks(_multipart("noise.png", noise, boundary)), headers=headers)
            assert refused.json()["code"] == 413
            assert "content-length" not in seen["headers"]
            # Reading stopped at the bound instead of draining the megabyte body.
            assert MAX_ICON_UPLOAD_BYTES < seen["received"] <= MAX_ICON_UPLOAD_BYTES + 64 * 1024
    finally:
        app.dependency_overrides.clear()
    assert [path.name for path in _icons(icon_settings).iterdir()] == ["tiny.png"]
    assert (_icons(icon_settings) / "tiny.png").read_bytes() == _png(4, 4)


@pytest.mark.asyncio
async def test_upload_rejects_more_than_one_file(client, icon_settings):
    response = await client.post(
        "/api/library/icons",
        files=[("file", ("a.png", _png())), ("file", ("b.png", _png()))],
    )
    assert response.json()["code"] == 422
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        # A part header line that does not end with CRLF: the multipart
        # library's own framing error, which Starlette does not translate.
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\n\rbody\r\n--b--\r\n',
        # Headers cut short before the blank line ends them.
        b"--b\r\nContent-Disposition: form-data; name=\"file\"\r\n",
        # A part with headers but no blank line before the next boundary.
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\n--b--\r\n',
    ],
)
async def test_upload_answers_malformed_multipart_bodies_with_the_normal_rejection(client, icon_settings, body):
    response = await client.post(
        "/api/library/icons", content=body, headers={"Content-Type": "multipart/form-data; boundary=b"}
    )
    assert response.status_code == 200
    assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
async def test_listing_and_upload_keep_file_work_off_the_event_loop(client, icon_settings, monkeypatch):
    import threading

    from app.routers import library
    from app.services import icon_assets, icon_library_service

    for name in ("a.svg", "b.svg"):
        assert (await _upload(client, name, ICON_SVG)).json()["code"] == 200

    validate = icon_assets.inspect_svg
    validations = []
    threads = []

    def counting_validate(data):
        validations.append(data)
        return validate(data)

    list_icons = IconLibraryService.list_icons

    def recording_list(self):
        threads.append(threading.current_thread())
        return list_icons(self)

    pool = library.run_in_threadpool

    async def recording_pool(function, *args):
        def recorded():
            threads.append(threading.current_thread())
            return function(*args)

        return await pool(recorded)

    monkeypatch.setattr(icon_assets, "inspect_svg", counting_validate)
    monkeypatch.setattr(IconLibraryService, "list_icons", recording_list)
    monkeypatch.setattr(library, "run_in_threadpool", recording_pool)

    listed = (await client.get("/api/library/icons")).json()["data"]["icons"]
    assert [icon["filename"] for icon in listed] == ["a.svg", "b.svg"]
    # One validation per SVG for the whole listing, not one per use of it.
    assert len(validations) == 2
    assert (await _upload(client, "c.svg", ICON_SVG)).json()["code"] == 200
    # Everything ran in worker threads; the event loop was never held.
    assert len(threads) >= 2 and not any(thread is threading.main_thread() for thread in threads)


@pytest.mark.asyncio
async def test_listing_streams_one_icon_at_a_time_with_pinned_metadata(client, icon_settings, monkeypatch):
    from app.services import icon_assets, icon_library_service

    for name in ("a.svg", "b.svg", "c.svg"):
        assert (await _upload(client, name, ICON_SVG)).json()["code"] == 200

    validate = icon_assets.inspect_svg
    validations = []

    def counting_validate(data):
        validations.append(data)
        return validate(data)

    monkeypatch.setattr(icon_assets, "inspect_svg", counting_validate)

    # Lazy: a file is read and validated only when the consumer reaches it.
    stream = TemplateService().iter_icon_files()
    assert inspect.isgenerator(stream)
    first = next(stream)
    assert [icon.path.name for icon in (first,)] == ["a.svg"] and len(validations) == 1
    assert len(next(stream).content) == len(ICON_SVG) and len(validations) == 2
    stream.close()
    assert TemplateService().list_icon_assets() == ["a.svg", "b.svg", "c.svg"]

    # Metadata comes from the read itself: an icon deleted afterwards is
    # still described without touching its path again.
    entry = next(TemplateService().iter_icon_files())
    entry.path.unlink()
    assert entry.path.exists() is False
    described = icon_library_service.IconLibraryService._describe(entry, [])
    assert (described["filename"], described["size"]) == ("a.svg", len(ICON_SVG))
    assert described["mtime_iso"]
    # The next listing simply no longer knows it.
    assert [icon["filename"] for icon in IconLibraryService().list_icons()["icons"]] == ["b.svg", "c.svg"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename",
    ["../escape.png", "..\\escape.png", "sub/dir.png", ".hidden.png", "no-extension", "x.png.exe", "a" * 260 + ".png"],
)
async def test_upload_rejects_unsafe_file_names(client, icon_settings, filename):
    response = await _upload(client, filename, _png())
    assert response.json()["code"] == 422, response.json()
    assert not _icons(icon_settings).exists()
    assert list(icon_settings.USER_TEMPLATES_DIR.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", ["Router.png", "router.PNG", "SERVER.png", "Switch.png", "firewall.PNG"])
async def test_upload_reserves_category_placeholder_names(client, icon_settings, reserved):
    response = await _upload(client, reserved, _png())
    assert response.json()["code"] == 409
    assert not _icons(icon_settings).exists()


@pytest.mark.asyncio
async def test_upload_collision_never_replaces_an_existing_icon(client, icon_settings, audit_events):
    first = await _upload(client, "node.png", _png(4, 4))
    assert first.json()["code"] == 200
    second = await _upload(client, "node.png", _png(8, 8))
    assert second.json()["code"] == 409
    # Names differing only by case are ambiguous on shared deployments.
    third = await _upload(client, "NODE.png", _png(8, 8))
    assert third.json()["code"] == 409
    icons = _icons(icon_settings)
    assert [path.name for path in icons.iterdir()] == ["node.png"]
    assert (icons / "node.png").read_bytes() == _png(4, 4)
    assert len([entry for entry in audit_events if entry.event == "icon.upload"]) == 1


@pytest.mark.asyncio
async def test_upload_refuses_a_symlinked_icon_directory(client, icon_settings, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    _icons(icon_settings).symlink_to(outside, target_is_directory=True)
    response = await _upload(client, "node.png", _png())
    assert response.json()["code"] == 400
    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_serving_skips_unvalidated_svg_and_unsafe_files(client, icon_settings):
    icons = _icons(icon_settings)
    icons.mkdir()
    (icons / "dropped.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><script/></svg>')
    (icons / "legacy.svg").write_bytes(ICON_SVG)
    (icons / "linked.svg").symlink_to(icons / "legacy.svg")
    (icons / "linked.png").symlink_to(icons / "legacy.svg")
    (icons / "legacy.png").write_bytes(_png())
    os.mkfifo(icons / "pipe.svg")
    for filename in ("dropped.svg", "linked.svg", "linked.png", "pipe.svg"):
        assert (await client.get(f"/api/list/icons/{filename}")).status_code == 404
    # The served bytes are the validated ones, from a single read.
    served = await client.get("/api/list/icons/legacy.svg")
    assert served.content == ICON_SVG
    assert served.headers["content-security-policy"] == "default-src 'none'; sandbox"
    # Pre-existing local raster icons keep serving exactly as before.
    raster = await client.get("/api/list/icons/legacy.png")
    assert raster.status_code == 200 and raster.content == _png()
    assert raster.headers["x-content-type-options"] == "nosniff"
    assert TemplateService().build_node_catalog()["icon_assets"] == ["legacy.png", "legacy.svg"]


# ------------------------------------------------------------ assignment

@pytest.mark.asyncio
async def test_template_icon_set_clear_and_persist(client, icon_settings, audit_events):
    _seed_template(icon_settings)
    user_template = icon_settings.USER_TEMPLATES_DIR / "custom.yml"
    user_template.write_text("type: qemu\nname: Custom\nicon_type: switch\n")
    await _upload(client, "cloud.svg", ICON_SVG)
    await _upload(client, "box.png", _png(8, 8))
    endpoint = "/api/library/templates/qemu/custom"

    assigned = await client.patch(endpoint, json={"icon": "cloud.svg"})
    assert assigned.json()["code"] == 200
    assert assigned.json()["data"]["icon"] == "cloud.svg"
    assert assigned.json()["data"]["custom_icon"] == "cloud.svg"
    assert yaml.safe_load(user_template.read_text())["icon"] == "cloud.svg"
    assert TemplateService().get_template("qemu", "custom").icon == "cloud.svg"
    (event,) = [entry for entry in audit_events if entry.event == "template.update"]
    assert event.detail["changes"]["icon"] == {"from": "Switch.png", "to": "cloud.svg"}

    # A builtin template keeps the assignment in its shadow copy only.
    builtin = await client.patch("/api/library/templates/qemu/veos", json={"icon": "box.png"})
    assert builtin.json()["data"]["icon"] == "box.png"
    assert yaml.safe_load((icon_settings.USER_TEMPLATES_DIR / "veos.yml").read_text())["icon"] == "box.png"
    assert "icon" not in yaml.safe_load((icon_settings.TEMPLATES_DIR / "qemu" / "veos.yml").read_text())

    # Unrelated edits preserve the assignment without touching it.
    unrelated = await client.patch(endpoint, json={"ram": 4096})
    assert unrelated.json()["data"]["icon"] == "cloud.svg"
    assert yaml.safe_load(user_template.read_text())["icon"] == "cloud.svg"
    assert sorted(audit_events[-1].detail["changes"]) == ["ram"]

    # Resubmitting the current icon alongside another field is not an icon change.
    audit_events.clear()
    same = await client.patch(endpoint, json={"icon": "cloud.svg", "cpu": 2})
    assert same.json()["data"]["custom_icon"] == "cloud.svg"
    assert set(audit_events[0].detail["changes"]) == {"cpu"}

    cleared = await client.patch(endpoint, json={"icon": None})
    assert cleared.json()["code"] == 200
    assert cleared.json()["data"]["icon"] == "Switch.png"
    assert cleared.json()["data"]["custom_icon"] is None
    assert "icon" not in yaml.safe_load(user_template.read_text())
    listed = (await client.get("/api/library/templates")).json()["data"]["templates"]
    assert {item["key"]: (item["icon"], item["custom_icon"]) for item in listed} == {
        "veos": ("box.png", "box.png"),
        "custom": ("Switch.png", None),
    }
    # Clearing an unassigned template is a no-op.
    again = await client.patch(endpoint, json={"icon": None})
    assert again.json()["data"]["icon"] == "Switch.png"

    # The node catalog reflects the new default.
    catalog = TemplateService().build_node_catalog()
    defaults = {entry["key"]: entry["defaults"]["icon"] for entry in catalog["templates"]}
    assert defaults == {"veos": "box.png", "custom": "Switch.png"}


@pytest.mark.asyncio
async def test_template_icon_must_be_a_registered_filename(client, icon_settings):
    _seed_template(icon_settings)
    icons = _icons(icon_settings)
    icons.mkdir()
    (icons / "stray.png").write_bytes(_png())  # on disk but never validated: still registered raster
    (icons / "stray.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><script/></svg>')
    for value in ("missing.svg", "Router.png", "sub/dir.png", "stray.svg", "", 7, ["box.png"]):
        response = await client.patch("/api/library/templates/qemu/veos", json={"icon": value})
        # A wrong type fails request validation; a wrong name fails the edit service.
        assert response.json().get("code", response.status_code) == 422, value
    assert not (icon_settings.USER_TEMPLATES_DIR / "veos.yml").exists()
    accepted = await client.patch("/api/library/templates/qemu/veos", json={"icon": "stray.png"})
    assert accepted.json()["data"]["icon"] == "stray.png"


@pytest.mark.asyncio
async def test_template_create_accepts_a_registered_icon_only(client, icon_settings):
    await _upload(client, "cloud.svg", ICON_SVG)
    created = await client.post(
        "/api/library/templates",
        json={"key": "fresh", "type": "qemu", "name": "Fresh", "icon": "cloud.svg"},
    )
    assert created.json()["code"] == 200
    assert created.json()["data"]["icon"] == "cloud.svg"
    rejected = await client.post(
        "/api/library/templates",
        json={"key": "other", "type": "qemu", "name": "Other", "icon": "missing.svg"},
    )
    assert rejected.json()["code"] == 422
    assert not (icon_settings.USER_TEMPLATES_DIR / "other.yml").exists()


@pytest.mark.asyncio
async def test_yaml_import_keeps_a_reference_to_artwork_that_is_missing_or_arrives_later(client, icon_settings):
    body = "type: qemu\nname: Edge\nicon: edge-router.png\n"
    imported = await client.post(
        "/api/library/templates/upload", files={"file": ("edge.yml", body.encode())}
    )
    assert imported.json()["code"] == 200, imported.json()
    assert imported.json()["data"]["custom_icon"] == "edge-router.png"
    # Until the artwork exists the canvas keeps its built-in glyph: the
    # reference is not among the registered assets, and nothing else changed.
    assert TemplateService().build_node_catalog()["icon_assets"] == []
    assert TemplateService().get_template("qemu", "edge").icon_type == "router"
    # The same reference made explicitly through the form is still refused.
    refused = await client.post(
        "/api/library/templates",
        json={"key": "edge2", "type": "qemu", "name": "Edge 2", "icon": "edge-router.png"},
    )
    assert refused.json()["code"] == 422
    # The artwork may arrive afterwards; the stored reference then resolves
    # without the template being touched.
    assert (await _upload(client, "edge-router.png", _png(8, 8))).json()["code"] == 200
    assert TemplateService().build_node_catalog()["icon_assets"] == ["edge-router.png"]
    assert TemplateService().get_template("qemu", "edge").icon == "edge-router.png"
    assert yaml.safe_load((icon_settings.USER_TEMPLATES_DIR / "qemu" / "edge.yml").read_text())["icon"] == "edge-router.png"


@pytest.mark.asyncio
async def test_template_icon_edits_stay_admin_gated(client, icon_settings):
    await _upload(client, "cloud.svg", ICON_SVG)
    async with await _client(EDITOR) as editor:
        for method, path, payload in (
            ("patch", "/api/library/templates/qemu/veos", {"icon": "cloud.svg"}),
            ("post", "/api/library/templates", {"key": "fresh", "type": "qemu", "name": "Fresh", "icon": "cloud.svg"}),
        ):
            response = await getattr(editor, method)(path, json=payload)
            assert response.status_code == 403, (method, path)
    assert list(icon_settings.USER_TEMPLATES_DIR.iterdir()) == [_icons(icon_settings)]


@pytest.mark.asyncio
async def test_paired_template_children_stay_locked(client, icon_settings):
    await _upload(client, "cloud.svg", ICON_SVG)
    paired = icon_settings.USER_TEMPLATES_DIR / "pair.yml"
    paired.write_text(
        "kind: paired\nname: Pair\nnodes:\n  - id: a\n    type: qemu\n    template: veos\n"
        "    image: none\nlinks: []\n"
    )
    _seed_template(icon_settings)
    response = await client.patch("/api/library/templates/qemu/pair__a", json={"icon": "cloud.svg"})
    assert response.json()["code"] == 422
    assert "Paired-template" in response.json()["message"]


@pytest.mark.asyncio
async def test_legacy_template_icon_keeps_its_yaml_key_and_falls_back(client, icon_settings):
    icons = _icons(icon_settings)
    icons.mkdir()
    (icons / "installed.png").write_bytes(_png(8, 8))
    (icons / "vendor.svg").write_bytes(ICON_SVG)
    _seed_template(icon_settings, "csr", body="type: qemu\nname: CSR\nicon: installed.png\n")
    _seed_template(icon_settings, "wan", body="type: qemu\nname: WAN\nicon: vendor.svg\n")
    _seed_template(icon_settings, "old", body="type: qemu\nname: Old\nicon: missing.png\n")
    service = TemplateService()
    assert service.get_template("qemu", "csr").icon == "installed.png"
    assert service.get_template("qemu", "wan").icon == "vendor.svg"
    # A legacy reference to a missing file is kept verbatim; the canvas
    # resolves it through icon_assets and falls back to the built-in glyph.
    assert service.get_template("qemu", "old").icon == "missing.png"
    assert "missing.png" not in service.build_node_catalog()["icon_assets"]
    listed = (await client.get("/api/library/icons")).json()["data"]["icons"]
    usage = {icon["filename"]: icon["used_by"] for icon in listed}
    assert usage == {
        "installed.png": [{"type": "qemu", "key": "csr", "name": "CSR"}],
        "vendor.svg": [{"type": "qemu", "key": "wan", "name": "WAN"}],
    }
    dimensions = {icon["filename"]: (icon["width"], icon["height"]) for icon in listed}
    assert dimensions == {"installed.png": (8, 8), "vendor.svg": (24, 24)}
    # Editing another field of a legacy template leaves the icon line alone.
    await client.patch("/api/library/templates/qemu/csr", json={"description": "edited"})
    shadow = (icon_settings.USER_TEMPLATES_DIR / "csr.yml").read_text()
    assert yaml.safe_load(shadow)["icon"] == "installed.png"
