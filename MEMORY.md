# Repository Persistent Memory (`MEMORY.md`)

This file stores persistent context, operational insights, architectural decisions, and repository guidelines for `gh-helper-agent`. Agents working in this codebase should read and update this document when significant changes or discoveries occur.

---

## 📌 Project Overview & Purpose

`gh-helper-agent` is an automated repository maintenance tool designed to run periodic audits across GitHub repositories.
Key functions:
- Auto-merge Dependabot PRs using squash merges.
- Deduplicate duplicate automated security scan issues (keeping the latest active issue open).
- Close automated dependency notification issues.

---

## 🧠 Architectural Insights & Operational Memory

1. **GitHub Issues Endpoint Traversal**:
   - `/repos/{owner}/{repo}/issues` returns both standard issues **and** pull requests.
   - Always filter out items containing `"pull_request"` in dictionary keys before processing issues.

2. **Authentication & Token Handling**:
   - Requires `GITHUB_TOKEN` set in environment or loaded from local configuration (`~/.github_token`).
   - Token must have `repo` permissions to perform issue patching or PR merging.
   - For git CLI operations (such as `git push`), **prefer using PAT authenticated HTTPS URLs (`https://${GITHUB_TOKEN}@github.com/...`) first** over SSH to prevent interactive key passphrase/askpass prompts.
   - Do **NOT** commit raw secret tokens to this repository.

3. **Standard Library Constraints**:
   - `github_helper_agent.py` relies exclusively on Python standard library modules (`urllib.request`, `json`, `os`, `sys`, `argparse`). Keep external runtime dependencies to zero.

4. **Safety & Execution Controls**:
   - Always verify changes with `--dry-run` flag before executing write mutations in production environments.

5. **Dependabot Security Alerts API & Strategy Classification (Gotcha 28)**:
   - Accessing `/repos/{owner}/{repo}/dependabot/alerts` requires `security_events` or `repo` token scope.
   - Handle repositories with disabled alerts gracefully: When the API returns HTTP 404/403 with `"Dependabot alerts are disabled"`, suppress noisy error output and fall back to an empty list.
   - Semver boundary semantics: Ranges with exact zero minor/patch upper bounds (e.g. `< 18.0.0` with target `18.2.0`) indicate that all affected versions reside in the prior major series (`<= 17.x`), requiring classification as `MAJOR_UPGRADE` rather than a minor/patch bump.
   - Lockfile detection: Lockfiles (`package-lock.json`, `Cargo.lock`, `poetry.lock`, `go.sum`, etc.) indicate transitive dependency vulnerabilities requiring lockfile audit updates (`TRANSITIVE_LOCKFILE_UPDATE`).
   - Default inclusion: The `--all` workflow and default execution without arguments must execute alert assessment by default to maintain exhaustive repository auditing.

---

## 📝 Change Log & Decision History

