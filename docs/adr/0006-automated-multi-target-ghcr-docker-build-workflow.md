# ADR-0006: Automated Multi-Target GHCR Docker Build Workflow

- **Status:** Accepted
- **Date:** 2026-12-14
- **Context:** `gh-helper-agent` ships a multi-stage `Dockerfile` with two runtime targets (`minimal` distroless Chainguard Python and `serve` Alpine Python with `git`) and references `ghcr.io/jsoehner/gh-helper-agent:latest` in `run.sh`, but previously lacked a dedicated GitHub Actions workflow to build, test, and publish both targets to GitHub Container Registry (GHCR).

## Decision

Add `.github/workflows/docker-build.yml` to build and publish both `Dockerfile` targets (`minimal` and `serve`) to `ghcr.io/jsoehner/gh-helper-agent`:

1. **SHA-Pinned Node 24 Actions**: Every third-party action (`actions/checkout`, `docker/setup-buildx-action`, `docker/login-action`, `docker/metadata-action`, `docker/build-push-action`) is pinned to an immutable 40-character commit SHA at a Node 24-compatible major version (`v7`/`v6`/`v4`).
2. **Pull Request Resilience (Build-Only + GHA Cache)**:
   - `docker/login-action` and `push: true` are gated on `github.event_name != 'pull_request'` so PR builds from forks or unauthenticated contexts never fail on registry login.
   - Layer caching uses GitHub Actions Cache (`cache-from: type=gha,scope=docker-${{ matrix.target }}` and `cache-to: type=gha,mode=max,scope=docker-${{ matrix.target }}`) instead of registry cache, eliminating unauthenticated cache errors on PRs.
3. **Build-Time Test Gate**: Both matrix targets inherit from the `builder` stage in `Dockerfile`, which runs `python -m unittest discover -s . -p "test_*.py"` before any runtime image is produced or published.
4. **Tagging Strategy**:
   - `minimal` target publishes `:latest`, `:minimal`, semver tags (`:X.Y.Z`, `:X.Y`), and `:minimal-sha-...`.
   - `serve` target publishes `:serve`, semver tags (`:X.Y.Z-serve`, `:X.Y-serve`), and `:serve-sha-...`.

## Consequences

- **Positive:** Both `minimal` (used by `./run.sh ghcr`) and `serve` images are automatically kept in sync with `main` and version tags, with unit tests enforced inside the build stage.
- **Positive:** Pull requests validate Docker builds cleanly without exposing registry credentials or failing on registry cache writes.
- **Neutral:** Path filters restrict automatic runs to container/application/test changes; manual rebuilds remain available via `workflow_dispatch`.
