# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``scripts/check_docs.py``, the documentation checks (#458).

Each check is pointed at a small repository built in ``tmp_path`` with one
deliberate defect per check, so the test proves the defect is reported and
not merely that a clean tree passes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from pathlib import Path as PathType
from typing import List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("check_docs", REPO_ROOT / "scripts" / "check_docs.py")
check_docs = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(check_docs)

MKDOCS = """\
site_name: example
nav:
  - Home: index.md
  - Guide: guide/index.md
  - Section:
      - section/index.md
"""


def write(root: PathType, relative: str, text: str = "") -> PathType:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def locations(findings: List["check_docs.Finding"], check: str) -> List[str]:
    return [finding.location for finding in findings if finding.check == check]


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path: PathType) -> PathType:
    """A repository whose documentation is clean."""
    write(tmp_path, "mkdocs.yml", MKDOCS)
    write(tmp_path, "docs/index.md", "# Home\n\n[Guide](guide/index.md) and [Up](#home).\n")
    write(tmp_path, "docs/guide/index.md", "# Guide\n\n## QEMU `args` & boot\n\n### Other { #other }\n\n<span id=\"details\"></span>\n")
    write(tmp_path, "docs/section/index.md", "# Section\n")
    write(tmp_path, "README.md", "# Example\n\n[Guide](docs/guide/index.md#other) and `deploy/scripts/there.sh`.\n")
    write(tmp_path, "CONTRIBUTING.md", "# Contributing\n\n[Guide](docs/guide/index.md#qemu-args--boot).\n")
    write(tmp_path, "deploy/scripts/there.sh", "#!/bin/bash\n")
    write(tmp_path, "install.sh", "#!/bin/bash\n")
    return tmp_path


def findings(repo: PathType, *checks: str) -> List["check_docs.Finding"]:
    found, _ = check_docs.run(repo, list(checks) or None)
    return found


# --------------------------------------------------------------------------
# a clean repository
# --------------------------------------------------------------------------

