# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Root-level version routes and the proxies that must forward them (#457).

The three routes live at the origin root, beside the single-page app, so
they only answer through a front door that forwards them explicitly. The
deployed Caddyfile once forwarded ``/api/*``, ``/ws/*`` and ``/html5*`` only,
which made ``GET /VERSION`` return ``index.html`` on an installed host.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import VERSION, app

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_ROUTES = ("/VERSION", "/local_version", "/online_version")


@pytest.fixture(scope="module")
def client() -> TestClient:
    # No lifespan: the version routes read a constant and touch nothing.
    return TestClient(app)


@pytest.mark.parametrize("path", VERSION_ROUTES)
def test_version_route_answers_with_a_json_string_literal(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == VERSION


def test_version_routes_are_exact_not_a_prefix() -> None:
    """``/VERSION`` is forwarded by exact path, so look-alikes stay with the SPA."""
    spec = app.openapi()

    assert "/VERSION" in spec["paths"]
    assert "/version" not in spec["paths"]
    assert "/VERSION/" not in spec["paths"]


def test_caddy_template_forwards_exactly_the_version_routes() -> None:
    template = (REPO_ROOT / "deploy" / "templates" / "Caddyfile.tpl").read_text(encoding="utf-8")

    # Every ``@name path ...`` matcher whose handler proxies to the backend.
    matchers = re.findall(
        r"@(\w+)\s+path\s+([^\n]+)\n\s*handle\s+@\1\s*\{\s*reverse_proxy\s+127\.0\.0\.1:8000",
        template,
    )
    forwarded = {name: set(paths.split()) for name, paths in matchers}

    # Exactly the three routes: a wildcard here would take over the single-page app's routes.
    assert forwarded.get("version") == set(VERSION_ROUTES)


def test_dev_proxies_forward_every_version_route() -> None:
    local_caddy = (REPO_ROOT / "deploy" / "scripts" / "run-local-caddy.sh").read_text(encoding="utf-8")
    vite = (REPO_ROOT / "frontend" / "vite.config.ts").read_text(encoding="utf-8")

    for route in VERSION_ROUTES:
        # A whole path token in the shell script (not a longer path that merely starts with it).
        assert re.search(rf"(?<![\w/]){re.escape(route)}(?![\w/])", local_caddy), (
            f"run-local-caddy.sh does not forward {route}"
        )
        assert f"'{route}'" in vite, f"vite.config.ts does not proxy {route}"