| Date | Category | Summary |
| --- | --- | --- |
| 2026-08-05 | Architecture | Created ADR-0001 (`docs/architecture/decisions/0001-architecture-and-api-handling-strategy.md`) for API handling strategy. |
| 2026-08-05 | Architecture | Created ADR-0002 (`docs/architecture/decisions/0002-hybrid-dependency-upgrades-and-code-refactoring.md`) for dependency upgrades & refactoring. |
| 2026-08-05 | Architecture | Created ADR-0003 (`docs/architecture/decisions/0003-automated-resolution-of-merged-dependency-branch-issues.md`) for handling merged dependency issues & stale branches. |
| 2026-08-05 | Architecture | Created ADR-0004 (`docs/architecture/decisions/0004-all-repo-scan-fork-sync-and-stale-cleanup.md`) for full-account scanning, fork sync, and stale repo cleanup. |
| 2026-08-05 | Architecture | Created ADR-0005 (`docs/architecture/decisions/0005-local-divergence-evaluation-and-patch-diff-previews.md`) for local commit removal evaluation & patch diff previews during fork sync. |
| 2026-08-05 | Documentation | Updated Gotchas in `README.md` with fork local divergence handling and diff quality review. |
| 2026-08-05 | Memory System | Established `MEMORY.md` for in-repo persistent agent memory. |
| 2026-08-07 | Architecture | Created ADR-0006 (`docs/architecture/decisions/0006-environment-variable-loading-via-dotenv.md`) & implemented zero-dependency `.env` parsing in `github_helper_agent.py`. |
| 2026-08-07 | Containerization | Created Dockerfile using Chainguard Python base image & ADR-0007 (`docs/architecture/decisions/0007-containerization-via-chainguard-minimal-python-base-image.md`). |
| 2026-08-07 | Automation | Created daily container rebuild & vulnerability scan workflow (`.github/workflows/container-daily-update.yml`) & ADR-0008 (`docs/architecture/decisions/0008-daily-container-rebuild-and-vulnerability-scanning-workflow.md`). |
| 2026-08-07 | Architecture | Documented host Docker socket mounting & created ADR-0009 (`docs/architecture/decisions/0009-container-host-socket-mount-and-socket-activation-handling.md`). |
| 2026-08-07 | Workflow | Implemented unmergeable PR management workflow with diagnostic PR commenting, local rebase/conflict resolution hooks, and status tracking in `github_helper_agent.py`. |
| 2026-08-07 | Documentation | Refactored Gotchas into dedicated `docs/TROUBLESHOOTING.md` guide; updated `README.md` with links to the last 3 added gotchas (19-21). |
| 2026-08-07 | Architecture | Created ADR-0011 (`docs/architecture/decisions/0011-decoupled-dependency-update-and-security-testing-workflows.md`), superseding ADR-0008, to separate dependency update and security testing CI workflows with Node 24 support and explicit 40-character SHA pinning. Added Gotchas 22-25 to `docs/TROUBLESHOOTING.md` and updated `README.md`. |
| 2026-08-08 | Architecture & Testing | Created ADR-0012 (`docs/architecture/decisions/0012-resilient-api-rate-limiting-and-unit-testing-infrastructure.md`), superseding ADR-0001, implementing HTTP 429/403 rate-limiting retries with exponential backoff and `Retry-After` header parsing in `github_helper_agent.py`. Established `test_github_helper_agent.py` zero-dependency test suite integrated into `Dockerfile` build stage and `security-testing.yml`. Added Gotchas 26-27 to `docs/TROUBLESHOOTING.md` and updated `README.md`. |
| 2026-08-29 | Security & Architecture | Created ADR-0013 (`docs/architecture/decisions/0013-dependabot-alerts-assessment-and-remediation-strategy.md`) implementing Dependabot alerts querying, 6-tier strategy classification (`MERGE_DEPENDABOT_PR`, `PATCH_UPGRADE`, `MAJOR_UPGRADE`, `TRANSITIVE_LOCKFILE_UPDATE`, `WORKAROUND_OR_MITIGATION`, `DEV_DEPENDENCY_RISK_ACCEPTANCE`), ecosystem-specific fix command generation, and alert dismissal API. Added Gotcha 28 to `docs/TROUBLESHOOTING.md` and expanded `test_github_helper_agent.py`. |
| 2026-09-07 | Security & CI/CD | Conducted Security Pipeline Orchestration audit (`docs/security-pipeline-audit.md`), enforced top-level `permissions: read-all` across workflows, added Gitleaks secrets detection job to `security-testing.yml`, and locked down unit test job permissions. |
| 2026-12-11 | Consolidation & Security | Merged all features of `gh-issue-agent` (Multi-Agent Pipeline, Batch Evaluator, Ollama/OpenAI LLM client, sandboxed repo tools, branch migration, and Web UI) into pure-stdlib Python modules under `gh_helper/` and `static/index.html` with SQLite WAL persistence (`data/runs.db`). Added code-enforced hard fork guardrail (forks may only be synced from upstream), SSRF URL validation, transient git auth headers, secret redaction, least-privilege role tool scoping, XSS escaping, and defense-in-depth HTTP security headers. |
| 2026-12-12 | Security & Dogfooding | Fixed malformed `# nosemgrep:` comments across all 6 `HTTPSConnection` sites and added a Semgrep SARIF suppression filter in `.github/workflows/security-governance.yml` (reducing Code Scanning alerts to 0), removed deprecated Gemini 2.x fallbacks/examples in favor of `gemini-3-flash-preview` (fastest verified Gemini 3.x model), enforced Conventional Commits in `REVIEWER_SYSTEM_PROMPT`, and hardened `gh_helper/llm_client.py` tool calling (cache invalidation on mutating tools, cached-loop breaker, 120s cloud timeout + transient retry, bounded `reasoning_effort`). |
| 2026-12-14 | LLM Providers | Added native `llama.cpp` provider support (`--llm-provider llama.cpp`, aliases `llamacpp`/`llama-cpp`) across `gh_helper/llm_client.py`, `gh_helper/orchestrator.py`, `gh_helper/web_server.py`, `static/index.html`, and `github_helper_agent.py` — defaults to `http://127.0.0.1:9931/v1` (`LLAMACPP_URL`), auto-discovers loaded models, enforces 45-minute local timeouts, and requires no API key. Validated end-to-end via live autonomous SAST remediation (`jsoehner/RegisterM4` PR #70). |



---

## 🛠️ Instructions for AI Agents

When interacting with this repository:
1. **Read `MEMORY.md`** first to align on repository context and operational rules.
2. **Update `MEMORY.md`** whenever a new gotcha, architectural pattern, or significant feature is introduced.
3. Keep entries structured, concise, and focused on maintaining codebase quality.
