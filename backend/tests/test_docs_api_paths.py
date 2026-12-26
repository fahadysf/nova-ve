# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Every API path the documentation names is served by a route (#458).

The docs quote endpoints in prose and in ``curl`` examples. When a route is
renamed or removed, the text keeps quoting it and nothing fails, which is
how several stale paths survived until the 2026-11-29 documentation pass.
This test reads the public docs and checks each ``/api/...`` literal against
the application's routes. Implementation plans under
``docs/superpowers/plans/`` describe routes they will add and are excluded;
design specs and user documentation remain covered.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Served by FastAPI next to the routes, so absent from the route table.
NON_ROUTE_PATHS = frozenset({"/api/docs", "/api/redoc", "/api/openapi.json"})

_PATH_TOKEN = re.compile(r"/api/[A-Za-z0-9_.\-/{}<>]*")


def normalize_path(path: str) -> str:
    """Replace every placeholder — ``{lab_path}``, ``{lab_path:path}``,
    ``<node-id>`` — with ``{}``, so ``/api/labs/{lab}`` and a route's
    ``/api/labs/{lab_path}`` compare equal."""
    return re.sub(r"\{[^}]*\}", "{}", re.sub(r"<[^>]*>", "{}", path))


def route_patterns(routes: Iterable[str]) -> List[Tuple[str, "re.Pattern[str]"]]:
    """``(normalized path, regex)`` per route, every parameter matching one
    path segment. A concrete example such as ``/api/labs/my-lab.json`` then
    matches ``/api/labs/{lab_path}``.

    ``:path`` parameters are deliberately not allowed to span segments. The
    backend has catch-all routes (``GET /api/labs/{lab_path:path}``), and with
    their free-form matching every ``/api/labs/...`` literal would count as
    served. A documented literal writes the lab as one placeholder, so one
    segment is the right width here.
    """
    patterns: List[Tuple[str, "re.Pattern[str]"]] = []
    for route in routes:
        pattern = ""
        for part in re.split(r"(\{[^}]*\})", route):
            pattern += "[^/]+" if part.startswith("{") and part.endswith("}") else re.escape(part)
        patterns.append((normalize_path(route), re.compile(pattern)))
    return patterns


def documented_api_paths(text: str, routes: Iterable[str]) -> List[Tuple[int, str]]:
    """``(line number, literal)`` of every ``/api/...`` literal in ``text``
    that no route serves, no route sits below, and FastAPI does not serve
    itself."""
    patterns = route_patterns(routes)
    unknown: List[Tuple[int, str]] = []
    for match in _PATH_TOKEN.finditer(text):
        token = match.group(0).rstrip(".,;:")
        if "*" in token or "..." in token or token in ("/api", "/api/"):
            continue
        path = normalize_path(token)
        served = path in NON_ROUTE_PATHS or any(regex.fullmatch(path) for _, regex in patterns)
        # A namespace such as ``/api/labs`` or ``/api/cluster/hosts`` names
        # the routes below it.
        namespaced = any(normalized.startswith(path.rstrip("/") + "/") for normalized, _ in patterns)
        if not served and not namespaced:
            unknown.append((text.count("\n", 0, match.start()) + 1, token))
    return unknown


def is_implementation_plan(path: Path) -> bool:
    try:
        path.relative_to(REPO_ROOT / "docs" / "superpowers" / "plans")
    except ValueError:
        return False
    return path.suffix == ".md"


def public_docs() -> Sequence[Path]:
    docs = sorted(
        path for path in (REPO_ROOT / "docs").rglob("*.md")
        if not is_implementation_plan(path)
    )
    docs += [REPO_ROOT / name for name in ("README.md", "CONTRIBUTING.md") if (REPO_ROOT / name).is_file()]
    return docs


def test_implementation_plan_detection_is_limited_to_the_plan_directory() -> None:
    assert is_implementation_plan(REPO_ROOT / "docs/superpowers/plans/feature.md")
    assert not is_implementation_plan(REPO_ROOT / "docs/superpowers/specs/feature.md")
    assert not is_implementation_plan(REPO_ROOT / "docs/user-guides/plans/feature.md")


def test_api_path_literals_in_the_docs_are_served() -> None:
    routes = [route.path for route in app.routes if isinstance(route, APIRoute)]
    problems: List[str] = []
    for path in public_docs():
        for number, token in documented_api_paths(path.read_text(encoding="utf-8"), routes):
            problems.append(f"{path.relative_to(REPO_ROOT)}:{number}: {token}")

    assert not problems, "Documentation names API paths that no route serves:\n" + "\n".join(problems)


def test_placeholders_namespaces_and_examples_are_accepted() -> None:
    routes = [
        "/api/labs/{lab_path:path}/nodes/{node_id}",
        "/api/labs/build",
        "/api/cluster/hosts/{host_id}/check",
    ]
    page = "\n".join(
        [
            "Use `GET /api/labs/{lab_path}/nodes/{node_id}`.",
            "Or `/api/labs/my-lab.json/nodes/7?verbose=1`, `/api/labs/<lab>/nodes` and `/api/labs/build`.",
            "Namespaces: `/api/labs`, `/api/cluster/hosts`. Docs UI: `/api/docs`, `/api/redoc`.",
            "Wildcards and abbreviations: `/api/*`, `/api/labs/.../start`, `/api`.",
        ]
    )

    assert documented_api_paths(page, routes) == []


