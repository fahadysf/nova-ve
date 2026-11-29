# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Icon asset validation (#422).

Pure checks on icon bytes and file names — nothing here imports the rest of
the application, so both the template registry and the library service can
share one definition of a *registered* icon:

* PNG: the signature, every chunk's CRC, the required chunk order
  (``IHDR`` first, a palette before the image data of a palette image,
  consecutive ``IDAT`` chunks, ``IEND`` last) and — decisively — the decoded
  image itself: the compressed stream must inflate to exactly the scanlines
  the header describes, each opening with a valid filter byte. The published
  image is rebuilt from the header, palette, a few fixed-size colour and
  transparency chunks, and the image data alone: text, time, EXIF, colour
  profiles and every other ancillary chunk (compressed or not) are dropped,
  and animation (APNG) is refused. The only compressed stream that is ever
  delivered is therefore the one the decoded-data guard checked.
* SVG: a static image only. The root must be the SVG namespace with a
  bounded ``viewBox``; every element, attribute and style declaration must
  be on an allowlist of shapes and gradients. Scripts, event handlers,
  animation, foreign content, style sheets, document types, processing
  instructions, ``<use>`` (unbounded expansion) and every non-local
  reference are rejected. The one reference kept is inert: a paint may name
  a gradient of the same file (``url(#id)``), and a gradient may inherit
  from another.

Error messages name the offending element or attribute but never echo file
contents or host paths.
"""

from __future__ import annotations

import math
import os
import re
import struct
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO

MAX_ICON_BYTES = 256 * 1024
MAX_ICON_DIMENSION = 1024
MAX_VIEWBOX_EDGE = 4096
# Whole multipart body accepted for one icon upload: the icon plus its
# envelope (boundary, part headers, the quoted file name).
MAX_ICON_UPLOAD_BYTES = MAX_ICON_BYTES + 8 * 1024
# Bytes read from an unvalidated raster icon on disk to report its size.
_PNG_HEADER_BYTES = 33

# Serving: every format an operator may have installed by hand (#422 keeps
# the legacy raster behaviour). Upload accepts the two listed in
# ``UPLOADABLE_ICON_SUFFIXES`` and validates their content.
ICON_MEDIA_TYPES = {
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
UPLOADABLE_ICON_SUFFIXES = (".png", ".svg")

# Category placeholders resolve to a built-in glyph, never to a file. An
# uploaded file with one of these names would silently restyle every node
# that falls back to its category, so the names are reserved.
ICON_TYPE_TO_FILENAME = {
    "router": "Router.png",
    "server": "Server.png",
    "switch": "Switch.png",
    "firewall": "Firewall.png",
    "host": "Server.png",
}
RESERVED_ICON_NAMES = frozenset(name.casefold() for name in ICON_TYPE_TO_FILENAME.values())


class IconInvalid(ValueError):
    """The bytes or file name are not an acceptable icon."""


class IconTooLarge(IconInvalid):
    pass


class IconNameConflict(IconInvalid):
    pass


@dataclass(frozen=True)
class IconAsset:
    """A validated upload ready to be published.

    ``content`` is what gets stored and served: the SVG as uploaded, or the
    PNG reduced to its image data (see :func:`validate_png`).
    """

    filename: str
    media_type: str
    size: int
    width: int
    height: int
    content: bytes


@dataclass(frozen=True)
class IconFile:
    """A registered icon as read from disk."""

    path: Path
    media_type: str
    #: Size and modification time taken from the descriptor of that very
    #: read: nothing looks the file up again, so it may vanish afterwards
    #: without breaking a listing that is already holding this entry.
    size: int
    modified: float
    dimensions: tuple[int, int] | None
    #: The validated SVG bytes, to be served exactly as read. Raster icons
    #: keep their previous behaviour and are served from ``path``.
    content: bytes | None


# ------------------------------------------------------------------ names

def safe_icon_filename(filename: str) -> str:
    """The name an upload is stored under: its own, when that is safe.

    A safe name is a plain NFC-normalised base name — no path separators,
    control or format characters, leading dot, or reserved category
    placeholder — with an uploadable extension inside the filesystem limit.
    """
    name = unicodedata.normalize("NFC", filename)
    if (
        not name
        or len(name.encode("utf-8", "surrogatepass")) > 255
        or name.startswith(".")
        or any(character in name for character in ("/", "\\"))
        or any(unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in name)
    ):
        raise IconInvalid("Use a plain file name without folders, control characters, or a leading dot.")
    suffix = name[name.rfind(".") :].lower() if "." in name else ""
    if suffix not in UPLOADABLE_ICON_SUFFIXES:
        raise IconInvalid("Choose a PNG or SVG file. The file name must end in .png or .svg.")
    if name.casefold() in RESERVED_ICON_NAMES:
        raise IconNameConflict(
            f"{name} is a built-in icon category name. Rename the file and upload it again."
        )
    return name


# ------------------------------------------------------------------- PNG

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_CHUNK_TYPE = re.compile(rb"^[A-Za-z]{4}$")
_PNG_HEADER = struct.Struct(">IIBBBBB")
# colour type → (samples per pixel, allowed bit depths)
_PNG_COLOURS = {0: (1, {1, 2, 4, 8, 16}), 2: (3, {8, 16}), 3: (1, {1, 2, 4, 8}), 4: (2, {8, 16}), 6: (4, {8, 16})}
# Adam7 interlacing: (column start, row start, column step, row step) per pass.
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
# Ancillary chunks kept in a published image, with their (minimum, maximum)
# byte lengths. Each is small and uncompressed; a kept chunk of an unexpected
# length for the image's colour type is dropped like any other.
_PNG_KEPT = {
    b"cHRM": (32, 32), b"gAMA": (4, 4), b"sRGB": (1, 1), b"pHYs": (9, 9),
    b"sBIT": (1, 4), b"bKGD": (1, 6), b"hIST": (2, 512), b"tRNS": (1, 256),
}
_PNG_EXACT_BY_COLOUR = {b"sBIT": {0: 1, 2: 3, 3: 3, 4: 2, 6: 4}, b"bKGD": {0: 2, 2: 6, 3: 1, 4: 2, 6: 6}, b"tRNS": {0: 2, 2: 6}}
_PNG_APNG = frozenset({b"acTL", b"fcTL", b"fdAT"})
_PNG_INCOMPLETE = "The PNG file is incomplete. Export it again and retry."
_PNG_DAMAGED = "The PNG file is damaged. Export it again and retry."


@dataclass(frozen=True)
class PngImage:
    width: int
    height: int
    #: Signature, the kept chunks and ``IEND`` — nothing else is delivered.
    content: bytes


def _scanline_lengths(width: int, height: int, bits_per_pixel: int, interlace: int) -> list[int]:
    """Byte length of every scanline of the decoded image, in stream order:
    one filter byte plus the packed samples of that line."""
    if interlace == 0:
        lines = [(width, height)]
    else:
        lines = [
            ((width - left + step - 1) // step, (height - top + row_step - 1) // row_step)
            for left, top, step, row_step in _ADAM7
        ]
    return [
        1 + (count * bits_per_pixel + 7) // 8
        for count, rows in lines
        for _ in range(rows)
        if count > 0
    ]


def _png_kept(kind: bytes, length: int, colour: int, palette_entries: int) -> bool:
    """Whether an ancillary chunk belongs in the published image."""
    limits = _PNG_KEPT.get(kind)
    if limits is None:
        return False
    exact = _PNG_EXACT_BY_COLOUR.get(kind)
    if exact is not None:
        if colour == 3:
            return kind == b"tRNS" and 1 <= length <= palette_entries
        return exact.get(colour) == length
    if kind == b"hIST":
        return colour == 3 and length == 2 * palette_entries
    return limits[0] <= length <= limits[1]


def png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Size declared by a PNG header, without validating the image."""
    if len(data) < _PNG_HEADER_BYTES or not data.startswith(_PNG_SIGNATURE) or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def validate_png(data: bytes) -> PngImage:
    """Validate a PNG and return it as published, with its ``(width, height)``."""
    if not data.startswith(_PNG_SIGNATURE):
        raise IconInvalid("The file is not a PNG image.")
    offset = len(_PNG_SIGNATURE)
    header: tuple[int, int, int, int] | None = None  # width, height, bit depth, colour type
    interlace = 0
    palette_entries = 0
    compressed = bytearray()
    data_ended = False  # a non-IDAT chunk followed the image data
    kept: list[bytes] = []
    while True:
        start = offset
        if offset + 12 > len(data):
            raise IconInvalid(_PNG_INCOMPLETE)
        length = int.from_bytes(data[offset : offset + 4], "big")
        kind = data[offset + 4 : offset + 8]
        if length > 0x7FFFFFFF or offset + 12 + length > len(data):
            raise IconInvalid(_PNG_INCOMPLETE)
        body = data[offset + 8 : offset + 8 + length]
        checksum = int.from_bytes(data[offset + 8 + length : offset + 12 + length], "big")
        if zlib.crc32(kind + body) & 0xFFFFFFFF != checksum or not _PNG_CHUNK_TYPE.match(kind):
            raise IconInvalid(_PNG_DAMAGED)
        offset += 12 + length

        if header is None:
            if kind != b"IHDR" or length != 13:
                raise IconInvalid(_PNG_DAMAGED)
            width, height, depth, colour, compression, filter_method, interlace = _PNG_HEADER.unpack(body)
            if (
                colour not in _PNG_COLOURS
                or depth not in _PNG_COLOURS[colour][1]
                or compression != 0
                or filter_method != 0
                or interlace not in (0, 1)
            ):
                raise IconInvalid("The PNG file uses an unsupported colour mode. Export it as 8-bit RGB or RGBA.")
            if not 0 < width <= MAX_ICON_DIMENSION or not 0 < height <= MAX_ICON_DIMENSION:
                raise IconInvalid(f"Icons must be at most {MAX_ICON_DIMENSION}×{MAX_ICON_DIMENSION} pixels.")
            header = (width, height, depth, colour)
            kept.append(data[start:offset])
        elif kind == b"IHDR":
            raise IconInvalid(_PNG_DAMAGED)
        elif kind == b"IEND":
            if length != 0 or offset != len(data) or not compressed:
                raise IconInvalid(_PNG_INCOMPLETE)
            kept.append(data[start:offset])
            break
        elif kind == b"PLTE":
            if palette_entries or compressed or header[3] not in (2, 3, 6):
                raise IconInvalid(_PNG_DAMAGED)
            if not length or length % 3 or length // 3 > min(2**header[2], 256):
                raise IconInvalid(_PNG_DAMAGED)
            palette_entries = length // 3
            kept.append(data[start:offset])
        elif kind == b"IDAT":
            # Consecutive, after the palette a palette image needs.
            if data_ended or (header[3] == 3 and not palette_entries):
                raise IconInvalid(_PNG_DAMAGED)
            compressed += body
            kept.append(data[start:offset])
        elif kind in _PNG_APNG:
            raise IconInvalid("Animated PNG files are not supported. Export a single-frame PNG.")
        elif kind[0] & 0x20 == 0:
            # A critical chunk this decoder does not know cannot be skipped.
            raise IconInvalid("The PNG file uses an unsupported chunk. Export it again as a standard PNG.")
        else:
            # Ancillary: only the colour and transparency chunks that precede
            # the image data survive; all other metadata is dropped.
            if not compressed and _png_kept(kind, length, header[3], palette_entries):
                kept.append(data[start:offset])
            elif compressed:
                data_ended = True

    width, height, depth, colour = header
    lengths = _scanline_lengths(width, height, _PNG_COLOURS[colour][0] * depth, interlace)
    expected = sum(lengths)
    try:
        inflater = zlib.decompressobj()
        # The header bounds the output: at most 1024 × (1 + 1024 × 8) bytes.
        raw = inflater.decompress(bytes(compressed), expected + 1)
    except zlib.error:
        raise IconInvalid(_PNG_DAMAGED) from None
    if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail or len(raw) != expected:
        raise IconInvalid(_PNG_INCOMPLETE)
    position = 0
    for length in lengths:
        if raw[position] > 4:
            raise IconInvalid(_PNG_DAMAGED)
        position += length
    return PngImage(width, height, _PNG_SIGNATURE + b"".join(kept))


# ------------------------------------------------------------------- SVG

SVG_MEDIA_TYPE = "image/svg+xml"
_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_XLINK_HREF = f"{{{_XLINK_NS}}}href"
_XML_DECLARATION = re.compile(
    r'^\s*<\?xml\s+version="[^"]*"(?:\s+encoding="utf-?8")?(?:\s+standalone="(?:yes|no)")?\s*\?>',
    re.IGNORECASE,
)

# The supported static subset: shapes, grouping, and gradients. Deliberately
# absent: script, foreignObject, animation and the other interactive or
# animated elements, text and fonts, style, image, feImage, filter
# primitives, a, use and symbol (element expansion is not bounded here),
# mask, clipPath, pattern and marker, and anything foreign.
_SVG_ELEMENTS = frozenset(
    {
        "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
        "defs", "title", "desc", "linearGradient", "radialGradient", "stop",
    }
)
_SVG_TEXT_ELEMENTS = frozenset({"title", "desc"})
_SVG_GRADIENTS = frozenset({"linearGradient", "radialGradient"})
# ``href``/``xlink:href`` exist in the subset only as gradient inheritance.
_SVG_REFERENCE_ATTRIBUTES = frozenset({"href", "xlink:href"})
# Paints may name a gradient of the same file: ``fill="url(#id)"``.
_SVG_PAINT_ATTRIBUTES = frozenset({"fill", "stroke"})
_SVG_ATTRIBUTES = frozenset(
    {
        "id", "class", "style", "transform", "d", "points", "viewBox", "preserveAspectRatio",
        "xmlns", "xmlns:xlink", "href", "xlink:href",
        "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "width", "height",
        "offset", "stop-color", "stop-opacity", "gradientUnits", "gradientTransform", "spreadMethod",
        "overflow", "display", "visibility", "opacity", "color",
        "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity",
        "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
        "stroke-miterlimit",
    }
)
_SVG_TRANSFORM_ATTRIBUTES = frozenset({"transform", "gradientTransform"})
_SVG_TRANSFORM = re.compile(r"^\s*(?:(?:none|[A-Za-z]+\([^()]*\))\s*)*$")
_SVG_TRANSFORM_FUNCTIONS = frozenset({"matrix", "translate", "scale", "rotate", "skewX", "skewY"})
_SVG_PATH = re.compile(r"^[-A-Za-z0-9.,\s]*$")
_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_SVG_NUMBER = re.compile(rf"^\s*({_NUMBER})(?:px|em|ex|pt|pc|mm|cm|in|%)?\s*$")
_SVG_ROOT_SIZE = re.compile(rf"^\s*({_NUMBER})(?:px)?\s*$")
_SVG_VIEWBOX = re.compile(rf"^\s*({_NUMBER})[\s,]+({_NUMBER})[\s,]+({_NUMBER})[\s,]+({_NUMBER})\s*$")
_SVG_LOCAL_FRAGMENT = re.compile(r"^#([A-Za-z_][\w.:-]*)$")
_SVG_LOCAL_PAINT = re.compile(r"^\s*url\(\s*#([A-Za-z_][\w.:-]*)\s*\)\s*$")
_SVG_ASPECT = re.compile(r"^(?:none|x(?:Min|Mid|Max)Y(?:Min|Mid|Max)(?:\s+(?:meet|slice))?)?$")
_SVG_CLASS = re.compile(r"^\w[\w\s-]*$")
_SVG_STYLE_DECLARATION = re.compile(r"^\s*([A-Za-z-]+)\s*:\s*(.*?)\s*$")
_SVG_STYLE_PROPERTIES = frozenset(
    {
        "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity",
        "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
        "stroke-miterlimit", "opacity", "color", "display", "visibility", "stop-color",
        "stop-opacity",
    }
)
# ``url()`` is not among them: paints reference gradients with the fill attribute.
_SVG_STYLE_FUNCTIONS = frozenset({"rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch"})
_SVG_FUNCTION = re.compile(r"([A-Za-z-]+)\s*\(")
_SVG_NUMERIC_ATTRIBUTES = frozenset(
    {
        "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "offset",
        "stroke-width", "stroke-opacity", "fill-opacity", "opacity", "stroke-dashoffset",
        "stroke-miterlimit", "stop-opacity",
    }
)
_SVG_MAX_ELEMENTS = 5000
_SVG_MAX_ATTRIBUTES = 64
_SVG_MAX_DEPTH = 32


def _svg_number(value: str, what: str) -> float:
    match = _SVG_NUMBER.match(value)
    if match is None or not math.isfinite(number := float(match.group(1))):
        raise IconInvalid(f"The SVG has an invalid {what} value.")
    return number


def _check_transform(value: str, what: str) -> None:
    if not _SVG_TRANSFORM.match(value):
        raise IconInvalid(f"The SVG has an invalid {what} value.")
    for name in _SVG_FUNCTION.findall(value):
        if name not in _SVG_TRANSFORM_FUNCTIONS:
            raise IconInvalid(f"The SVG uses the unsupported {what} function {name}().")


def _check_style(value: str) -> None:
    for declaration in value.split(";"):
        if not declaration.strip():
            continue
        match = _SVG_STYLE_DECLARATION.match(declaration)
        if match is None or match.group(1) not in _SVG_STYLE_PROPERTIES:
            raise IconInvalid(
                f"The SVG style attribute sets the unsupported property {declaration.split(':')[0].strip()}."
            )
        setting = match.group(2)
        # No escapes, comments, at-rules or markup: nothing can hide a
        # reference the function check below does not see.
        if any(character in setting for character in ("\\", "/", "*", "@", "<", "&", "!")):
            raise IconInvalid("The SVG style attribute contains an unsupported value.")
        for name in _SVG_FUNCTION.findall(setting):
            if name.lower() not in _SVG_STYLE_FUNCTIONS:
                raise IconInvalid(f"The SVG style attribute uses the unsupported function {name}().")


def inspect_svg(data: bytes) -> tuple[int, int]:
    """Validate a static SVG and return its ``(width, height)`` from the ``viewBox``."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise IconInvalid("The SVG file must be UTF-8 text.") from None
    text = text.removeprefix("\ufeff")
    text = _XML_DECLARATION.sub("", text, count=1)
    if "<!DOCTYPE" in text or "<!ENTITY" in text or "<?" in text:
        raise IconInvalid("The SVG must be a plain static image: remove its document type and processing instructions.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise IconInvalid("The SVG file is malformed. Export it again and retry.") from None
    if root.tag != f"{{{_SVG_NS}}}svg":
        raise IconInvalid("The file is not an SVG image.")

    # First pass: element names, depth, size and the ids of the gradients, so
    # every reference can be resolved against the whole document before it
    # is trusted.
    gradients: set[str] = set()
    identifiers: set[str] = set()  # every id, to refuse duplicates
    nodes: list[tuple[ET.Element, str, int]] = []
    pending = [(root, 0)]
    while pending:
        element, depth = pending.pop()
        name = _svg_element_name(element)
        if name not in _SVG_ELEMENTS:
            raise IconInvalid(f"The SVG contains the unsupported element {element.tag.split('}')[-1]}.")
        if depth > _SVG_MAX_DEPTH or len(nodes) >= _SVG_MAX_ELEMENTS:
            raise IconInvalid("The SVG is too deeply nested or has too many elements.")
        if len(element.attrib) > _SVG_MAX_ATTRIBUTES:
            raise IconInvalid("The SVG has an element with too many attributes.")
        element_id = element.get("id")
        if element_id is not None:
            if element_id in identifiers:
                raise IconInvalid("The SVG repeats an element id.")
            identifiers.add(element_id)
            if name in _SVG_GRADIENTS:
                gradients.add(element_id)
        nodes.append((element, name, depth))
        pending.extend((child, depth + 1) for child in element)

    dimensions: tuple[int, int] | None = None
    for element, name, depth in nodes:
        _check_element_text(element, name)
        for raw, value in element.attrib.items():
            attribute = "xlink:href" if raw == _XLINK_HREF else raw
            if raw.startswith("{") and raw != _XLINK_HREF:
                raise IconInvalid(f"The SVG uses the unsupported attribute {raw[1:].partition('}')[2]} on {name}.")
            if attribute not in _SVG_ATTRIBUTES:
                raise IconInvalid(f"The SVG uses the unsupported attribute {attribute} on {name}.")
            _check_attribute(name, attribute, value, gradients, is_root=depth == 0)
        if depth == 0:
            dimensions = _check_root(element)

    if dimensions is None:  # pragma: no cover — the root is always visited
        raise IconInvalid("The SVG needs a viewBox so it scales to the icon box.")
    return dimensions


def _svg_element_name(element: ET.Element) -> str | None:
    """Local name of an SVG-namespaced element; ``None`` for anything else."""
    tag = element.tag
    if not tag.startswith("{"):
        return None
    namespace, _, name = tag[1:].partition("}")
    return name if namespace == _SVG_NS else None


def _check_element_text(element: ET.Element, name: str) -> None:
    if name in _SVG_TEXT_ELEMENTS:
        return
    if (element.text or "").strip() or any((child.tail or "").strip() for child in element):
        raise IconInvalid(f"The SVG contains text content inside {name}; only vector shapes are allowed.")


def _check_attribute(
    name: str, attribute: str, value: str, gradients: set[str], *, is_root: bool
) -> None:
    if len(value) > 1024 or any(
        unicodedata.category(character) in {"Cc", "Cs"} and character not in "\t\n\r" for character in value
    ):
        raise IconInvalid(f"The SVG attribute {attribute} on {name} has an invalid value.")

    if attribute in _SVG_REFERENCE_ATTRIBUTES:
        # The one reference kept: a gradient inheriting from a gradient of
        # this file. Any other element, file, or unmatched id is rejected.
        target = _SVG_LOCAL_FRAGMENT.match(value)
        if name not in _SVG_GRADIENTS or target is None or target.group(1) not in gradients:
            raise IconInvalid("SVG references may only point at a gradient inside the same file.")
        return
    if attribute == "xmlns":
        if value != _SVG_NS:
            raise IconInvalid("The SVG declares an unexpected default namespace.")
        return
    if attribute == "xmlns:xlink":
        if value != _XLINK_NS:
            raise IconInvalid("The SVG declares an unexpected xlink namespace.")
        return
    if attribute == "style":
        _check_style(value)
    elif attribute in _SVG_TRANSFORM_ATTRIBUTES:
        _check_transform(value, attribute)
    elif attribute in ("d", "points"):
        if not _SVG_PATH.match(value):
            raise IconInvalid(f"The SVG has an invalid {attribute} value on {name}.")
    elif attribute == "viewBox":
        _parse_view_box(value)
    elif attribute == "preserveAspectRatio":
        if not _SVG_ASPECT.match(value):
            raise IconInvalid("The SVG has an invalid preserveAspectRatio value.")
    elif attribute == "class":
        if not _SVG_CLASS.match(value):
            raise IconInvalid("The SVG has an invalid class value.")
    elif attribute in _SVG_NUMERIC_ATTRIBUTES or (attribute in ("width", "height") and is_root):
        number = _svg_number(value, attribute)
        if attribute in ("width", "height") and is_root and not 0 < number <= MAX_ICON_DIMENSION:
            raise IconInvalid(f"SVG icons must be at most {MAX_ICON_DIMENSION}×{MAX_ICON_DIMENSION} pixels.")
    else:
        # Paints and keyword values (fill, stroke, gradientUnits, display, …).
        # The only function allowed is a paint naming a gradient of this
        # file, so no attribute can point at another resource.
        paint = _SVG_LOCAL_PAINT.match(value)
        if ("(" in value or ")" in value) and (
            attribute not in _SVG_PAINT_ATTRIBUTES or paint is None or paint.group(1) not in gradients
        ):
            raise IconInvalid("SVG paints may only reference a gradient inside the same file.")


def _parse_view_box(value: str) -> tuple[float, float, float, float]:
    match = _SVG_VIEWBOX.match(value)
    if match is None:
        raise IconInvalid("The SVG needs a valid viewBox so it scales to the icon box.")
    numbers = tuple(float(part) for part in match.groups())
    if not all(math.isfinite(number) for number in numbers) or abs(numbers[0]) > 1e6 or abs(numbers[1]) > 1e6:
        raise IconInvalid("The SVG has an invalid viewBox.")
    width, height = numbers[2], numbers[3]
    if not 0 < width <= MAX_VIEWBOX_EDGE or not 0 < height <= MAX_VIEWBOX_EDGE:
        raise IconInvalid(f"The SVG viewBox must be positive and at most {MAX_VIEWBOX_EDGE}×{MAX_VIEWBOX_EDGE}.")
    return numbers


def _check_root(root: ET.Element) -> tuple[int, int]:
    """Validate the root element; return the icon size taken from its ``viewBox``."""
    if root.get("viewBox") is None:
        raise IconInvalid("The SVG needs a viewBox so it scales to the icon box.")
    for attribute in ("width", "height"):
        value = root.get(attribute)
        if value is not None and not _SVG_ROOT_SIZE.match(value):
            raise IconInvalid(f"The SVG {attribute} must be a plain number of pixels.")
    _, _, width, height = _parse_view_box(root.get("viewBox", ""))
    return round(width), round(height)


# ------------------------------------------------------------ validation

def validate_icon(filename: str, data: bytes) -> IconAsset:
    """Validate an upload's name and bytes; return the asset to publish."""
    name = safe_icon_filename(filename)
    if len(data) > MAX_ICON_BYTES:
        raise IconTooLarge(f"Icons must be {MAX_ICON_BYTES // 1024} KiB or smaller.")
    media_type = ICON_MEDIA_TYPES[name[name.rfind(".") :].lower()]
    if media_type == SVG_MEDIA_TYPE:
        width, height = inspect_svg(data)
        return IconAsset(name, media_type, len(data), width, height, data)
    image = validate_png(data)
    return IconAsset(name, media_type, len(image.content), image.width, image.height, image.content)


# ----------------------------------------------------------------- files

def _open_regular(path: Path) -> tuple[BinaryIO, os.stat_result] | None:
    """Open ``path`` without following a final symlink and return the stream
    with its descriptor's stat — or ``None`` unless it is a regular file.

    The kind is checked on the descriptor itself, so what is read is exactly
    what was checked: a later rename or replacement cannot swap it.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        stream = os.fdopen(descriptor, "rb")
    except OSError:  # pragma: no cover — a descriptor that just opened closes cleanly
        os.close(descriptor)
        return None
    try:
        stat = os.fstat(stream.fileno())
    except OSError:  # pragma: no cover
        stream.close()
        return None
    if not S_ISREG(stat.st_mode):
        stream.close()
        return None
    return stream, stat


def read_file_prefix(path: Path, length: int) -> tuple[bytes, os.stat_result] | None:
    """The first ``length`` bytes of the regular file at ``path`` with the
    descriptor's stat (same safety rules as :func:`read_svg_asset`), or ``None``."""
    opened = _open_regular(path)
    if opened is None:
        return None
    stream, stat = opened
    with stream:
        try:
            return stream.read(length), stat
        except OSError:
            return None


def read_svg_asset(path: Path) -> tuple[bytes, tuple[int, int], os.stat_result] | None:
    """The bytes of the static SVG at ``path``, its size and the file's stat,
    or ``None`` for anything that is not a bounded, valid static SVG.

    One bounded read; the returned bytes are the ones that were validated,
    so a caller serves them as-is instead of opening the path again.
    """
    opened = _open_regular(path)
    if opened is None:
        return None
    stream, stat = opened
    with stream:
        if stat.st_size > MAX_ICON_BYTES:
            return None
        try:
            data = stream.read(MAX_ICON_BYTES + 1)
        except OSError:
            return None
    # Shorter than its size (rewritten while read) or longer than the limit.
    if len(data) != stat.st_size:
        return None
    try:
        return data, inspect_svg(data), stat
    except IconInvalid:
        return None