def test_clean_repository_has_no_findings(repo: PathType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(check_docs.DENYLIST_ENV, raising=False)

    assert findings(repo) == []


def test_private_terms_are_skipped_without_a_denylist(repo: PathType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(check_docs.DENYLIST_ENV, raising=False)

    found, skipped = check_docs.run(repo)

    assert found == []
    assert skipped == [f"private-terms ({check_docs.DENYLIST_ENV} is not set)"]


# --------------------------------------------------------------------------
# nav
# --------------------------------------------------------------------------

def test_nav_reports_a_page_missing_from_the_nav_and_an_entry_without_a_page(repo: PathType) -> None:
    write(repo, "docs/orphan.md", "# Orphan\n")
    write(repo, "mkdocs.yml", MKDOCS + "      - Ghost: ghost.md\n")

    found = check_docs.check_nav(repo)

    assert [(f.check, f.location, f.message) for f in found] == [
        ("nav", "mkdocs.yml:7", "nav entry ghost.md does not exist"),
        ("nav", "mkdocs.yml", "docs/orphan.md exists but is not in the nav"),
    ]


def test_nav_entries_are_relative_to_the_docs_directory() -> None:
    entries = check_docs.nav_entries(MKDOCS)

    assert [page for _, page in entries] == ["index.md", "guide/index.md", "section/index.md"]
    assert [line for line, _ in entries] == [3, 4, 6]


# --------------------------------------------------------------------------
# links
# --------------------------------------------------------------------------

def test_links_report_missing_files_and_anchors(repo: PathType) -> None:
    write(
        repo,
        "docs/index.md",
        "\n".join(
            [
                "# Home",
                "",
                "[Good](guide/index.md#qemu-args--boot) [Title](guide/index.md \"a title\") [Ref][ref]",
                "[Same page](#nope) [Other page](guide/index.md#missing) [File](gone.md) [Ref target][bad]",
                "[Site](https://example.com/x) [Mail](mailto:a@example.com) [Root](/guide/)",
                "",
                "[ref]: guide/index.md#other",
                "[bad]: gone-too.md",
                "",
                "```md",
                "[Inside a fence](nowhere.md)",
                "```",
            ]
        ),
    )

    found = check_docs.check_links(repo)

    assert [(f.location, f.message) for f in found] == [
        ("docs/index.md:4", "#nope does not exist on this page"),
        ("docs/index.md:4", "link to guide/index.md#missing: #missing does not exist in guide/index.md"),
        ("docs/index.md:4", "link to gone.md: gone.md does not exist"),
        ("docs/index.md:8", "link to gone-too.md: gone-too.md does not exist"),
    ]


def test_anchor_slugs_follow_the_table_of_contents(tmp_path: PathType) -> None:
    """One hyphen per whitespace character, punctuation and emoji dropped,
    accents folded, repeated headings numbered."""
    page = write(
        tmp_path,
        "page.md",
        "# One\n\n## QEMU `args` & boot\n\n## One\n\n### Émoji :rocket: heading\n\n"
        "<span id=\"html-id\"></span>\n\n{ #bare-id }\n\n#### Tail  ##\n",
    )

    anchors = check_docs.anchors_of(page)

    assert {"one", "one-1", "qemu-args--boot", "emoji-rocket-heading", "html-id", "bare-id", "tail"} <= anchors


# --------------------------------------------------------------------------
# tables
# --------------------------------------------------------------------------

def test_tables_report_rows_with_the_wrong_cell_count(repo: PathType) -> None:
    write(
        repo,
        "docs/index.md",
        "\n".join(
            [
                "# Home",
                "",
                "| A | B |",
                "|---|---|",
                "| 1 | `x\\|y` |",
                "| 1 | 2 | 3 |",
                "| short |",
                "",
                "```",
                "| not | a | table |",
                "```",
            ]
        ),
    )

    found = check_docs.check_tables(repo)

    assert [(f.location, f.message) for f in found] == [
        ("docs/index.md:6", "table row has 3 cells, header has 2"),
        ("docs/index.md:7", "table row has 1 cell, header has 2"),
    ]


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

def test_paths_report_repository_paths_that_do_not_exist(repo: PathType) -> None:
    write(
        repo,
        "README.md",
        "\n".join(
            [
                "# Example",
                "",
                "Gone: `deploy/scripts/missing.sh`, `src/lib/missing.ts`, `app/services/gone.py` and `docs/nope.md`.",
                "Fine: `deploy/scripts/there.sh`, `frontend/src/lib`, `docs/`, `.github/workflows/ci.yml`, `mkdocs.yml` and `install.sh`.",
                "Not repository paths: `/var/lib/nova-ve/x`, `backend/templates/<type>/<key>.yml`, `deploy/scripts/*.sh`, `docs/**`, `x.y`, `Dockerfile`, `src/`.",
                "Sentence punctuation is not part of the path: see `deploy/scripts/missing.sh`.",
            ]
        ),
    )
    write(repo, "frontend/src/lib/stores.ts", "")
    write(repo, ".github/workflows/ci.yml", "jobs: {}\n")

    found = check_docs.check_paths(repo)

    assert sorted((f.location, f.message) for f in found) == [
        ("README.md:3", "`app/services/gone.py` does not exist in the repository"),
        ("README.md:3", "`deploy/scripts/missing.sh` does not exist in the repository"),
        ("README.md:3", "`docs/nope.md` does not exist in the repository"),
        ("README.md:3", "`src/lib/missing.ts` does not exist in the repository"),
        ("README.md:6", "`deploy/scripts/missing.sh` does not exist in the repository"),
    ]


def test_paths_allow_future_files_in_implementation_plans_only(repo: PathType) -> None:
    write(
        repo,
        "docs/superpowers/plans/feature.md",
        "Create `backend/app/services/future.py`.\n",
    )
    write(repo, "README.md", "Create `backend/app/services/future.py`.\n")

    found = check_docs.check_paths(repo)

    assert [(f.location, f.message) for f in found] == [
        ("README.md:1", "`backend/app/services/future.py` does not exist in the repository")
    ]


# --------------------------------------------------------------------------
# private terms
# --------------------------------------------------------------------------

def test_private_terms_are_matched_and_never_echoed(repo: PathType) -> None:
    write(repo, "README.md", "# Example\n\nHosted on `blue-print.internal`.\n")
    denylist = write(repo, "denylist.txt", "# private terms\nBlue-Print.Internal\nunused term\n")

    found = check_docs.check_private_terms(repo, denylist)

    assert [(f.check, f.location, f.message) for f in found] == [
        ("private-terms", "README.md:3", "contains denylist entry 2")
    ]


def test_a_missing_denylist_file_is_an_error_not_a_skip(repo: PathType) -> None:
    found = check_docs.check_private_terms(repo, repo / "denylist.txt")

    assert len(found) == 1
    assert "does not exist" in found[0].message


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def test_main_exits_non_zero_and_prints_one_line_per_finding(repo: PathType, capsys: pytest.CaptureFixture) -> None:
    write(repo, "docs/index.md", "# Home\n\n[Broken](gone.md)\n")

    status = check_docs.main(["--root", str(repo)])
    out = capsys.readouterr().out.split("\n")

    assert status == 1
    expected = check_docs.Finding("links", "docs/index.md:3", "link to gone.md: gone.md does not exist")
    assert out[0] == expected.format()
    assert out[1] == "1 problem(s) in nav, links, tables, paths, private-terms"


def test_main_passes_and_names_the_skipped_check(repo: PathType, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(check_docs.DENYLIST_ENV, raising=False)

    status = check_docs.main(["--root", str(repo), "--select", "links,nav"])

    assert status == 0
    assert capsys.readouterr().out == "documentation checks passed (links, nav)\n"


def test_unknown_check_names_are_rejected(repo: PathType) -> None:
    with pytest.raises(SystemExit, match="unknown checks: tables-shape"):
        check_docs.run(repo, ["links", "tables-shape"])