def test_stale_api_paths_are_reported_with_their_line() -> None:
    routes = ["/api/labs/build", "/api/labs/{lab_path:path}/nodes/{node_id}/start"]
    page = "\n".join(
        [
            "Fine: `/api/labs/build` and `/api/labs/{lab_path}/nodes/3/start`.",
            "Gone: `/api/labs/old-endpoint` and `/api/labs/{lab_path}/nodes/{node_id}/restart`.",
            "Also gone: curl http://host/api/system/gone and `/api/cluster`.",
        ]
    )

    assert documented_api_paths(page, routes) == [
        (2, "/api/labs/old-endpoint"),
        (2, "/api/labs/{lab_path}/nodes/{node_id}/restart"),
        (3, "/api/system/gone"),
        (3, "/api/cluster"),
    ]


@pytest.mark.parametrize("name", sorted(NON_ROUTE_PATHS))
def test_allowlisted_paths_are_still_served(name: str) -> None:
    """The allowlist must not outlive what FastAPI serves next to the routes."""
    response = TestClient(app).get(name)

    assert response.status_code == 200, f"{name} is allowlisted but no longer served"


REFERENCE_DOC = REPO_ROOT / "docs" / "reference" / "node-config-backup.md"

#: Every versioned NVRAM recovery point route (#796) the reference documents.
NVRAM_RECOVERY_API_PATHS = (
    "POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points",
    "GET /api/labs/{lab}/nodes/{node}/nvram-recovery-points",
    "POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/compare",
    "GET /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}",
    "DELETE /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}",
    "POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}/restore-review",
    "POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}/restore",
    "POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}/apply-restore",
)


def _section(text: str, heading_fragment: str) -> str:
    """The body of the top-level (``##``) section whose heading contains the
    fragment, up to the next top-level heading (or the end of the file),
    with all whitespace collapsed so wrapped lines match plain phrases."""
    body: List[str] = []
    in_section = False
    for line in text.split("\n"):
        if line.startswith("## "):
            if in_section:
                break
            in_section = heading_fragment in line
        elif in_section:
            body.append(line)
    return " ".join(" ".join(body).split())


def test_nvram_recovery_api_paths_are_documented_and_served() -> None:
    """Each versioned NVRAM recovery route is quoted in the reference and the
    API-path checker accepts the literal against the live route table."""
    routes = [route.path for route in app.routes if isinstance(route, APIRoute)]
    normalized = " ".join(REFERENCE_DOC.read_text(encoding="utf-8").split())
    problems: List[str] = []
    for literal in NVRAM_RECOVERY_API_PATHS:
        if literal not in normalized:
            problems.append(f"reference does not quote: {literal}")
        elif documented_api_paths(literal + "\n", routes):
            problems.append(f"no route serves: {literal}")

    assert not problems, "\n".join(problems)


def test_reference_documents_versioned_recovery_points() -> None:
    """The reference covers the storage layout, explicit Saved boot
    semantics, legacy compatibility and metadata-only comparison."""
    text = REFERENCE_DOC.read_text(encoding="utf-8")
    nvram = _section(text, "NVRAM recovery")

    assert "nvram-recovery-points" in text
    assert "nvram-recovery/points/" in nvram
    assert "active.json" in nvram
    assert "next explicit `Saved` boot" in nvram
    assert "ordinary" in nvram
    assert "iol-snapshot.tar" in nvram and "dynamips-snapshot.tar" in nvram
    assert "hash" in nvram and "payload" in nvram


def test_crash_consistent_stays_out_of_nvram_sections() -> None:
    """`crash-consistent` describes the QEMU disk capture only; the NVRAM
    recovery sections never borrow it."""
    text = REFERENCE_DOC.read_text(encoding="utf-8")

    assert "crash-consistent" not in _section(text, "NVRAM recovery")
    assert "crash-consistent" in _section(text, "How the capture works")


def test_nvram_recovery_shapes_match_the_implementation() -> None:
    """Pin the exact per-side comparison entry shape, the single typed
    incompatibility code and the bundle member path — the prose mirrors the
    engine's per-side entries, the one ``incompatible`` 422 code and the
    bundle writer's member layout."""
    text = REFERENCE_DOC.read_text(encoding="utf-8")
    nvram = _section(text, "NVRAM recovery")

    assert "per-side `left` and `right`" in nvram
    assert "`left`/`right` entries carry `null`" in nvram
    assert "incompatible` (422)" in nvram
    assert "incompatible_runtime" not in nvram
    assert "incompatible_platform" not in nvram
    assert "artifacts/<node>/nvram-recovery/points/<name>" in nvram
    assert "artifacts/<node>/nvram-recovery/<name>" not in nvram
