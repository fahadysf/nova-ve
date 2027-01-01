# Copyright (c) 2027 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Emit the CI suites affected by the checked-out revision."""

import os
import subprocess
import sys
from fnmatch import fnmatchcase


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def changed_paths(event: str, before: str) -> list[bytes]:
    if event == "pull_request":
        # CI checks out and tests GitHub's synthetic merge commit. Compare
        # against its first parent (the base revision used for that merge).
        commit_and_parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()
        if len(commit_and_parents) != 3:
            return []
        before = commit_and_parents[1].decode("ascii")
    elif event != "push" or not before:
        return []

    base = git("rev-parse", "--verify", "--end-of-options", f"{before}^{{commit}}").strip().decode("ascii")
    # Count both sides of a rename, and keep filenames with whitespace intact.
    diff = git("diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--")
    return diff.rstrip(b"\0").split(b"\0") if diff else []


def affected_suites(paths: list[bytes]) -> tuple[bool, bool]:
    backend = frontend = False
    for path in paths:
        if path == b"frontend/vite.config.ts" or path.startswith(b"backend/templates/"):
            # Tests on the other side read these files from disk.
            return True, True
        if path.startswith(b"backend/"):
            backend = True
        elif path.startswith(b"frontend/"):
            frontend = True
        else:
            # Shared or unknown input, including deploy scripts and CI itself.
            return True, True
    return (backend, frontend) if paths else (True, True)


def main() -> None:
    try:
        paths = changed_paths(os.environ.get("GITHUB_EVENT_NAME", ""), os.environ.get("PUSH_BEFORE", ""))
    except (OSError, subprocess.CalledProcessError):
        print("Could not determine changed paths. Running both suites.", file=sys.stderr)
        paths = []
    backend, frontend = affected_suites(paths)
    print(f"backend={str(backend).lower()}")
    print(f"frontend={str(frontend).lower()}")
    router = any(
        path.startswith(b"frontend/src/lib/services/router/")
        or fnmatchcase(path, b"frontend/tests/e2e/bench/router_*.spec.ts")
        or path == b"frontend/tests/e2e/bench/routerTripwire.ts"
        or fnmatchcase(path, b"frontend/tests/e2e/fixtures/router_bench_*.json")
        for path in paths
    )
    print(f"router={str(router).lower()}")


if __name__ == "__main__":
    main()
