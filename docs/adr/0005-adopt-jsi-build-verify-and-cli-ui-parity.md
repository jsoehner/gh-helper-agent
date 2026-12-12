# ADR-0005: Adopt `jsi-build-verify` Functional Verification & Enforce 100% CLI ↔ Web UI Parity

- **Status:** Accepted
- **Date:** 2026-12-12
- **Deciders:** Repository Maintainers

## Context

With `gh-issue-agent` consolidated into `gh-helper-agent` (ADR-0004), every capability must be runnable both headlessly via CLI and interactively via the built-in Web UI & REST API (`--serve`), including in-container `git`-enabled execution (`Dockerfile` `serve` target + `docker-compose.yml` + `run.sh`). To ensure continuous build and functional verification (including the Web UI, REST APIs, and CLI), we also need to onboard the SHA-pinned `jsoehner/jsi-build-verify` workflow (`.github/workflows/verify.yml`).

## Decision

1. **100% CLI ↔ Web UI Parity:**
   - Added CLI utilities (`--list-models`, `--list-runs`, `--show-run`, `--delete-run`, `--clear-runs`, and per-role `--planner-provider`/`--worker-provider` overrides).
   - Added Web API endpoints (`POST /api/check-stale`, `POST /api/run-all`) and Web UI controls (Dependabot alerts audit, stale repo check, fleet scan, `--all`, and per-run delete buttons).
   - Added a `serve` stage with `git` in `Dockerfile` alongside `docker-compose.yml` and `run.sh` while preserving the default distroless Chainguard `minimal` stage.
2. **Adopt `jsoehner/jsi-build-verify` (`v1.0.5`):**
   - Added `.github/workflows/verify.yml` pinned to commit SHA `ce3a27cf355262f209bb6d8f20a50a94be1745f9` for both `uses:` and `workflow_ref:`.
   - Configured weekly off-peak schedule + `workflow_dispatch`, `commit_mode: auto`, and explicit least-privilege `secrets:` (`GEMINI_API_KEY`, `OSS_MTLS_CLIENT_CERT`, `OSS_MTLS_CLIENT_KEY`).

## Consequences

- **Positive:** `gh-issue-agent` can be retired with zero lost functionality; `README.md` verification badge and `docs/BUILD_VERIFICATION.md` stay automatically verified and up to date.
- **Negative:** None; the default Docker build target remains the minimal distroless Chainguard image.
