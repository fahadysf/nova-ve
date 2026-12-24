#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Documentation checks (#458).

Catches the mechanical ways documentation drifts away from the repository,
so a pull request fails on them instead of on a later audit:

``nav``           every page under ``docs/`` is listed in the ``mkdocs.yml``
                  nav, and every nav entry exists. ``mkdocs build --strict``
                  only logs an INFO for an unlisted page.
``links``         relative links and ``#anchors`` in ``docs/``, ``README.md``
                  and ``CONTRIBUTING.md``. The strict build checks neither
                  anchors nor the two root files.
``tables``        every Markdown table row has the header's number of cells.
``paths``         repository paths quoted in inline code exist. Implementation
                  plans under ``docs/superpowers/plans/`` may name files they
                  will create and are exempt from this existence check.
``private-terms`` none of the terms in the file named by
                  ``NOVA_VE_DOCS_DENYLIST`` occurs in the public docs. The
                  list is never committed: committing it would publish what
                  it is meant to keep out. Skipped when the variable is unset.

Standard library only, so it runs anywhere Python 3.9 or newer does::

    python3 scripts/check_docs.py                 # from any directory
    python3 scripts/check_docs.py --select links,tables

The exit status is 1 when anything is found. Each finding is one line of
``CHECK  file:line  message``.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import unquote

CHECKS = ("nav", "links", "tables", "paths", "private-terms")

#: Markdown outside ``docs/`` that is still public and still read by nobody
#: at build time.
ROOT_DOC_FILES = ("README.md", "CONTRIBUTING.md")

#: Inline code that names one of these, or anything below one of
#: ``REPO_PREFIXES``, is a repository path and has to exist.
ROOT_FILES = frozenset(
    {
        ".dockerignore",
        ".env.example",
        ".gitignore",
        ".python-version",
        "CONTRIBUTING.md",
        "LICENSE",
        "NOTICE",
        "README.md",
        "docker-compose.yml",
        "docs-requirements.txt",
        "install.sh",
        "mkdocs.yml",
    }
)
REPO_PREFIXES = ("backend", "deploy", "docs", "frontend", "scripts", ".github")

#: Paths are quoted relative to their own tree in a few docs.
TREE_ROOTS = {"src": "frontend", "app": "backend"}

DENYLIST_ENV = "NOVA_VE_DOCS_DENYLIST"


class Finding(NamedTuple):
    check: str
    location: str
    message: str

    def format(self) -> str:
        return f"{self.check:<13} {self.location}  {self.message}"


# --------------------------------------------------------------------------
# Markdown plumbing
# --------------------------------------------------------------------------

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SETEXT = re.compile(r"^(={3,}|-{3,})\s*$")
_HTML_ID = re.compile(r"""\bid\s*=\s*["']([^"']+)["']""")
_ATTR_LIST = re.compile(r"\{[^}]*\}")
_ATTR_ID = re.compile(r"#([A-Za-z_][\w:.-]*)")


def markdown_files(root: Path) -> List[Path]:
    """Every public Markdown file: ``docs/**/*.md`` plus the root docs."""
    files = sorted((root / "docs").rglob("*.md")) if (root / "docs").is_dir() else []
    files += [root / name for name in ROOT_DOC_FILES if (root / name).is_file()]
    return files


