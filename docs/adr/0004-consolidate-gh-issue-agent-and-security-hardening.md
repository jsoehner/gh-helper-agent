# ADR-0004: Consolidate `gh-issue-agent` into `gh-helper-agent` with Security Hardening and Hard Fork Guardrails

- **Status:** Accepted
- **Date:** 2026-12-11
- **Deciders:** Repository Maintainers

## Context

Previously, GitHub repository maintenance was split across two separate projects:
1. `gh-helper-agent` (Python, zero external dependencies, Chainguard container) for Dependabot alert assessment, PR auto-merging, fork syncing, and stale repository management.
2. `gh-issue-agent` (Java 21 / Spring Boot / Spring AI / Redis) for LLM-driven autonomous issue/PR resolution, branch migration (`master` → `main`), and a Web UI dashboard.

Maintaining a separate Java/Gradle/Spring/Redis stack introduced unnecessary operational overhead, container bloat, and several security gaps (wildcard CORS, plaintext API key exposure in `GET /api/config`, tokens written to `.git/config`, SSRF on unvalidated LLM URLs, and prompt-only fork restrictions).

## Decision

Consolidate all `gh-issue-agent` capabilities into `gh-helper-agent` using **Python standard library only** (`gh_helper/` + `static/index.html`) so `gh-issue-agent` can be retired:

1. **Zero-Dependency Persistence & HTTP Server:** Replace Redis with thread-safe SQLite WAL persistence (`gh_helper/run_store.py`) and Spring Boot with `ThreadingHTTPServer` (`gh_helper/web_server.py`) enforcing defense-in-depth HTTP security headers, same-origin defaults, 1 MiB body limits, and XSS-escaped rendering.
2. **Hard Fork Guardrail:** Enforce `enforce_not_fork()` at the code layer across `RepoTools`, `IssueOrchestrator`, and `GitHubHelperAgent.process_repository()`. Forked repositories are never directly modified, merged, or branch-migrated; they may only be updated from upstream via `--sync-forks` or force-reset to upstream via `--force-reset-forks` (`PATCH /git/refs/...` with `force: true`).
3. **LLM Providers & Least-Privilege Tooling:** Support Ollama, Google Gemini (`https://generativelanguage.googleapis.com/v1beta/openai`), and OpenAI-compatible endpoints with SSRF URL validation, 15-call tool circuit breaker, role-based tool restrictions (Researcher, Worker, Reviewer), transient git auth headers (`http.extraHeader`), and automatic secret redaction.
4. **Priority Repository Ordering:** Enrich `/api/repos` with open Dependabot alert and code-scanning finding counts, ordering repositories with `>1` combined issue/alert/finding at the top.

## Consequences

- **Positive:** Single minimal Python container, zero pip dependencies, no Redis sidecar, full feature parity plus Gemini support and force-reset fork sync, and strong security hardening verified by 53 unit tests.
- **Negative:** Running local `git` clone/test operations inside Docker requires mounting or extending the image with `git` and target language toolchains when autonomous code editing is used in-container.
