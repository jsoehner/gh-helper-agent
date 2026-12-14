"""
Hardened pure-stdlib HTTP server for the unified gh-helper-agent Web UI & REST API.

Security improvements over gh-issue-agent:
- Defense-in-depth HTTP security headers on every response.
- No wildcard CORS (same-origin by default; optional ALLOWED_ORIGIN env var).
- Never exposes API keys in GET /api/config (returns boolean hasApiKey only).
- Request body size limit (1 MiB) and strict input/URL validation.
- Binds to 127.0.0.1 by default (configurable via --host).
- Hard fork guardrail enforced on all mutating endpoints.
"""

import http.client
import json
import os
import ssl
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .code_scanning import assess_code_scanning_alerts
from .llm_client import discover_models
from .oss_upgrades import assess_repo_oss_upgrades
from .security import (
    SECURITY_HEADERS,
    SecurityValidationError,
    redact_secrets,
    validate_repo_slug,
)

MAX_BODY_BYTES = 1_048_576  # 1 MiB


def _github_get_json(endpoint, token, timeout=30):
    """Fetch JSON from GitHub REST API with explicit User-Agent header."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gh-helper-agent",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn = None
    try:
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection("api.github.com", timeout=timeout, context=context)  # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
        conn.request("GET", endpoint, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        return data, resp.status
    finally:
        if conn:
            conn.close()


def _enrich_repo_security_counts(repo, token):
    """Attach open Dependabot alert and code-scanning finding counts to a repo dict."""
    if not isinstance(repo, dict):
        return repo
    full_name = repo.get("full_name", "")
    alerts_count = 0
    security_count = 0
    if full_name and not repo.get("archived"):
        try:
            d_data, d_status = _github_get_json(
                f"/repos/{full_name}/dependabot/alerts?state=open&per_page=100", token, timeout=5
            )
            if 200 <= d_status < 300 and isinstance(d_data, list):
                alerts_count = len(d_data)
        except Exception:
            pass
        try:
            s_data, s_status = _github_get_json(
                f"/repos/{full_name}/code-scanning/alerts?state=open&per_page=100", token, timeout=5
            )
            if 200 <= s_status < 300 and isinstance(s_data, list):
                security_count = len(s_data)
        except Exception:
            pass

    open_issues = int(repo.get("open_issues_count") or 0)
    repo["dependabot_alerts_count"] = alerts_count
    repo["security_findings_count"] = security_count
    repo["total_findings_count"] = open_issues + alerts_count + security_count
    return repo


def sort_repos_by_priority(repos):
    """
    Order repositories with more than 1 total issue, Dependabot alert, or
    security finding at the top (sorted by total count desc, then updated_at desc).
    """
    def _sort_key(r):
        total = int(
            r.get("total_findings_count")
            if r.get("total_findings_count") is not None
            else (r.get("open_issues_count") or 0)
            + (r.get("dependabot_alerts_count") or 0)
            + (r.get("security_findings_count") or 0)
        )
        return (1 if total > 1 else 0, total, str(r.get("updated_at") or ""))

    return sorted(repos, key=_sort_key, reverse=True)


def _parse_legacy_issue_ref(issue_ref, repository=None):
    """Parse 'owner/repo/issues/42', 'owner/repo/42', or ('42', 'owner/repo')."""
    ref = (issue_ref or "").strip()
    parts = [p for p in ref.split("/") if p]
    if len(parts) >= 4 and parts[2] in ("issues", "pull", "pulls"):
        return f"{parts[0]}/{parts[1]}", parts[3], parts[2] in ("pull", "pulls")
    if len(parts) == 3:
        return f"{parts[0]}/{parts[1]}", parts[2], False
    if repository and ref.isdigit():
        return repository.strip(), ref, False
    raise SecurityValidationError("Invalid issueRef. Expected 'owner/repo/issues/number' or issue number + repository.")


def create_server(host, port, orchestrator, run_store, helper_agent_factory=None, static_dir=None):
    """Create a configured ThreadingHTTPServer instance."""
    static_root = Path(static_dir or (Path(__file__).resolve().parent.parent / "static")).resolve()
    allowed_origin = os.environ.get("ALLOWED_ORIGIN", "").strip()

    class AgentRequestHandler(BaseHTTPRequestHandler):
        server_version = "gh-helper-agent"
        sys_version = ""

        def log_message(self, format, *args):
            # Keep server stdout concise
            print(f"[HTTP] {self.address_string()} - {format % args}")

        def _send_security_headers(self):
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            if allowed_origin:
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Vary", "Origin")

        def _send_json(self, status_code, data):
            body = json.dumps(data).encode("utf-8")
            self.send_response(status_code)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status_code, html_bytes):
            self.send_response(status_code)
            self._send_security_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)

        def _get_github_token(self):
            hdr = self.headers.get("X-GitHub-Token", "").strip()
            return hdr if hdr else os.environ.get("GITHUB_TOKEN", "")

        def _read_body(self):
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                length = int(length_hdr)
            except ValueError as exc:
                raise SecurityValidationError("Invalid Content-Length header.") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise SecurityValidationError(f"Request body exceeds maximum size ({MAX_BODY_BYTES} bytes).")
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _read_json_body(self):
            raw = self._read_body()
            if not raw:
                return {}
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise SecurityValidationError("JSON body must be an object.")
                return parsed
            except json.JSONDecodeError as exc:
                raise SecurityValidationError("Malformed JSON body.") from exc

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    index_file = static_root / "index.html"
                    if not index_file.is_file():
                        self._send_json(404, {"error": "Web UI index.html not found."})
                        return
                    self._send_html(200, index_file.read_bytes())
                    return

                if path == "/api/config":
                    has_api_key = bool(
                        os.environ.get("LLM_API_KEY")
                        or os.environ.get("SPRING_AI_OPENAI_API_KEY")
                        or os.environ.get("OPENAI_API_KEY")
                    )
                    has_gemini_key = bool(
                        os.environ.get("GEMINI_API_KEY")
                        or os.environ.get("GOOGLE_API_KEY")
                        or os.environ.get("GOOGLE_GEMINI_API_KEY")
                    )
                    default_provider = os.environ.get("LLM_PROVIDER", "").strip().lower()
                    if default_provider in ("llamacpp", "llama-cpp", "llama_cpp"):
                        default_provider = "llama.cpp"
                    if not default_provider:
                        if has_gemini_key and not has_api_key:
                            default_provider = "gemini"
                        elif has_api_key:
                            default_provider = "openai"
                        else:
                            default_provider = "ollama"
                    self._send_json(200, {
                        "defaultProvider": default_provider,
                        "defaultOllamaUrl": os.environ.get("OLLAMA_URL", "http://localhost:11434"),
                        "defaultLlamaCppUrl": os.environ.get("LLAMACPP_URL", "http://127.0.0.1:9931/v1"),
                        "defaultGeminiUrl": os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai"),
                        "fallbackModel": os.environ.get("LLM_FALLBACK_MODEL", "qwen3:14B"),
                        "defaultOpenAiUrl": os.environ.get("SPRING_AI_OPENAI_BASE_URL", os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")),
                        "hasApiKey": has_api_key,
                        "hasGeminiApiKey": has_gemini_key,
                        "defaultModel": os.environ.get("LLM_MODEL", os.environ.get("SPRING_AI_OPENAI_CHAT_OPTIONS_MODEL", "")),
                        "plannerModel": os.environ.get("PLANNER_MODEL", "qwen3.6:27b"),
                        "workerModel": os.environ.get("WORKER_MODEL", "gemma4:12b"),
                        "reviewerModel": os.environ.get("REVIEWER_MODEL", "llama3.2:latest"),
                    })
                    return

                if path == "/api/repos":
                    token = self._get_github_token()
                    if not token:
                        self._send_json(401, {"error": "GITHUB_TOKEN is not configured."})
                        return
                    data, status = _github_get_json("/user/repos?per_page=100&sort=updated", token)
                    if 200 <= status < 300 and isinstance(data, list):
                        with ThreadPoolExecutor(max_workers=10) as pool:
                            enriched = list(pool.map(lambda r: _enrich_repo_security_counts(r, token), data))
                        self._send_json(200, sort_repos_by_priority(enriched))
                        return
                    self._send_json(status if 200 <= status < 500 else 502, data)
                    return

                parts = [p for p in path.split("/") if p]
                # /api/repos/{owner}/{repo}/issues
                if len(parts) == 5 and parts[0] == "api" and parts[1] == "repos" and parts[4] == "issues":
                    owner, repo = validate_repo_slug(f"{parts[2]}/{parts[3]}")
                    token = self._get_github_token()
                    data, status = _github_get_json(f"/repos/{owner}/{repo}/issues?state=open&per_page=100", token)
                    if 200 <= status < 300 and isinstance(data, list):
                        for item in data:
                            if isinstance(item, dict):
                                item["is_pull_request"] = "pull_request" in item
                        self._send_json(200, data)
                    else:
                        self._send_json(status if status >= 400 else 502, {"error": "Failed to fetch issues."})
                    return

                # /api/repos/{owner}/{repo}/alerts
                if len(parts) == 5 and parts[0] == "api" and parts[1] == "repos" and parts[4] == "alerts":
                    owner, repo = validate_repo_slug(f"{parts[2]}/{parts[3]}")
                    token = self._get_github_token()
                    if not helper_agent_factory:
                        self._send_json(501, {"error": "Helper agent not configured."})
                        return
                    agent = helper_agent_factory(token=token, owner=owner, dry_run=True)
                    _, prs = agent.get_open_issues_and_prs(repo)
                    summary = agent.assess_dependabot_alerts(repo, open_prs=prs, verbose=False)
                    self._send_json(200, summary)
                    return

                # /api/repos/{owner}/{repo}/code-scanning
                if len(parts) == 5 and parts[0] == "api" and parts[1] == "repos" and parts[4] == "code-scanning":
                    owner, repo = validate_repo_slug(f"{parts[2]}/{parts[3]}")
                    token = self._get_github_token()
                    severity = (query.get("severity") or [None])[0]
                    tool_name = (query.get("tool") or [None])[0]
                    summary = assess_code_scanning_alerts(
                        owner, repo, token=token, severity=severity, tool_name=tool_name, verbose=False
                    )
                    self._send_json(200, summary)
                    return

                # /api/repos/{owner}/{repo}/oss-upgrades
                if len(parts) == 5 and parts[0] == "api" and parts[1] == "repos" and parts[4] == "oss-upgrades":
                    owner, repo = validate_repo_slug(f"{parts[2]}/{parts[3]}")
                    token = self._get_github_token()
                    summary = assess_repo_oss_upgrades(owner, repo, token=token, verbose=False)
                    self._send_json(200, summary)
                    return

                if path == "/api/models":
                    provider = (query.get("provider") or ["openai"])[0]
                    base_url = (query.get("baseUrl") or [""])[0]
                    api_key = (query.get("apiKey") or [""])[0]
                    models = discover_models(provider, base_url, api_key)
                    self._send_json(200, models)
                    return

                if path == "/api/runs":
                    self._send_json(200, run_store.list_runs())
                    return

                if len(parts) == 3 and parts[0] == "api" and parts[1] == "runs":
                    run = run_store.get_run(parts[2])
                    if not run:
                        self._send_json(404, {"error": "Run not found."})
                        return
                    self._send_json(200, run)
                    return

                # Legacy GET /issue/create-pr compatibility
                if path == "/issue/create-pr":
                    issue_ref = (query.get("issueRef") or [""])[0]
                    repo_param = (query.get("repository") or [""])[0]
                    base_branch = (query.get("baseBranch") or ["main"])[0]
                    repository, num, is_pr = _parse_legacy_issue_ref(issue_ref, repo_param)
                    run_id = orchestrator.start_resolve_async(
                        {"repository": repository, "issueRef": num, "baseBranch": base_branch, "isPr": str(is_pr).lower()},
                        github_token=self._get_github_token(),
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                self._send_json(404, {"error": "Not found."})
            except SecurityValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": redact_secrets(str(exc))})

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            token = self._get_github_token()

            try:
                if path == "/issue/create-pr":
                    raw = self._read_body().decode("utf-8", errors="replace")
                    ctype = self.headers.get("Content-Type", "")
                    if "application/json" in ctype and raw.strip():
                        payload = json.loads(raw)
                    else:
                        form = parse_qs(raw)
                        query = parse_qs(parsed.query)
                        merged = {**query, **form}
                        payload = {k: v[0] for k, v in merged.items() if v}
                    repository, num, is_pr = _parse_legacy_issue_ref(
                        payload.get("issueRef", ""), payload.get("repository", "")
                    )
                    run_id = orchestrator.start_resolve_async(
                        {
                            "repository": repository,
                            "issueRef": num,
                            "baseBranch": payload.get("baseBranch", "main"),
                            "isPr": str(is_pr).lower(),
                        },
                        github_token=token,
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                payload = self._read_json_body()
                dry_run = str(payload.get("dryRun", "false")).lower() == "true"

                if path == "/api/resolve":
                    run_id = orchestrator.start_resolve_async(payload, github_token=token, dry_run=dry_run)
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/resolve-batch":
                    batch_id = orchestrator.start_batch_async(payload, github_token=token, dry_run=dry_run)
                    self._send_json(200, {"batchId": batch_id})
                    return

                if path == "/api/migrate-branch":
                    repository = payload.get("repository", "")
                    run_id = orchestrator.start_migrate_branch_async(
                        repository,
                        github_token=token,
                        dry_run=dry_run,
                        git_user_name=payload.get("gitUserName"),
                        git_user_email=payload.get("gitUserEmail"),
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/sync-forks":
                    repository = payload.get("repository")
                    force_reset = str(payload.get("forceReset", "false")).lower() == "true"
                    run_id = orchestrator.start_helper_task_async(
                        "sync-forks",
                        repository=repository,
                        github_token=token,
                        dry_run=dry_run,
                        force_reset=force_reset,
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/scan-repo":
                    repository = payload.get("repository")
                    run_id = orchestrator.start_helper_task_async(
                        "scan-repo", repository=repository, github_token=token, dry_run=dry_run
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/check-alerts":
                    repository = payload.get("repository")
                    run_id = orchestrator.start_helper_task_async(
                        "check-alerts", repository=repository, github_token=token, dry_run=dry_run
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/resolve-code-scanning":
                    run_id = orchestrator.start_resolve_code_scanning_async(
                        payload, github_token=token, dry_run=dry_run
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/check-code-scanning":
                    repository = payload.get("repository")
                    run_id = orchestrator.start_helper_task_async(
                        "check-code-scanning", repository=repository, github_token=token, dry_run=dry_run
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/check-oss-upgrades":
                    repository = payload.get("repository")
                    run_id = orchestrator.start_helper_task_async(
                        "check-oss-upgrades", repository=repository, github_token=token, dry_run=dry_run
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/check-stale":
                    run_id = orchestrator.start_helper_task_async(
                        "check-stale", repository=None, github_token=token, dry_run=dry_run
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                if path == "/api/run-all":
                    repository = payload.get("repository")
                    force_reset = str(payload.get("forceReset", "false")).lower() == "true"
                    run_id = orchestrator.start_helper_task_async(
                        "run-all",
                        repository=repository,
                        github_token=token,
                        dry_run=dry_run,
                        force_reset=force_reset,
                    )
                    self._send_json(200, {"runId": run_id})
                    return

                self._send_json(404, {"error": "Not found."})
            except (SecurityValidationError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": redact_secrets(str(exc))})

        def do_DELETE(self):
            parsed = urlparse(self.path)
            path = parsed.path
            parts = [p for p in path.split("/") if p]
            try:
                if path == "/api/runs":
                    run_store.delete_all_runs()
                    self._send_json(200, {"message": "All runs deleted successfully"})
                    return
                if len(parts) == 3 and parts[0] == "api" and parts[1] == "runs":
                    if run_store.delete_run(parts[2]):
                        self._send_json(200, {"message": "Run deleted successfully"})
                    else:
                        self._send_json(404, {"error": "Run not found."})
                    return
                self._send_json(404, {"error": "Not found."})
            except Exception as exc:
                self._send_json(500, {"error": redact_secrets(str(exc))})

    return ThreadingHTTPServer((host, int(port)), AgentRequestHandler)
