# Frequently Asked Questions (`docs/FAQ.md`)

Answers to common setup, execution, and troubleshooting questions for `gh-helper-agent`.

---

## 1. Do I need Docker (`./run.sh`) to run `gh-helper-agent`, or can I just run the local Python code?

**Run the local Python code directly (`python3 github_helper_agent.py ...`) by default.**

`gh-helper-agent` has **zero third-party Python dependencies** — it uses only the Python 3 standard library and SQLite WAL (`data/runs.db`), and automatically loads `.env` from the working directory. No `pip install`, Docker daemon, or Redis sidecar is needed.

```bash
# Run a CLI security audit directly on your host
python3 github_helper_agent.py --repo jsoehner/gh-helper-agent --check-alerts --check-code-scanning

# Or start the built-in Web UI directly on your host
python3 github_helper_agent.py --serve --host 127.0.0.1 --port 8080
```

**When should I use `./run.sh` (Docker)?**
Docker is strictly optional. Use it when you want:
- **Container sandboxing** (`read_only: true`, `no-new-privileges:true`, non-root user) while letting the autonomous LLM worker clone repositories and execute build/test suites (`--resolve`, `--resolve-batch`, `--migrate-branch`).
- **Portable scheduled runs** via the minimal distroless GHCR image (`./run.sh ghcr --all --dry-run`).

---

## 2. Why did I get `HTTP 404 Not Found` for `/issues` and `/pulls` when running `--repo`?

Two common causes:
1. **Nonexistent or placeholder repository name**: Ensure the value passed to `--repo` is an actual repository under `--owner` (for example, `jsoehner/gh-helper-agent`), or omit `--repo` to audit all repositories under your owner.
2. **Private repository without `repo` token scope**: GitHub's REST API intentionally returns `HTTP 404` (rather than `403`) for private repositories when `GITHUB_TOKEN` is missing, expired, or lacks the `repo` scope. Verify that `.env` defines a valid `GITHUB_TOKEN` or export it in your shell.

Note: When running `--check-alerts`, the agent queries `/issues` and `/pulls` first so it can correlate Dependabot alerts with any existing open Dependabot PRs.

---

## 3. How does `gh-helper-agent` load credentials and configuration?

Configuration follows this precedence order (highest to lowest):
1. **CLI flags** (e.g., `--owner`, `--llm-provider`, `--llm-api-key`)
2. **Existing shell environment variables** (`GITHUB_TOKEN`, `GITHUB_OWNER`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `LLAMACPP_URL`, `OLLAMA_URL`)
3. **Local `.env` file** in the repository root (parsed automatically at startup without `python-dotenv`)
4. **Built-in defaults**

---

## 4. Will `gh-helper-agent` ever modify, merge PRs into, or branch-migrate my forked repositories?

**No.** A hard fork guardrail is enforced at the code layer. Forked repositories are audited read-only and never directly mutated, merged, or branch-migrated (`master` → `main`). Forks can only be refreshed from upstream using `--sync-forks` or `--force-reset-forks`.

---

## 5. Which GitHub token scopes are required?

- **Read-only audits (`--dry-run`, `--check-alerts`, `--check-code-scanning`, `--check-oss-upgrades`)**: `repo` (for private repos) and `security_events` (for Dependabot & Code Scanning alerts).
- **Automated PR merges, issue closures, fork sync, and LLM PR creation**: `repo` + `workflow` (if modifying `.github/workflows/`).
- **Stale repository deletion (`--check-stale` interactive delete)**: `delete_repo`.

---

## 6. Which LLM providers are supported for autonomous resolution (`--resolve`, `--resolve-batch`, `--resolve-code-scanning`)?

- **Local `llama.cpp`** (`--llm-provider llama.cpp`, defaults to `http://127.0.0.1:9931/v1` via `LLAMACPP_URL`, auto-discovers the loaded model, uses the 45-minute local timeout, and requires no API key)
- **Google Gemini** (`--llm-provider gemini`, defaults to `gemini-3-flash-preview`, requires `GEMINI_API_KEY` or `GOOGLE_API_KEY`)
- **Local Ollama** (`--llm-provider ollama`, defaults to `http://127.0.0.1:11434`, supports per-role `--planner-model`, `--worker-model`, `--reviewer-model`)
- **OpenAI / OpenAI-compatible endpoints** (`--llm-provider openai`, requires `OPENAI_API_KEY` and optional `--llm-base-url`)

Use `python3 github_helper_agent.py --list-models --llm-provider <provider>` to discover available models before running.

---

## 7. How are the GHCR Docker images built and published?

The [`.github/workflows/docker-build.yml`](../.github/workflows/docker-build.yml) GitHub Actions workflow builds both multi-stage `Dockerfile` targets (`minimal` and `serve`) on `ubuntu-24.04` using SHA-pinned Node 24 actions and GitHub Actions Buildx caching (`type=gha`):
- **On Pull Requests**: Builds and runs the full unit test suite inside the `builder` stage without logging in or pushing to GHCR.
- **On `main` pushes, `v*.*.*` tags, and manual `workflow_dispatch`**: Publishes `ghcr.io/jsoehner/gh-helper-agent:latest` / `:minimal` (distroless Chainguard Python) and `:serve` (Alpine + `git` Web UI/resolution image).
