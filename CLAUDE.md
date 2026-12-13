# CLAUDE.md

## Overview
MCP server exposing the Meta (Facebook/Instagram) Marketing Graph API as tools —
campaigns, ad sets, ads, creatives, custom/lookalike audiences, insights,
custom conversions, lead forms, and raw Graph API passthrough. Single-file
Python server (`server.py`) built on the `mcp` SDK, served over
streamable-http.

## Commands
- Run: `python server.py` (reads `META_ACCESS_TOKEN` etc. from the environment)
- Install deps: `pip install -r requirements.txt` (or `venv/bin/pip install -r requirements.txt`)
- Test: `python -m unittest discover -s tests` (stdlib unittest, Graph API mocked
  with `httpx.MockTransport`). No linter yet. CI (job `ci`) installs deps, runs
  `python -m py_compile server.py`, imports `server` and runs the tests.

## Architecture
- `server.py`: all tools, grouped by Graph API resource (campaigns, ad sets,
  ads, creatives, audiences, insights, labels, lead forms) plus shared
  helpers (`_request`, `_paged`, `_form`, `_query_value`, `_merge`) and the
  custom-audience PII hashing helpers (`_PII_NORMALIZERS`).
- No persistence layer: every tool call hits the Graph API directly with
  `META_ACCESS_TOKEN`.
- See `docs/deployment.md` for how this process is run in production.

## Conventions
- Keep all 55 tools in `server.py` grouped by resource with `# ---` section
  banners, matching the existing style — do not split into multiple modules
  without a stated reason.
- Tool docstrings are the only user-facing documentation (shown to the MCP
  client); keep them accurate and concise when a tool's behavior changes.
- Graph API POST/DELETE bodies go through `_form()`; GET query params go
  through `_query_value()` — don't hand-roll JSON-encoding for nested params.

## Workflow quirks
- `venv/` is checked into the working tree but is local tooling, not part of
  the shipped app (see `.gitignore`: only `metaads-mcp.env` is excluded).

## Deployment
- Deployed via Nixpacks (`nixpacks.toml`: `python server.py`), not Docker and
  not the standard systemd/LXC setup described in the global CLAUDE.md.
- Runtime secrets live in `metaads-mcp.env` (not `.env`); see
  `.env.example` for the variable names.

## Gotchas
- `META_ACCESS_TOKEN` is required (`os.environ[...]`, no default) — the
  process will not start without it.
- `META_DEFAULT_AD_ACCOUNT_ID` is optional; tools that need an ad account ID
  fall back to it via `_act()` and raise if neither is set.

## Git workflow

```
feat/* ─┐
fix/*  ─┴─► development ──(release PR)──► main
                            hotfix/* ───► main
```

- `main` holds released code; `development` is the integration branch and the default branch.
  Both are protected: no deletion, no force push, no direct commits. Changes land only through
  PRs with green CI.
- New work: branch from `development` as `feat/<topic>` or `fix/<topic>` and open the PR against
  `development`. This also applies to Claude Code worktrees and cloud sessions: never use
  `claude/*` or other prefixes, and never target `main` from a feature branch.
- Urgent production fix: branch from `main` as `hotfix/<topic>` and open the PR against `main`.
  CI merges `main` back into `development` afterwards.
- Release: PR from `development` to `main`, merged with a merge commit (no squash or rebase).
- Head branches are deleted automatically after the merge.
- CI (`.github/workflows/ci.yml`, job `ci`) runs lint, tests and build on every push to every
  branch and on every PR. It must pass before merging.
- Versioning is automatic (`.github/workflows/version.yml`), `X.Y.Z` starting at `1.0.0`:
  a merge into `development` bumps Z; `development` → `main` bumps Y and resets Z; `hotfix/*` →
  `main` bumps Z. Every bump on `main` is tagged `vX.Y.Z`. X is only bumped by hand, in a PR that
  edits the files listed in `.github/version-files`. Never change the version otherwise, and leave
  `version-bot` commits alone.