def prose_lines(path: Path) -> List[Tuple[int, str]]:
    """``(line number, text)`` of every line outside fenced code blocks."""
    out: List[Tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append((number, line))
    return out


def slugify(value: str) -> str:
    """The ``toc`` extension's slug: lower-case, no punctuation, one
    hyphen per whitespace character."""
    value = unicodedata.normalize("NFKD", value).strip().lower()
    value = re.sub(r"[^\w\s-]", "", value)
    return re.sub(r"\s", "-", value)


def _heading_text(text: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = _ATTR_LIST.sub("", text)
    text = re.sub(r"^\s*(?:[-*+]|\d+\.)\s+", "", text)
    return text.strip()


def anchors_of(path: Path) -> set:
    """Every ``#fragment`` target a page has: heading slugs (repeated
    headings get ``-1``, ``-2``…) and explicit ``id`` attributes."""
    ids: set = set()
    seen: dict = {}
    previous = ""
    for _, line in prose_lines(path):
        for match in _HTML_ID.finditer(line):
            ids.add(match.group(1))
        for attrs in _ATTR_LIST.finditer(line):
            explicit = _ATTR_ID.search(attrs.group(0))
            if explicit:
                ids.add(explicit.group(1))
        if line.lstrip().startswith("|") or previous.lstrip().startswith("|"):
            previous = line
            continue
        heading = _HEADING.match(line)
        if heading:
            base = slugify(_heading_text(heading.group(2)))
        elif _SETEXT.match(line) and previous.strip():
            base = slugify(_heading_text(previous))
        else:
            previous = line
            continue
        repeat = seen.get(base, 0)
        ids.add(base if repeat == 0 else f"{base}-{repeat}")
        seen[base] = repeat + 1
        previous = line
    return ids


def relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

_NAV_ENTRY = re.compile(r"^\s*-\s+(.+?)\s*$")


def nav_entries(mkdocs: str) -> List[Tuple[int, str]]:
    """``(line number, page path)`` of every page listed under ``nav:``."""
    entries: List[Tuple[int, str]] = []
    in_nav = False
    for number, line in enumerate(mkdocs.split("\n"), 1):
        if line.startswith("nav:"):
            in_nav = True
            continue
        if not in_nav:
            continue
        if line and not line[0].isspace():
            in_nav = False
            continue
        match = _NAV_ENTRY.match(line)
        if not match:
            continue
        entry = match.group(1)
        titled = re.match(r"^.*\S\s*:\s*(\S+)$", entry)
        page = (titled.group(1) if titled else entry).strip("\"'")
        if page.endswith(".md"):
            entries.append((number, page))
    return entries


def check_nav(root: Path) -> List[Finding]:
    """Nav paths are relative to the docs directory, which is ``docs/``."""
    findings: List[Finding] = []
    config = root / "mkdocs.yml"
    docs = root / "docs"
    if not config.is_file():
        return [Finding("nav", "mkdocs.yml", "file not found")]
    entries = nav_entries(config.read_text(encoding="utf-8"))
    listed = {page for _, page in entries}
    for number, page in entries:
        if not (docs / page).is_file():
            findings.append(Finding("nav", f"mkdocs.yml:{number}", f"nav entry {page} does not exist"))
    if docs.is_dir():
        for path in sorted(docs.rglob("*.md")):
            page = relative(docs, path)
            if page not in listed:
                findings.append(Finding("nav", "mkdocs.yml", f"docs/{page} exists but is not in the nav"))
    return findings


_LINK = re.compile(r'''\[(?:[^\]\[]|\[[^\]]*\])*\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)''')
_REFERENCE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(\S+)")
_EXTERNAL = re.compile(r"^(https?:|mailto:|ftp:)")


def check_links(root: Path, files: Optional[Sequence[Path]] = None) -> List[Finding]:
    findings: List[Finding] = []
    files = list(files) if files is not None else markdown_files(root)
    anchor_cache: dict = {}

    def anchors(path: Path) -> set:
        key = path.resolve()
        if key not in anchor_cache:
            anchor_cache[key] = anchors_of(path) if path.is_file() else set()
        return anchor_cache[key]

    for path in files:
        where = relative(root, path)
        for number, line in prose_lines(path):
            targets = [match.group(1) for match in _LINK.finditer(line)]
            targets += [match.group(2) for match in _REFERENCE.finditer(line)]
            for target in targets:
                target = unquote(target.strip("<>"))
                if _EXTERNAL.match(target) or target.startswith("/"):
                    continue
                page, _, fragment = target.partition("#")
                if not page:
                    if fragment and fragment not in anchors(path):
                        findings.append(Finding("links", f"{where}:{number}", f"#{fragment} does not exist on this page"))
                    continue
                destination = (path.parent / page).resolve()
                if not destination.exists():
                    findings.append(Finding("links", f"{where}:{number}", f"link to {target}: {page} does not exist"))
                elif fragment and destination.suffix == ".md" and fragment not in anchors(destination):
                    findings.append(
                        Finding("links", f"{where}:{number}", f"link to {target}: #{fragment} does not exist in {page}")
                    )
    return findings


def table_rows(line: str) -> int:
    """Number of cells in a table row; ``\\|`` is a pipe inside a cell."""
    return len(re.split(r"(?<!\\)\|", line.strip().strip("|")))


def check_tables(root: Path, files: Optional[Sequence[Path]] = None) -> List[Finding]:
    findings: List[Finding] = []
    files = list(files) if files is not None else markdown_files(root)
    for path in files:
        where = relative(root, path)
        lines = prose_lines(path)
        index = 0
        while index < len(lines):
            number, line = lines[index]
            if not line.lstrip().startswith("|"):
                index += 1
                continue
            block = [lines[index]]
            index += 1
            while index < len(lines) and lines[index][1].lstrip().startswith("|"):
                block.append(lines[index])
                index += 1
            if len(block) < 2:
                continue
            width = table_rows(block[0][1])
            for row_number, row in block[1:]:
                if table_rows(row) != width:
                    cells = table_rows(row)
                    findings.append(
                        Finding(
                            "tables",
                            f"{where}:{row_number}",
                            f"table row has {cells} cell{'s' if cells != 1 else ''}, header has {width}",
                        )
                    )
    return findings


_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_PATH_SHAPE = re.compile(r"^[\w.@/+-]+$")


def _repo_path(root: Path, token: str) -> Optional[Path]:
    """The file a code span names, or None when it does not name one."""
    token = token.strip().rstrip(".,;:")
    if not token or not _PATH_SHAPE.match(token):
        return None
    candidate: Optional[Path] = None
    if token in ROOT_FILES:
        candidate = Path(token)
    elif any(token.startswith(prefix + "/") for prefix in REPO_PREFIXES):
        candidate = Path(token)
    else:
        for tree, base in TREE_ROOTS.items():
            if token.startswith(tree + "/") and len(token) > len(tree) + 1:
                candidate = Path(base) / token
    if candidate is None:
        return None
    return root / str(candidate).rstrip("/")


def _is_implementation_plan(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root / "docs" / "superpowers" / "plans")
    except ValueError:
        return False
    return path.suffix == ".md"


def check_paths(root: Path, files: Optional[Sequence[Path]] = None) -> List[Finding]:
    findings: List[Finding] = []
    files = list(files) if files is not None else markdown_files(root)
    for path in files:
        if _is_implementation_plan(root, path):
            continue
        where = relative(root, path)
        for number, line in prose_lines(path):
            for span in _CODE_SPAN.finditer(line):
                token = span.group(1)
                target = _repo_path(root, token)
                if target is not None and not target.exists():
                    findings.append(
                        Finding("paths", f"{where}:{number}", f"`{token.strip()}` does not exist in the repository")
                    )
    return findings


def denylist_terms(denylist: Path) -> List[Tuple[int, str]]:
    """``(entry number, term)`` for each non-empty, non-comment line."""
    terms: List[Tuple[int, str]] = []
    for number, line in enumerate(denylist.read_text(encoding="utf-8").split("\n"), 1):
        term = line.strip()
        if term and not term.startswith("#"):
            terms.append((number, term))
    return terms


def check_private_terms(
    root: Path,
    denylist: Optional[Path],
    files: Optional[Sequence[Path]] = None,
) -> List[Finding]:
    """Match each denylist entry as a fixed string, case-insensitively.

    Findings name the entry's line number, never the term, so a list
    supplied through a secret stays out of the log.
    """
    if denylist is None:
        return []
    if not denylist.is_file():
        return [Finding("private-terms", str(denylist), f"{DENYLIST_ENV} points to a file that does not exist")]
    terms = denylist_terms(denylist)
    findings: List[Finding] = []
    files = list(files) if files is not None else markdown_files(root)
    for path in files:
        where = relative(root, path)
        for number, line in prose_lines(path):
            lowered = line.lower()
            for entry, term in terms:
                if term.lower() in lowered:
                    findings.append(Finding("private-terms", f"{where}:{number}", f"contains denylist entry {entry}"))
    return findings


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def run(
    root: Path,
    select: Optional[Sequence[str]] = None,
    denylist: Optional[Path] = None,
) -> Tuple[List[Finding], List[str]]:
    """Run the selected checks; returns the findings and the skipped checks.

    ``denylist`` defaults to the file named by ``NOVA_VE_DOCS_DENYLIST``.
    """
    root = Path(root).resolve()
    selected = list(select) if select else list(CHECKS)
    unknown = sorted(set(selected) - set(CHECKS))
    if unknown:
        raise SystemExit(f"unknown checks: {', '.join(unknown)} (choose from {', '.join(CHECKS)})")
    files = markdown_files(root)
    skipped: List[str] = []

    findings: List[Finding] = []
    if "nav" in selected:
        findings += check_nav(root)
    if "links" in selected:
        findings += check_links(root, files)
    if "tables" in selected:
        findings += check_tables(root, files)
    if "paths" in selected:
        findings += check_paths(root, files)
    if "private-terms" in selected:
        if denylist is None:
            named = os.environ.get(DENYLIST_ENV, "").strip()
            denylist = Path(named) if named else None
        if denylist is None:
            skipped.append(f"private-terms ({DENYLIST_ENV} is not set)")
        else:
            findings += check_private_terms(root, denylist, files)
    return findings, skipped


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check the documentation for drift from the repository.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="repository root")
    parser.add_argument(
        "--select",
        default=",".join(CHECKS),
        help=f"comma-separated checks to run (default: all of {', '.join(CHECKS)})",
    )
    args = parser.parse_args(argv)
    select = [name.strip() for name in args.select.split(",") if name.strip()]
    try:
        findings, skipped = run(args.root, select)
    except OSError as error:
        print(f"could not read the documentation: {error}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.format())
    if findings:
        print(f"{len(findings)} problem(s) in {', '.join(select)}")
        return 1
    ran = [name for name in select if name not in (skip.split(" ")[0] for skip in skipped)]
    print(f"documentation checks passed ({', '.join(ran) or 'nothing selected'})")
    for skip in skipped:
        print(f"skipped: {skip}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
