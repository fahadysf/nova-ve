# Contributing to nova-ve

Thanks for your interest in contributing.

`nova-ve` is currently an alpha clean-room reimplementation effort. Please
expect rough edges, incomplete features, and active architecture changes.

## Contribution Model

This project uses the standard open source workflow:

1. Fork the repository
2. Create a branch in your fork
3. Make your changes
4. Push your branch to your fork
5. Open a pull request against `main`

Direct pushes to the upstream repository are reserved for project maintainers.

## Maintainer Workflow

Maintainers land every change the same way, however small:

1. **Issue.** State the problem, scope and acceptance criteria. Reference `#NNN` in the branch, commits and PR.
2. **Isolated worktree.** Branch from the current `main` into a throwaway worktree (`git worktree add -b feat/<topic>-<NNN> ../nova-ve-wt-<NNN> origin/main`). Development, tests and QA all happen there, never in the main checkout.
3. **Test and QA.** Run the affected backend and frontend suites with new targeted tests. Check UI changes in the UI sandbox. Get an independent review for non-trivial diffs.
4. **Pull request.** Rebase on `main`, push, and open a PR. CI must be green.
5. **Admin merge** to `main` (`gh pr merge --admin --merge`).
6. **Deploy to the test host.** Update its checkout to the merged `main`, then apply what the change needs: migrations, privileged helpers, a frontend build, a backend restart. Verify the result end to end on the running system.
7. **Clean up.** Remove the worktree, the branches, test data and scratch files. Close the issue, and file follow-ups for anything deferred.

A defect found on the test host gets its own issue and goes through the same lane.

## Before You Start

- Read [README.md](README.md) for project context and conventions
- Review the relevant documents in [docs/](docs/index.md) (see especially [docs/development/](docs/development/index.md)) before changing API behavior
- Prefer discussing large changes in an issue before starting implementation

## Ground Rules

- Keep diffs focused and reviewable
- Do not mix unrelated changes in one pull request
- Do not add new dependencies without strong justification
- Preserve the clean-room approach
  - do not copy code from upstream proprietary platforms or other incompatible sources
  - work from observed behavior, public docs, and original implementation only
- Never commit secrets, credentials, or private keys

## Development Workflow

### Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Run backend checks:

```bash
cd backend
.venv/bin/python -m pytest tests/
```

### Frontend

```bash
cd frontend
npm install
npm run check
npm test
npm run build
```

### UI sandbox (Docker)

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

### Database / Local Services

For the broader local environment and deployment tooling, use the scripts under
`deploy/scripts/`.

## Pull Request Expectations

A good PR should:

- explain what changed and why
- reference the related issue when applicable
- mention any design tradeoffs
- include verification evidence

Please include, at minimum:

- backend test results if backend code changed
- frontend `npm run check` results if frontend code changed
- frontend `npm test` results if frontend code changed
- frontend `npm run build` results if frontend code changed
- `python3 scripts/check_docs.py` output if documentation changed, or if code it refers to moved
- any manual test notes for behavior that is not yet automated

## Documentation

Documentation lives in `docs/` (the site built from `mkdocs.yml`), the `README.md` and this file. Run the documentation checks before opening a pull request that touches it — or that changes something it refers to, such as a moved script or a renamed endpoint:

```bash
python3 scripts/check_docs.py
```

They verify that every page is in the navigation, that relative links and anchors resolve, that tables are well formed, and that repository paths quoted in the documentation exist. CI runs the same script on every pull request, and a backend test verifies that every `/api/...` path quoted in the documentation is served by a route. Fix what they report in the same change.

Keep public documentation generic and product-focused: no private host names or addresses, credential file paths, secret locations, or environment-specific validation details. To check a private term list without committing it, point `NOVA_VE_DOCS_DENYLIST` at a local file with one term per line.

## Commit Guidance

Commits should be small, coherent, and easy to review — one topic per
commit, with a concise subject line that references the related issue
where applicable (this is the style practiced on `main`). If you are
contributing through a PR, clean, descriptive commits are preferred even
if maintainers later squash or rewrite history.

## Licensing

By submitting a contribution, you agree that your contribution may be included
in this project under the Apache License 2.0.

You also represent that:

- you have the right to submit the code
- the contribution is your original work, or you otherwise have the legal right
  to contribute it
- the contribution does not knowingly include proprietary code copied from
  incompatible sources

## Areas Where Help Is Useful

- API compatibility with legacy platform behavior
- frontend lab UX and topology editing
- Docker/QEMU runtime reliability
- Guacamole integration and console UX
- deployment hardening for Ubuntu hosts
- tests and regression coverage

## Questions

If you are unsure whether a change is in scope, open an issue first and outline:

- the problem
- the proposed approach
- any compatibility impact
- how you plan to test it
