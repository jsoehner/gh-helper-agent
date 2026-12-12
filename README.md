# GitHub Helper Agent (`gh-helper-agent`)

[![Build & Functional Verification](https://img.shields.io/badge/Build%20Verification-VERIFIED%20(2026--12--12)-brightgreen)](docs/BUILD_VERIFICATION.md)

> Last functionally verified on `2026-12-12` (**60/60 unit tests**, CLI smoke checks, and live Web UI/REST API probes) — see the [Build & Functional Verification Report](docs/BUILD_VERIFICATION.md).

An automated, zero-pip-dependency maintenance, security remediation, and autonomous LLM issue/PR resolution agent for GitHub repositories.

`gh-helper-agent` operates with **100% feature parity between its Command Line Interface (CLI) and its built-in Web UI & REST API framework** — run everything headlessly from your terminal or CI/CD pipeline, or launch the integrated glassmorphic dashboard whenever you want visual inspection and live run streaming.

---

## 🚀 Core Capabilities

- **100% CLI ↔ Web UI Feature Parity**: Every audit, security scan, fork sync, branch migration, LLM model discovery, run-history inspection, and autonomous Multi-Agent / Batch resolution workflow works identically from the CLI (no browser/UI required) or via the built-in Web UI (`--serve`).
- **Hard Fork Guardrail**: Enforced at the code layer — forked repositories are never directly modified, merged, or branch-migrated; they may only be updated from upstream via `--sync-forks` or `--force-reset-forks`.
- **Autonomous LLM Issue & PR Resolution (Consolidated from `gh-issue-agent`)**:
  - **Multi-Agent Pipeline (`--resolve`)**: Least-privilege Researcher → Worker (`verify_build_and_tests` for Gradle, Maven, npm, Python, Go, Cargo) → Reviewer pipeline with Jaccard duplicate-issue detection and tool-call circuit breaker.
  - **Single-Agent Batch Evaluator (`--resolve-batch`)**: Sequentially evaluates all open issues & PRs oldest-first.
  - **Ollama, Google Gemini & OpenAI-Compatible Support**: Pure stdlib `http.client` with 45-minute timeout, model discovery (`--list-models`), and unified or per-role model selection.
- **Code Scanning Defect Understanding & Remediation (`--check-code-scanning`, `--resolve-code-scanning`)**: Fetches GitHub Code Scanning (Semgrep, CodeQL, Trivy, SpotBugs) alerts, maps CWE IDs to remediation playbooks, and supports autonomous Multi-Agent remediation (blocked on forks).
- **Universal OSS Upgrade Analysis (`--check-oss-upgrades`)**: Classifies semver jumps (`PATCH`/`MINOR`/`MAJOR`/`PRERELEASE`), breaking-change risk, framework migration notes, and verification commands across Python, Node/TS, Maven, Gradle, Go, Rust, Docker, and GitHub Actions.
- **Dependabot Alert Assessment & PR Automation (`--check-alerts`, `--scan-and-fix-all`)**: Classifies security advisories into 6 remediation strategies, auto-merges green Dependabot PRs (skipped on forks), deduplicates historical Semgrep issues, and cleans up stale repos (`--check-stale`).
- **Branch Migration (`--migrate-branch`)**: Renames `master` → `main`, updates GitHub default branch, and deletes remote `master` (blocked on forks).

---

## 📦 Installation & Setup

1. **Clone the Repository**:
   ```bash
   git clone https://github.com/jsoehner/gh-helper-agent.git
   cd gh-helper-agent
   ```

2. **Configure Environment Variables**:
   Export your GitHub Personal Access Token (`GITHUB_TOKEN`) and optional LLM key (`GEMINI_API_KEY` / `OPENAI_API_KEY`) or place them in `.env`:
   ```bash
   export GITHUB_TOKEN (ghp_your_github_token_here)
   export GITHUB_OWNER="jsoehner"
   # Optional for autonomous LLM resolution:
   export GEMINI_API_KEY="AIza..."   # or OPENAI_API_KEY / OLLAMA_URL
   ```

No `pip install` or Redis sidecar is required — `gh-helper-agent` runs on Python 3 standard library + SQLite WAL (`data/runs.db`).

---

## 💻 Command Line Interface (CLI) Usage

Everything in `gh-helper-agent` is designed to run **CLI-first** with zero UI dependencies.

![gh-helper-agent CLI Workflow](docs/images/cli-workflow-demo.png)

### 1. Dry-Run Preview & Full Fleet Maintenance
```bash
# Safe dry-run preview across all repositories
python3 github_helper_agent.py --owner jsoehner --dry-run --all

# Run all maintenance tasks (scan/fix PRs & alerts, sync forks, report stale repos)
python3 github_helper_agent.py --owner jsoehner --all

# Scan and fix issues, Dependabot alerts, and PRs across all repos (or one --repo)
python3 github_helper_agent.py --owner jsoehner --scan-and-fix-all
python3 github_helper_agent.py --repo jsoehner/my-app --scan-and-fix-all
```

### 2. Security Audits: Dependabot Alerts, Code Scanning (SAST), & OSS Upgrades
```bash
# Audit Dependabot alerts (optionally filter by --severity and --ecosystem)
python3 github_helper_agent.py --owner jsoehner --check-alerts
python3 github_helper_agent.py --owner jsoehner --check-alerts --severity critical --ecosystem npm
python3 github_helper_agent.py --repo jsoehner/my-app --check-alerts

# Explain open Code Scanning (SAST) alerts with CWE playbooks
python3 github_helper_agent.py --repo jsoehner/my-app --check-code-scanning

# Analyze OSS dependency upgrades (semver risk, breaking-change notes, test commands)
python3 github_helper_agent.py --repo jsoehner/my-app --check-oss-upgrades
```

### 3. Autonomous LLM Issue, PR, & Code Scanning Resolution
```bash
# Discover available models from Ollama, Google Gemini, or OpenAI
python3 github_helper_agent.py --list-models --llm-provider ollama
python3 github_helper_agent.py --list-models --llm-provider gemini

# Resolve a single issue via Multi-Agent Pipeline (Researcher -> Worker -> Reviewer)
python3 github_helper_agent.py --resolve jsoehner/my-app/issues/42 --llm-provider gemini --llm-model gemini-3-flash-preview

# Resolve with local Ollama and per-role model overrides
python3 github_helper_agent.py --resolve jsoehner/my-app/issues/42 \
  --llm-provider ollama --planner-model qwen3.6:27b --worker-model gemma4:12b --reviewer-model qwen3:14B

# Autonomously remediate a Code Scanning SAST alert (#7)
python3 github_helper_agent.py --repo jsoehner/my-app --resolve-code-scanning 7 --llm-provider gemini --llm-model gemini-3-flash-preview

# Sequentially evaluate & resolve all open issues/PRs in a repository (oldest first)
python3 github_helper_agent.py --repo jsoehner/my-app --resolve-batch --llm-provider openai --llm-model gpt-4o
```

### 4. Fork Sync, Branch Migration, Stale Repos, & Run History
```bash
# Sync forked repositories from upstream (or force-reset divergent local commits)
python3 github_helper_agent.py --owner jsoehner --sync-forks
python3 github_helper_agent.py --owner jsoehner --repo my-fork --force-reset-forks

# Migrate default branch from master -> main (strictly blocked on forks)
python3 github_helper_agent.py --repo jsoehner/my-app --migrate-branch

# Check repositories inactive for >1 year
python3 github_helper_agent.py --owner jsoehner --check-stale

# Inspect, view logs, or clean persisted SQLite run history (shared with the Web UI)
python3 github_helper_agent.py --list-runs
python3 github_helper_agent.py --show-run <RUN_ID>
python3 github_helper_agent.py --delete-run <RUN_ID>
python3 github_helper_agent.py --clear-runs
```

---

## 🌐 Built-In Web UI & REST API Framework

In addition to the CLI, `gh-helper-agent` ships with a **complete, hardened Web UI and REST API dashboard** built directly into the same zero-dependency Python runtime (SQLite WAL persistence, defense-in-depth HTTP headers, XSS escaping, same-origin defaults, and legacy `/issue/create-pr` compatibility).

```bash
python3 github_helper_agent.py --serve --host 127.0.0.1 --port 8080
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080) to browse priority-sorted repositories, inspect Issues / PRs / Dependabot Alerts / Code Scanning defects / OSS Upgrades, configure per-role LLM models, launch any CLI operation with one click, and stream real-time execution logs:

![gh-helper-agent Built-In Web UI Dashboard](docs/images/web-ui-dashboard.png)

### CLI ↔ Web UI Feature Parity Matrix

| Capability | CLI Command | Web UI / REST API |
| :--- | :--- | :--- |
| Multi-Agent Issue / PR Resolution | `--resolve owner/repo/issues/42` | **Resolve Selected Issue / PR** (`POST /api/resolve`, `/issue/create-pr`) |
| Autonomous Code Scanning Remediation | `--repo owner/repo --resolve-code-scanning 7` | **Remediate Selected Code Scanning Defect** (`POST /api/resolve-code-scanning`) |
| Sequential Batch Repo Evaluation | `--repo owner/repo --resolve-batch` | **Batch Resolve Repo** (`POST /api/resolve-batch`) |
| Scan & Fix Selected / All Repos | `--scan-and-fix-all` (`--repo`) | **Scan & Fix Selected / All Repos** (`POST /api/scan-repo`) |
| Audit Dependabot Alerts | `--check-alerts` (`--repo`) | **Audit Dependabot Alerts** (`POST /api/check-alerts`, `GET /api/repos/{o}/{r}/alerts`) |
| Explain Code Scanning Defects | `--check-code-scanning` (`--repo`) | **Explain Code Scanning Defects** (`POST /api/check-code-scanning`) |
| Analyze OSS Upgrades | `--check-oss-upgrades` (`--repo`) | **Analyze OSS Upgrades** (`POST /api/check-oss-upgrades`) |
| Check Stale Repos (>1 yr) | `--check-stale` | **Check Stale Repos (>1 yr)** (`POST /api/check-stale`) |
| Run All Maintenance | `--all` | **Run All Maintenance (--all)** (`POST /api/run-all`) |
| Sync / Force-Reset Forks | `--sync-forks` / `--force-reset-forks` | **Sync / Force-Reset Fork(s)** (`POST /api/sync-forks`) |
| Branch Migration (`master` → `main`) | `--repo owner/repo --migrate-branch` | **Migrate master -> main** (`POST /api/migrate-branch`) |
| LLM Model Discovery | `--list-models --llm-provider <p>` | Model dropdown (`GET /api/models`) |
| Run History & Log Management | `--list-runs`, `--show-run`, `--delete-run`, `--clear-runs` | Run tabs + per-run `×` delete + **Clear History** (`GET/DELETE /api/runs`) |
| Dry-Run Safety Mode | `--dry-run` | Header **Dry-Run** toggle (`dryRun: "true"`) |

---

## 🐳 Docker Containerization

`gh-helper-agent` provides a multi-stage [Dockerfile](Dockerfile) with two targets:
- **`minimal` (default)**: Zero-CVE distroless **Chainguard Python** (`cgr.dev/chainguard/python:latest`) for lightweight CLI/API maintenance (`--all`, `--check-alerts`, `--sync-forks`).
- **`serve`**: Hardened non-root Alpine Python runtime with `git` installed for in-container Web UI (`--serve`) and autonomous repository cloning/editing (`--resolve`, `--resolve-batch`, `--migrate-branch`) — no Redis sidecar required.

```bash
# Start the built-in Web UI container on http://127.0.0.1:8080
./run.sh serve

# Run any CLI command inside the git-enabled container
./run.sh cli --repo jsoehner/my-app --check-alerts --check-code-scanning

# Pull and run the minimal distroless GHCR image for scheduled fleet maintenance
./run.sh ghcr --all --dry-run

# Stop the Web UI container
./run.sh stop
```

---

## ⚠️ Gotchas & Troubleshooting

For a complete reference of operational constraints and edge cases, see the full [Troubleshooting & Gotchas Guide](docs/TROUBLESHOOTING.md).

- **[Gotcha 1-10: Core API & Permission Constraints](docs/TROUBLESHOOTING.md#gotcha-1)**: GitHub REST API issues vs PR filtering, PAT scopes (`repo`, `delete_repo`), rate limits, and squash merge requirements.
- **[Gotcha 11-20: Fork Sync & Container Mounts](docs/TROUBLESHOOTING.md#gotcha-11)**: Divergent fork handling (`HTTP 409`), `.env` parsing, and distroless container boundaries.
- **[Gotcha 21-28: CI Hardening & Dependabot Alerts](docs/TROUBLESHOOTING.md#gotcha-21)**: Unmergeable PR diagnostics, 40-char SHA pinning, API backoff, and Dependabot strategy classification.

---

## 🔐 SBOM, CBOM & PQC Governance

This repository integrates [`jsoehner/jsi-bom-actions`](https://github.com/jsoehner/jsi-bom-actions) ([`.github/workflows/sbom-cbom.yml`](.github/workflows/sbom-cbom.yml)) for automated Software Bill of Materials (SBOM), Cryptographic Bill of Materials (CBOM), and Post-Quantum Cryptography (PQC) readiness auditing.

- **Latest Audit Report:** [`docs/security/CRYPTOGRAPHIC_AUDIT.md`](docs/security/CRYPTOGRAPHIC_AUDIT.md)

## Architectural Decision Records (Latest 4)

For the full decision log, see [`docs/adr/README.md`](docs/adr/README.md).

- [ADR-0005: Adopt `jsi-build-verify` Functional Verification & Enforce 100% CLI ↔ Web UI Parity](docs/adr/0005-adopt-jsi-build-verify-and-cli-ui-parity.md)
- [ADR-0004: Consolidate `gh-issue-agent` into `gh-helper-agent` with Security Hardening and Hard Fork Guardrails](docs/adr/0004-consolidate-gh-issue-agent-and-security-hardening.md)
- [ADR-0003: Adopt `jsi-depend-manager` Governance](docs/adr/0003-adopt-jsi-depend-manager-governance.md)
- [ADR-0002: Enforce Default SSL Context for `HTTPSConnection`](docs/adr/0002-enforce-default-ssl-context-for-httpsconnection.md)

---

## 📄 License
MIT License
