# Bazarr+ Maintenance Guide

Bazarr+ is an independent standalone repository (`LavX/bazarr`) originally forked from [Bazarr](https://github.com/morpheus65535/bazarr) by morpheus65535 under GPL-3. It is no longer attached to the upstream GitHub fork network and has no automatic upstream synchronization.

## Relationship with Upstream Bazarr

Bazarr+ shares the original Bazarr codebase as a historical starting point, but diverges substantially in architecture, security model, UI, and capabilities. Upstream releases are never merged wholesale.

When selectively porting or cherry-picking a relevant bug fix from upstream:

1. Add and fetch an explicit upstream remote if needed (`git remote add upstream https://github.com/morpheus65535/bazarr.git && git fetch upstream`)
2. Evaluate whether the fix applies to Bazarr+ (the affected path may already be handled differently or moved to a catalog plugin)
3. Cherry-pick or port individual commits onto a feature branch off `development`: `git cherry-pick <commit-sha>`
4. Review conflicts carefully against Bazarr+ security hardening, telemetry removal, and Provider Hub / Plugin Hub architecture
5. Verify tests and CI checks before merging into `development`

## License Provenance (`REUSE.toml`)

GPL-3 copyright attribution and upstream file provenance are tracked automatically by `.github/workflows/provenance.yml` and `scripts/ci/update_provenance.py`, which fetch the pinned upstream SHA directly by URL and verify `REUSE.toml` plus SPDX SBOM generation (`reuse lint` and `reuse spdx`). Do not edit `REUSE.toml` by hand.

## Versioning

Bazarr+ uses independent semantic versioning, starting at `v2.0.0`. Versions are not tied to upstream Bazarr release numbers.

```text
v{major}.{minor}.{patch}

Example: v2.8.0, v2.8.1, v2.8.2
```

- Patch (`v2.8.1`): bug fixes and targeted polish
- Minor (`v2.8.0`): new features, backwards-compatible
- Major (`v3.0.0`): breaking changes

## Branch Model

- `master` contains stable releases (tagged with `v*`)
- `development` is the integration branch where new features and fixes land
- Feature branches are created from `development` and merged back via PR
- `master` is never merged back into `development`

## Docker Builds

Bazarr+ publishes multi-arch images (`linux/amd64`, `linux/arm64`) to both GitHub Container Registry (`ghcr.io/lavx/bazarr`) and Docker Hub (`lavx/bazarr`).

### Release Builds (`build-docker.yml`)

**Triggers:**

- Version tag creation (`v*`)
- Manual `workflow_dispatch`

**Tags published:**

- `latest` (on stable `v*` tags without a prerelease suffix, and on a manual `workflow_dispatch` from `master` with a non-prerelease `version_tag`)
- `master` on GHCR (updated alongside `latest` on stable `v*` release tags without running a duplicate multi-arch build on `master` push)
- `X.Y.Z` (versioned release tag)
- `sha-XXXXXXX` (short Git SHA tag)

### Manual and RC Builds (`build-docker-manual.yml`)

Triggered via `workflow_dispatch` for release candidates (`vX.Y.Z-rcN`), development builds, and custom multi-arch or single-arch image builds without advancing `latest`.

## Key Bazarr+ Components and Repositories

| Path or Repository | Purpose |
| --- | --- |
| `bazarr/provider_hub/` | Provider Hub and Plugin Hub out-of-process runtime (replaces retired built-in providers) |
| `bazarr-provider-catalog/` | Git submodule for [LavX/bazarr-provider-catalog](https://github.com/LavX/bazarr-provider-catalog) (subtitle providers) |
| [LavX/bazarr-plugin-catalog](https://github.com/LavX/bazarr-plugin-catalog) | Non-provider plugins (translators, Whisper, FlareSolverr, extensions) |
| `ai-subtitle-translator/` | Git submodule for [LavX/ai-subtitle-translator](https://github.com/LavX/ai-subtitle-translator) (AI translator engine and plugin) |
| `bazarr-binaries/` | Git submodule for [LavX/bazarr-binaries](https://github.com/LavX/bazarr-binaries) (vendored binaries) |
| `REUSE.toml` and `.github/workflows/provenance.yml` | Automated GPL-3 provenance tracking and SPDX SBOM checks |
| `package_info` | Bazarr+ package identification shown in System Status |
| `bazarr/app/check_update.py` | Checks releases from `LavX/bazarr` via `BAZARR_RELEASES_REPO` |
| `.github/workflows/build-docker.yml` | Stable and mainline multi-arch Docker builds (GHCR and Docker Hub) |
| `.github/workflows/build-docker-manual.yml` | Manual and release-candidate multi-arch Docker builds |
| `Dockerfile` | Multi-stage production Docker image (Python 3.15) |
| `docker-compose.yml` | User deployment template |
| `bazarr/utilities/analytics.py` | Removed (contained upstream GA4 and UA telemetry) |

## Auto-Update Behavior

### Docker: In-App Auto-Update Is Disabled

The Docker image sets `updatemethod=External` in `package_info` and runs with `--no-update`. Update by pulling new images:

```bash
docker compose pull
docker compose up -d
```

### Release Repository

Bazarr+ checks releases from `LavX/bazarr`:

```python
# In bazarr/app/check_update.py
RELEASES_REPO = os.environ.get("BAZARR_RELEASES_REPO", "LavX/bazarr")
```

## Troubleshooting

### Docker Build Fails

1. Check if the frontend build succeeded (using the Node.js version in `frontend/.nvmrc`)
2. Verify all required submodules and catalog floor artifacts are present
3. Check the multi-arch smoke checks in the workflow logs

### Image Pull Issues

```bash
# Pull from GitHub Container Registry
docker pull ghcr.io/lavx/bazarr:latest

# Or pull from Docker Hub
docker pull lavx/bazarr:latest
```

## Related Links

- [Contributing Guide](../CONTRIBUTING.md)
- [Bazarr+ Provider Catalog](https://github.com/LavX/bazarr-provider-catalog)
- [Bazarr+ Plugin Catalog](https://github.com/LavX/bazarr-plugin-catalog)
- [GitHub Container Registry](https://ghcr.io/lavx/bazarr)
- [Original Upstream Bazarr Repository](https://github.com/morpheus65535/bazarr) (historical origin, not synced)
