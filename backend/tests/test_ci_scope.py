# Copyright (c) 2027 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci_scope.py"
BOTH = {"backend": "true", "frontend": "true"}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit_files(repo, *paths):
    for name in paths:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("example\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "test revision")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "CI test")
    git(tmp_path, "config", "user.email", "ci@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    commit_files(tmp_path, "backend/old.py")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def scope(monkeypatch, event, before=""):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("PUSH_BEFORE", before)
    output = subprocess.check_output([sys.executable, SCRIPT], text=True)
    results = dict(line.split("=", 1) for line in output.splitlines())
    router = results.pop("router")
    return results, router


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["frontend/src/file\nname.ts"], {"backend": "false", "frontend": "true"}),
        (["backend/file.py"], {"backend": "true", "frontend": "false"}),
        (["backend/file.py", "frontend/src/file.ts"], BOTH),
        (["backend/templates/qemu/example.yml"], BOTH),
        (["frontend/vite.config.ts"], BOTH),
        (["frontend/src/file.ts", "deploy/example.sh"], BOTH),
    ],
)
def test_push_scope(repo, monkeypatch, paths, expected):
    before = git(repo, "rev-parse", "HEAD")
    commit_files(repo, *paths)
    assert scope(monkeypatch, "push", before) == (expected, "false")


def test_pull_request_compares_merge_result_to_its_base(repo, monkeypatch):
    git(repo, "switch", "-qc", "feature")
    commit_files(repo, "frontend/src/feature.ts")
    git(repo, "switch", "-q", "main")
    commit_files(repo, "backend/unrelated_base_change.py")
    git(repo, "merge", "--no-ff", "-qm", "GitHub merge", "feature")
    assert scope(monkeypatch, "pull_request") == ({"backend": "false", "frontend": "true"}, "false")


def test_cross_tier_rename_counts_old_and_new_paths(repo, monkeypatch):
    before = git(repo, "rev-parse", "HEAD")
    (repo / "frontend").mkdir()
    git(repo, "mv", "backend/old.py", "frontend/new.ts")
    git(repo, "commit", "-qm", "move cross-tier")
    assert scope(monkeypatch, "push", before) == (BOTH, "false")


def test_router_changes_are_eligible_for_measurement_alerts(repo, monkeypatch):
    before = git(repo, "rev-parse", "HEAD")
    commit_files(repo, "frontend/tests/e2e/fixtures/router_bench_200.json")
    assert scope(monkeypatch, "push", before) == ({"backend": "false", "frontend": "true"}, "true")


def test_manual_and_indeterminate_runs_keep_both_suites(repo, monkeypatch):
    assert scope(monkeypatch, "workflow_dispatch") == (BOTH, "false")
    assert scope(monkeypatch, "pull_request") == (BOTH, "false")
    assert scope(monkeypatch, "push", "0" * 40) == (BOTH, "false")
