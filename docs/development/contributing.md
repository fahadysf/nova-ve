# Contributing

The canonical contributor guide lives at [`CONTRIBUTING.md`](https://github.com/fahadysf/nova-ve/blob/main/CONTRIBUTING.md) in the repo root so GitHub's "Open a PR" flow surfaces it. The summary below mirrors the highlights for site visitors.

## Contribution model

Fork → branch → push → PR against `main`. Direct pushes to `main` are reserved for maintainers.

## Maintainer workflow

Maintainers land every change the same way, however small:

1. **Issue.** State the problem, scope and acceptance criteria. Reference `#NNN` in the branch, commits and PR.
2. **Isolated worktree.** Branch from the current `main` into a throwaway worktree (`git worktree add -b feat/<topic>-<NNN> ../nova-ve-wt-<NNN> origin/main`). Development, tests and QA all happen there, never in the main checkout.
3. **Test and QA.** Run the affected backend and frontend suites with new targeted tests. Check UI changes in the UI sandbox. Get an independent review for non-trivial diffs.
4. **Pull request.** Rebase on `main`, push, and open a PR. CI must be green.
5. **Admin merge** to `main` (`gh pr merge --admin --merge`).
6. **Deploy to the test host.** Update its checkout to the merged `main`, then apply what the change needs: migrations, privileged helpers, a frontend build, a backend restart. Verify the result end to end on the running system.
7. **Clean up.** Remove the worktree, the branches, test data and scratch files. Close the issue, and file follow-ups for anything deferred.

A defect found on the test host gets its own issue and goes through the same lane.

## Before you start

- Skim the project [README](https://github.com/fahadysf/nova-ve/blob/main/README.md) and the [Architecture overview](architecture.md).
- Open an issue to discuss large changes before implementing.
- Preserve the clean-room approach: no copying from upstream proprietary platforms.

## Local development

=== "Backend"

    ```bash
    cd backend
    python -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt
    .venv/bin/python -m pytest tests/
    ```

=== "Frontend"

    ```bash
    cd frontend
    npm install
    npm run check
    npm test
    npm run build
    ```

=== "UI sandbox (Docker)"

    To work on the web UI without a lab host, run the bundled sandbox from the
    repository root:

    ```bash
    docker compose up -d --build
    docker compose logs backend | grep -i "bootstrap admin password"   # first start only
    ```

    It starts PostgreSQL, the backend in sandbox mode and the Vite dev server,
    and serves the UI at `http://127.0.0.1:5173` with hot reload. Labs, folders,
    templates, themes and the snippet library can be browsed and edited; host
    networking is a no-op and nodes cannot start or open consoles (the stack has
    no QEMU, Docker socket or Guacamole). The backend image bakes the Python
    code, so rebuild it after backend changes (`docker compose build backend
    && docker compose up -d backend`). Data lives in Docker volumes; `.env` at
    the repository root sets the bind address and ports (see `.env.example`),
    and `docker compose down -v` resets everything.

## Pull request expectations

- Explain *what* and *why*; reference the related issue.
- Mention design tradeoffs.
- Include verification evidence: backend test output, `npm run check`, `npm test`, `npm run build`, `python3 scripts/check_docs.py` when documentation changed, and manual test notes for un-automated behavior.

## Documentation

Run `python3 scripts/check_docs.py` before a pull request that changes documentation, or code that documentation refers to. It checks that every page is in the navigation, that links and anchors resolve, that tables are well formed, and that quoted repository paths exist; a backend test does the same for quoted `/api/...` paths. CI runs both on every pull request.

Keep public documentation generic and product-focused: no private host names or addresses, credential file paths, secret locations, or environment-specific validation details. To check a private term list without committing it, point `NOVA_VE_DOCS_DENYLIST` at a local file with one term per line.

## Commit style

Small, coherent commits with descriptive messages — one topic per commit, with a subject line that references the related issue where applicable. Maintainers may squash or rewrite history on merge.

## Licensing

Contributions are accepted under [Apache License 2.0](https://github.com/fahadysf/nova-ve/blob/main/LICENSE). By submitting a PR you represent that the contribution is your original work and does not include proprietary code from incompatible sources.
