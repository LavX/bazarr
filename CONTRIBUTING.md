# Contributing to Bazarr+

## Tools required

- Python 3.13+ (3.15 recommended, matches Docker image)
- Node.js (version in `frontend/.nvmrc`)
- Git
- Docker and Docker Compose (for integration testing)
- UI testing should be done in Chrome latest version

## Branching

### Branch model

- `master` contains stable releases, tagged with semver versions (e.g., `v2.0.0`, `v2.1.0`)
- `development` is the integration branch where new features and fixes land
- Feature branches are created from `development` and merged back via PR

### Rules

- `master` is not merged back to `development`
- All feature branches are branched from `development`
- Cherry-picked upstream fixes go into `development` first, never directly to `master`

## Upstream relationship

Bazarr+ is an independent standalone repository originally forked from [Bazarr](https://github.com/morpheus65535/bazarr) by morpheus65535 under GPL-3. It is no longer in the upstream GitHub fork network and has no automatic synchronization. Relevant bug fixes from upstream may be cherry-picked or ported selectively, but upstream releases are not merged wholesale.

## Subtitle providers go in the catalog, not here

If you are fixing or adding a **subtitle provider**, it does not belong in this repository.

Providers ship as plugins in the [Bazarr+ provider catalog](https://github.com/LavX/bazarr-provider-catalog)
and are installed at runtime through the Provider Hub. That is deliberate: a catalog fix reaches
users as a plugin release, instead of waiting for a Bazarr+ release, and a provider that breaks
cannot take the application down with it, because the Hub runs plugins out of process.

Built-in subtitle providers were removed from `custom_libs/subliminal_patch/providers/` in v2.8.1.
Only shared infrastructure (`__init__.py`, `_agent_list.py`, and `utils.py`) remains in that
directory. Do not add provider implementations here; submit them to the provider catalog instead.

One exception to the release-independence above, worth knowing before you port a legacy provider
id: `bazarr/provider_hub/migration.py` tracks legacy built-in provider ids in two sets,
`MIGRATED_BUILT_IN_PROVIDER_IDS` and `RETIRED_BUILT_IN_PROVIDER_IDS`, so only a trusted official
catalog source may claim them (untrusted catalogs can never impersonate a legacy built-in id).
Check that file first if you need to add or update a legacy id, because changes to it require a
release of this repository.

Retired ids whose sites are gone, including `podnapisi`, `subscenter`, and `xsubs`, are listed in
`RETIRED_BUILT_IN_PROVIDER_IDS` rather than `MIGRATED_BUILT_IN_PROVIDER_IDS`: `podnapisi.net` and
`subscenter.info` no longer resolve, and `xsubs.tv` now serves an unrelated site. There is nothing
left to port for those, so please do not spend time on one.

Read `docs/writing-a-scraper-provider.md` in the catalog repository before you begin. If the target
site is behind Cloudflare, the plugin needs cloudscraper plus the anti-captcha or FlareSolverr
manifest flags rather than the stdlib `urllib` that most plugins use.

Everything else in this repository, including the subtitle engine, scoring, the search pool, the
API, the database, and the frontend, is contributed normally. The rule is about providers only.

## Contribution workflow

1. Fork the repository
2. Create a feature branch from `development`
3. Make your changes
4. Write or update tests for your changes
5. Run linting and tests, verify they pass
6. Submit a PR targeting the `development` branch

For major changes, open an issue first to discuss the approach.

## Linting

All frontend code must pass ESLint before submitting a PR.

```bash
cd frontend

# Check for lint errors
pnpm run check

# Auto-fix import sorting and formatting
pnpm exec eslint --fix --ext .ts,.tsx src/
```

Fix all errors before submitting. Warnings should be addressed when practical.

## Testing

PRs should include tests when the change is testable. We use:

- **Backend:** pytest for Python tests
- **Frontend:** Vitest for React component and page tests

```bash
# Run backend tests
pytest tests/

# Run frontend tests
cd frontend
pnpm test

# Run a specific test file
pnpm test Translator
```

Before you open a pull request, run the checks CI will run, in parallel:

```bash
scripts/ci/run-local.sh                  # everything
scripts/ci/run-local.sh --backend-only   # or --frontend-only, or --python 3.13
```

It needs Docker for a throwaway PostgreSQL. [docs/agents/ci.md](docs/agents/ci.md)
describes the pipeline, the one check a pull request has to pass (`ci-ok`), and
where a new test file has to be listed.

When to include tests:
- New features: add tests covering the core behavior
- Bug fixes: add a test that reproduces the bug and verifies the fix
- Refactors: ensure existing tests still pass, add tests if coverage gaps exist

When tests are optional:
- Pure styling/CSS changes
- Documentation updates
- Config file changes

## Commit messages

Use conventional commit style:

```
feat(translator): add batch retry for failed jobs
fix(ui): search field not clearing on page change
refactor(scraper): simplify response parsing
```

## Submodules

Bazarr+ includes the `ai-subtitle-translator` submodule (AI-powered subtitle translator).

Changes to it should be submitted to its repository:
- [LavX/ai-subtitle-translator](https://github.com/LavX/ai-subtitle-translator)

OpenSubtitles.org support is now a native Provider Hub plugin installed from the in-app
catalog, so the `opensubtitles-scraper` sidecar is no longer bundled here. That project
lives on standalone at [LavX/opensubtitles-scraper](https://github.com/LavX/opensubtitles-scraper).

## Running locally

```bash
# Clone with submodules
git clone --recursive https://github.com/LavX/bazarr.git
cd bazarr

# Backend
pip install -r requirements.txt
# pip stops at the OCR lines (cysignals and tesserocr) where tesserocr has no
# wheel: Alpine or another musl Linux on ARM64, or a 32-bit ARM system on a
# 64-bit kernel. On ARM64 it compiles cysignals, which needs a C compiler and
# the Python headers. Where either stops it, install the rest instead, and OCR
# stays unavailable:
#   grep -Ev '^(cysignals|tesserocr)' requirements.txt > /tmp/requirements-no-ocr.txt
#   pip install -r /tmp/requirements-no-ocr.txt
# Only when testing against PostgreSQL: the driver is kept in a separate file
pip install -r postgres-requirements.txt
python bazarr.py --no-update --config ./config

# Frontend (separate terminal)
cd frontend
# pnpm comes with Node through Corepack: run corepack enable once
corepack enable
pnpm install --frozen-lockfile
pnpm start
```

PostgreSQL backups and restores also need the PostgreSQL client tools (`pg_dump` and `pg_restore`,
the `postgresql-client` package) on the PATH, at the server's major version or newer. See
[docs/postgresql-backups.md](docs/postgresql-backups.md).
