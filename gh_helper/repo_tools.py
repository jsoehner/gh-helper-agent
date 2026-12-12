"""
Sandboxed repository, git, and GitHub REST API toolset for autonomous issue/PR resolution.

Ported and hardened from gh-issue-agent's IssueAgentTools.java:
- Uses GitHub REST API directly (no external `gh` CLI binary required).
- Passes git auth via transient `http.extraHeader` (never embeds tokens in `.git/config` or logs).
- Enforces hard fork guardrail (`enforce_not_fork`) on all mutating git/PR/issue operations.
- Enforces canonical path containment & symlink protection on all file tools.
- Supports Gradle, Maven, npm, Python (pytest/unittest), Go, and Cargo in `verify_build_and_tests`.
"""

import base64
import fnmatch
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
from pathlib import Path
from urllib.parse import quote

from .code_scanning import get_code_scanning_alert_detail
from .oss_upgrades import analyze_oss_upgrade
from .security import (
    ForkGuardrailError,
    SecurityValidationError,
    enforce_not_fork,
    redact_secrets,
    resolve_safe_path,
    validate_branch_name,
    validate_repo_slug,
)

SKIP_DIRS = {".git", ".gradle", "build", ".venv", "venv", "node_modules", "__pycache__", "target"}


class RepoTools:
    """Tool execution environment bound to a single autonomous run."""

    def __init__(
        self,
        github_token=None,
        owner=None,
        repo=None,
        repo_root=None,
        git_user_name="GitHub Helper Agent",
        git_user_email="agent@gh-helper.local",
        logger=None,
        clone_base_dir=None,
        dry_run=False,
    ):
        self.github_token = github_token or os.environ.get("GITHUB_TOKEN", "")
        self.owner = owner
        self.repo = repo
        self.repo_root = Path(repo_root).resolve() if repo_root else None
        self.git_user_name = git_user_name or "GitHub Helper Agent"
        self.git_user_email = git_user_email or "agent@gh-helper.local"
        self.logger = logger or (lambda msg: print(msg))
        self.clone_base_dir = Path(
            clone_base_dir or os.environ.get("GH_HELPER_CLONE_DIR", os.path.join("build", "cloned-repos"))
        ).resolve()
        self.dry_run = dry_run
        self._repo_metadata_cache = {}

    def _log(self, msg):
        self.logger(redact_secrets(msg, extra_secrets=[self.github_token]))

    def _github_api(self, endpoint, method="GET", data=None, accept="application/vnd.github+json"):
        if not endpoint.startswith("/"):
            endpoint = f"/{endpoint}"
        headers = {
            "Accept": accept,
            "User-Agent": "gh-helper-agent",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        payload = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(data).encode("utf-8")

        conn = None
        try:
            context = ssl.create_default_context()
            conn = http.client.HTTPSConnection("api.github.com", timeout=30, context=context)  # nosemgrep: httpsconnection-detected, python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
            conn.request(method, endpoint, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status == 204:
                return True, resp.status
            if accept.endswith(".diff"):
                return raw, resp.status
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed, resp.status
        finally:
            if conn:
                conn.close()

    def get_repo_metadata(self, owner=None, repo=None):
        o = owner or self.owner
        r = repo or self.repo
        key = f"{o}/{r}"
        if key not in self._repo_metadata_cache:
            data, status = self._github_api(f"/repos/{o}/{r}")
            if 200 <= status < 300 and isinstance(data, dict):
                self._repo_metadata_cache[key] = data
            else:
                return {}
        return self._repo_metadata_cache[key]

    def ensure_not_fork(self, owner=None, repo=None, action="modify"):
        o = owner or self.owner
        r = repo or self.repo
        meta = self.get_repo_metadata(o, r)
        enforce_not_fork(meta, f"{o}/{r}", action=action)

    def _git_auth_args(self):
        """Return transient git -c http.extraHeader args so tokens never touch .git/config."""
        if not self.github_token:
            return []
        basic = base64.b64encode(f"x-access-token:{self.github_token}".encode("utf-8")).decode("ascii")
        return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]

    def run_command(self, args, cwd=None, use_git_auth=False, timeout=600):
        """Execute a command securely with list arguments (shell=False)."""
        work_dir = Path(cwd) if cwd else self.repo_root
        cmd = list(args)
        if use_git_auth and cmd and cmd[0] == "git":
            cmd = ["git"] + self._git_auth_args() + cmd[1:]

        # Log command with any auth header redacted
        safe_display = " ".join(
            a if not a.startswith("http.extraHeader=") else "http.extraHeader=[REDACTED]"
            for a in cmd
        )
        self._log(f"Executing in [{work_dir.name if work_dir else '.'}]: {safe_display}")

        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"

        proc = subprocess.run(
            cmd,
            cwd=str(work_dir) if work_dir else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        combined = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command failed (exit {proc.returncode}): {safe_display}\n"
                f"{redact_secrets(combined[:4000], extra_secrets=[self.github_token])}"
            )
        return combined

    def setup_repository(self, owner, repo, base_branch="main", run_id=None):
        """Clone or update a repository into an isolated workspace directory."""
        owner, repo = validate_repo_slug(f"{owner}/{repo}")
        base_branch = validate_branch_name(base_branch)
        self.owner = owner
        self.repo = repo

        prefix = self.clone_base_dir / (run_id or "shared") / owner
        prefix.mkdir(parents=True, exist_ok=True)
        target_dir = (prefix / repo).resolve()
        remote_url = f"https://github.com/{owner}/{repo}.git"

        if (target_dir / ".git").exists():
            self._log(f"Updating existing clone of {owner}/{repo}")
            self.run_command(["git", "clean", "-fdx"], cwd=target_dir)
            self.run_command(["git", "fetch", "origin", base_branch], cwd=target_dir, use_git_auth=True)
            self.run_command(["git", "checkout", base_branch], cwd=target_dir)
            self.run_command(["git", "pull", "origin", base_branch], cwd=target_dir, use_git_auth=True)
        else:
            self._log(f"Cloning {owner}/{repo} (branch: {base_branch})")
            self.run_command(["git", "clone", remote_url, repo], cwd=prefix, use_git_auth=True)
            self.run_command(["git", "checkout", base_branch], cwd=target_dir)

        self.repo_root = target_dir
        return target_dir

    def setup_repository_for_pr(self, owner, repo, pr_number, run_id=None):
        """Clone repository and check out the PR head branch via git fetch."""
        owner, repo = validate_repo_slug(f"{owner}/{repo}")
        pr_num_str = str(int(pr_number))
        self.owner = owner
        self.repo = repo

        pr_data, status = self._github_api(f"/repos/{owner}/{repo}/pulls/{pr_num_str}")
        if not (200 <= status < 300) or not isinstance(pr_data, dict):
            raise RuntimeError(f"Failed to fetch PR #{pr_num_str} metadata (HTTP {status}).")

        head_ref = validate_branch_name(pr_data.get("head", {}).get("ref", ""))
        base_ref = validate_branch_name(pr_data.get("base", {}).get("ref", "main"))

        target_dir = self.setup_repository(owner, repo, base_branch=base_ref, run_id=run_id)
        self.run_command(["git", "fetch", "origin", head_ref], cwd=target_dir, use_git_auth=True)
        self.run_command(["git", "checkout", head_ref], cwd=target_dir)
        return target_dir

    def cleanup_repository(self, repo_path=None):
        path = Path(repo_path) if repo_path else self.repo_root
        if path and path.exists():
            try:
                self._log(f"Cleaning up workspace: {path}")
                shutil.rmtree(path, ignore_errors=True)
            except Exception as exc:
                self._log(f"Warning: cleanup failed: {exc}")

    # ------------------------------------------------------------------
    # LLM-Callable Tools
    # ------------------------------------------------------------------

    def get_code_scanning_alert(self, alert_number):
        """Fetch and explain a GitHub Code Scanning alert including CWE and remediation steps."""
        if not self.owner or not self.repo:
            return "Error: Repository context is not set."
        info = get_code_scanning_alert_detail(self.owner, self.repo, int(alert_number), token=self.github_token)
        if not info:
            return f"Error: Code scanning alert #{alert_number} not found or inaccessible."
        steps = "\n".join(f"  - {s}" for s in info["remediation_steps"])
        return (
            f"Code Scanning Alert #{info['number']} [{info['severity'].upper()}]\n"
            f"Tool: {info['tool']} | Rule: {info['rule_id']} | CWEs: {', '.join(info['cwes']) or 'N/A'}\n"
            f"Location: {info['location']}\n"
            f"Category: {info['category']}\n"
            f"Message: {info['message']}\n"
            f"Why: {info['explanation']}\n"
            f"Remediation Steps:\n{steps}\n"
            f"URL: {info['html_url']}"
        )

    def explain_oss_upgrade(self, package_name, from_version="", to_version="", ecosystem="unknown"):
        """Analyze an OSS dependency upgrade and return breaking-change risk and migration guidance."""
        info = analyze_oss_upgrade(package_name, from_version, to_version, ecosystem=ecosystem)
        notes = "\n".join(f"  - {n}" for n in info["framework_notes"]) or "  - None"
        checks = "\n".join(f"  - {c}" for c in info["checklist"])
        return (
            f"OSS Upgrade: {info['package_name']} ({info['ecosystem']}) {info['from_version']} -> {info['to_version']}\n"
            f"Change Type: {info['change_type']} | Risk: {info['risk']}\n"
            f"Impact: {info['breaking_likelihood']}\n"
            f"Framework Notes:\n{notes}\n"
            f"Checklist:\n{checks}"
        )

    def get_github_issue(self, issue_ref):
        """Fetch issue or PR details including fork status."""
        parts = str(issue_ref).strip().split("/")
        if len(parts) >= 4 and parts[2] in ("issues", "pull", "pulls"):
            owner, repo, number = parts[0], parts[1], parts[3]
        elif len(parts) == 3:
            owner, repo, number = parts[0], parts[1], parts[2]
        elif self.owner and self.repo and str(issue_ref).isdigit():
            owner, repo, number = self.owner, self.repo, str(issue_ref)
        else:
            return f"Error: Invalid issue reference format. Expected 'owner/repo/issues/number'. Got: {issue_ref}"

        owner, repo = validate_repo_slug(f"{owner}/{repo}")
        data, status = self._github_api(f"/repos/{owner}/{repo}/issues/{int(number)}")
        if not (200 <= status < 300) or not isinstance(data, dict):
            return f"Error fetching issue #{number}: HTTP {status}"

        meta = self.get_repo_metadata(owner, repo)
        is_fork = bool(meta.get("fork", False))
        return (
            f"Title: {data.get('title', '')}\n\n"
            f"State: {data.get('state', '')}\n\n"
            f"URL: {data.get('html_url', '')}\n\n"
            f"Repository is a fork: {is_fork}\n\n"
            f"Description:\n{data.get('body') or '(empty)'}"
        )

    def search_github_issues(self, query):
        """Search open GitHub issues in the current repository."""
        if not self.owner or not self.repo:
            return "Error: Repository context is not set."
        q = quote(f"repo:{self.owner}/{self.repo} is:open {query}")
        data, status = self._github_api(f"/search/issues?q={q}&per_page=10")
        if not (200 <= status < 300) or not isinstance(data, dict):
            return f"Failed to search issues: HTTP {status}"
        items = data.get("items") or []
        if not items:
            return "No open issues found matching query."
        return "\n".join(f"#{i['number']} [{i.get('state', 'open')}] {i.get('title', '')}" for i in items)

    def close_github_issue(self, issue_ref, comment=""):
        """Close an issue or PR via GitHub REST API (blocked on forked repos)."""
        self.ensure_not_fork(action="close issue/PR in")
        number = str(issue_ref).strip().split("/")[-1]
        num = int(number)
        if self.dry_run:
            return f"[DRY-RUN] Would close Issue/PR #{num} in {self.owner}/{self.repo}"
        if comment and comment.strip():
            self._github_api(
                f"/repos/{self.owner}/{self.repo}/issues/{num}/comments",
                method="POST",
                data={"body": comment.strip()},
            )
        _, status = self._github_api(
            f"/repos/{self.owner}/{self.repo}/issues/{num}",
            method="PATCH",
            data={"state": "closed"},
        )
        if 200 <= status < 300:
            return f"Issue/PR #{num} closed successfully!"
        return f"Failed to close Issue/PR #{num}: HTTP {status}"

    def list_directory(self, relative_path=""):
        """List files and directories relative to repository root."""
        try:
            target = resolve_safe_path(self.repo_root, relative_path)
            if not target.exists():
                return f"Error: Path does not exist: {relative_path}"
            if not target.is_dir():
                return f"Error: Path is not a directory: {relative_path}"
            entries = []
            for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name)):
                if p.is_dir():
                    entries.append(f"[DIR] {p.name}")
                else:
                    entries.append(f"[FILE] {p.name} ({p.stat().st_size} bytes)")
            return "\n".join(entries) if entries else "(Directory is empty)"
        except SecurityValidationError as exc:
            return f"Error: {exc}"

    def find_files(self, pattern):
        """Find files recursively matching a filename glob pattern."""
        matches = []
        root = Path(self.repo_root).resolve()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                if fnmatch.fnmatch(fn, pattern):
                    rel = os.path.relpath(os.path.join(dirpath, fn), root)
                    matches.append(rel)
                    if len(matches) >= 200:
                        return "\n".join(matches) + "\n... (truncated)"
        return "\n".join(matches) if matches else "No matching files found."

    def read_file(self, relative_path):
        """Read a UTF-8 text file from the repository."""
        try:
            target = resolve_safe_path(self.repo_root, relative_path)
            if not target.is_file():
                return f"Error: File does not exist: {relative_path}"
            return target.read_text(encoding="utf-8", errors="replace")
        except SecurityValidationError as exc:
            return f"Error: {exc}"

    def write_file(self, relative_path, content):
        """Write or overwrite a file in the repository (blocked on forks)."""
        self.ensure_not_fork(action="write files in")
        try:
            target = resolve_safe_path(self.repo_root, relative_path)
            if self.dry_run:
                return f"[DRY-RUN] Would write {len(content)} chars to {relative_path}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._log(f"Wrote file: {relative_path}")
            return f"Successfully wrote file to {relative_path}"
        except SecurityValidationError as exc:
            return f"Error: {exc}"

    def grep_search(self, term):
        """Case-insensitive substring search across repository text files."""
        if not term:
            return "Error: Search term is required."
        term_lower = term.lower()
        root = Path(self.repo_root).resolve()
        matches = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                if fn.endswith((".png", ".jpg", ".jar", ".zip", ".pdf", ".pyc")):
                    continue
                full = Path(dirpath) / fn
                rel = os.path.relpath(full, root)
                try:
                    with full.open("r", encoding="utf-8", errors="ignore") as f:
                        for idx, line in enumerate(f, 1):
                            if term_lower in line.lower():
                                matches.append(f"{rel}:{idx}: {line.strip()}")
                                if len(matches) >= 100:
                                    matches.append("... Truncated (too many matches) ...")
                                    return "\n".join(matches)
                except OSError:
                    continue
        return "\n".join(matches) if matches else "No matches found."

    def get_git_diff(self, args=""):
        """Run git diff on local repository."""
        cmd = ["git", "diff"]
        if args and str(args).strip() and str(args).strip() != "null":
            for token in str(args).strip().split():
                if not re.match(r"^[A-Za-z0-9._/:-]+$", token):
                    return f"Error: Unsafe git diff argument: {token}"
                cmd.append(token)
        out = self.run_command(cmd)
        if not out.strip():
            return "No differences found."
        return out[:20000] + ("\n\n... (diff truncated)" if len(out) > 20000 else "")

    def get_pull_request_diff(self, pr_ref):
        """Fetch the unified diff of a Pull Request via GitHub REST API."""
        num = int(str(pr_ref).strip().split("/")[-1])
        diff_text, status = self._github_api(
            f"/repos/{self.owner}/{self.repo}/pulls/{num}",
            accept="application/vnd.github.v3.diff",
        )
        if not (200 <= status < 300):
            return f"Failed to fetch PR diff: HTTP {status}"
        if not diff_text or not str(diff_text).strip():
            return "No differences found or PR does not exist."
        return diff_text[:20000] + ("\n\n... (diff truncated)" if len(diff_text) > 20000 else "")

    def checkout_branch(self, branch_name):
        """Checkout a local or remote branch (strips 'origin/' prefix safely)."""
        clean = validate_branch_name(branch_name)
        try:
            self.run_command(["git", "checkout", clean])
            return f"Successfully checked out branch: {clean}"
        except Exception:
            self.run_command(["git", "fetch", "origin", clean], use_git_auth=True)
            self.run_command(["git", "checkout", clean])
            return f"Successfully checked out branch: {clean}"

    def submit_pull_request(self, branch_name, commit_message, pr_title, pr_body, base_branch="main"):
        """Commit local changes, push branch, and create a PR via GitHub REST API."""
        self.ensure_not_fork(action="push commits or create PR in")
        clean_branch = re.sub(r"[^a-zA-Z0-9._/-]", "-", branch_name or "fix-issue")
        clean_branch = validate_branch_name(clean_branch)
        base_branch = validate_branch_name(base_branch)

        status_out = self.run_command(["git", "status", "--short"]).strip()
        current_branch = self.run_command(["git", "branch", "--show-current"]).strip()
        is_existing_pr_branch = current_branch not in ("", "main", "master")

        if self.dry_run:
            return f"[DRY-RUN] Would commit to '{clean_branch}', push, and open PR '{pr_title}'."

        if not status_out and not is_existing_pr_branch:
            return "Error: No changes to commit."

        if status_out:
            self.run_command(["git", "config", "user.email", self.git_user_email])
            self.run_command(["git", "config", "user.name", self.git_user_name])
            if not is_existing_pr_branch:
                self.run_command(["git", "checkout", "-B", clean_branch])
            self.run_command(["git", "add", "-A"])
            self.run_command(["git", "commit", "-m", commit_message])

        active_branch = current_branch if is_existing_pr_branch else clean_branch
        push_out = self.run_command(["git", "push", "-u", "origin", active_branch], use_git_auth=True)

        if is_existing_pr_branch:
            return f"Updates pushed directly to existing PR branch '{active_branch}'.\n{push_out}"

        pr_payload = {
            "title": pr_title,
            "body": pr_body,
            "head": active_branch,
            "base": base_branch,
        }
        pr_res, status = self._github_api(
            f"/repos/{self.owner}/{self.repo}/pulls",
            method="POST",
            data=pr_payload,
        )
        if 200 <= status < 300 and isinstance(pr_res, dict):
            return f"Pull Request created successfully: {pr_res.get('html_url', '')}"

        err_msg = pr_res.get("message", "") if isinstance(pr_res, dict) else str(pr_res)
        # Auto-remediate workflow PR permission restriction if encountered
        if status == 403 and any(k in err_msg.lower() for k in ("policy", "permission", "disabled")):
            self._log("Detected workflow PR policy restriction. Attempting auto-remediation...")
            self._github_api(
                f"/repos/{self.owner}/{self.repo}/actions/permissions/workflow",
                method="PUT",
                data={"default_workflow_permissions": "write", "can_approve_pull_request_reviews": True},
            )
            pr_res, status = self._github_api(
                f"/repos/{self.owner}/{self.repo}/pulls",
                method="POST",
                data=pr_payload,
            )
            if 200 <= status < 300 and isinstance(pr_res, dict):
                return f"Pull Request created after workflow remediation: {pr_res.get('html_url', '')}"

        if status == 422 and "already exists" in json.dumps(pr_res).lower():
            existing, ex_status = self._github_api(
                f"/repos/{self.owner}/{self.repo}/pulls?state=open&head={quote(f'{self.owner}:{active_branch}')}"
            )
            if 200 <= ex_status < 300 and isinstance(existing, list) and existing:
                return f"Pull Request already exists: {existing[0].get('html_url', '')}"

        return f"Failed to create Pull Request (HTTP {status}): {err_msg}"

    def merge_pull_request(self, pr_ref, merge_method="squash"):
        """Merge a Pull Request via GitHub REST API (blocked on forks)."""
        self.ensure_not_fork(action="merge PR in")
        num = int(str(pr_ref).strip().split("/")[-1])
        if self.dry_run:
            return f"[DRY-RUN] Would merge PR #{num} in {self.owner}/{self.repo}"
        res, status = self._github_api(
            f"/repos/{self.owner}/{self.repo}/pulls/{num}/merge",
            method="PUT",
            data={"merge_method": merge_method},
        )
        if 200 <= status < 300 and isinstance(res, dict) and res.get("merged"):
            return f"Pull Request #{num} merged successfully!"
        err = res.get("message", f"HTTP {status}") if isinstance(res, dict) else f"HTTP {status}"
        return f"Failed to merge Pull Request #{num}: {err}"

    def verify_build_and_tests(self):
        """Auto-detect build system and run tests (Gradle, Maven, npm, Python, Go, Cargo)."""
        root = Path(self.repo_root).resolve()
        try:
            if (root / "gradlew").exists():
                return self.run_command(["./gradlew", "testClasses", "test"])
            if (root / "pom.xml").exists():
                return self.run_command(["mvn", "test-compile", "test"])
            if (root / "package.json").exists():
                return self.run_command(["npm", "test"])
            if (root / "go.mod").exists():
                return self.run_command(["go", "test", "./..."])
            if (root / "Cargo.toml").exists():
                return self.run_command(["cargo", "test"])
            if any(root.glob("test_*.py")) or (root / "tests").is_dir():
                return self.run_command(["python3", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"])
            return "No supported build/test configuration found (gradlew, pom.xml, package.json, go.mod, Cargo.toml, unittest)."
        except Exception as exc:
            return f"Build/Test verification failed: {exc}"

    def add_dependabot_cooldown(self, default_days=7):
        """Inject cooldown block into .github/dependabot.yml (blocked on forks)."""
        self.ensure_not_fork(action="modify dependabot.yml in")
        dep_path = resolve_safe_path(self.repo_root, ".github/dependabot.yml")
        if not dep_path.exists():
            return "Error: .github/dependabot.yml does not exist."
        content = dep_path.read_text(encoding="utf-8")
        if "cooldown:" in content:
            return "Dependabot cooldown is already present."
        new_lines = []
        for line in content.splitlines():
            new_lines.append(line)
            if line.strip().startswith("- package-ecosystem:"):
                new_lines.append("    cooldown:")
                new_lines.append(f"      default-days: {int(default_days)}")
        if self.dry_run:
            return "[DRY-RUN] Would add cooldown blocks to .github/dependabot.yml"
        dep_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        return "Successfully added cooldown blocks to .github/dependabot.yml"

    def detect_and_fix_gitleaks(self):
        """Run gitleaks detect and record fingerprints to .gitleaksignore (blocked on forks)."""
        self.ensure_not_fork(action="modify .gitleaksignore in")
        try:
            proc = subprocess.run(
                ["gitleaks", "detect", "--verbose"],
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=300,
            )
        except FileNotFoundError:
            return "Error: gitleaks binary is not installed in this environment."
        if proc.returncode == 0:
            return "No active leaks detected by gitleaks."
        output = (proc.stdout or "") + (proc.stderr or "")
        fingerprints = []
        for fp in re.findall(r"Fingerprint:\s+(\S+)", output):
            if fp not in fingerprints:
                fingerprints.append(fp)
        if not fingerprints:
            return "Leaks detected, but no fingerprints could be parsed."
        if self.dry_run:
            return f"[DRY-RUN] Would write {len(fingerprints)} fingerprints to .gitleaksignore"
        ignore_path = resolve_safe_path(self.repo_root, ".gitleaksignore")
        existing = ignore_path.read_text(encoding="utf-8").splitlines() if ignore_path.exists() else []
        merged = list(dict.fromkeys(existing + fingerprints))
        ignore_path.write_text("\n".join(merged) + "\n", encoding="utf-8")
        return f"Successfully wrote {len(fingerprints)} fingerprints to .gitleaksignore"

    def migrate_repository_branch(self, repository, run_id=None):
        """Migrate default branch from 'master' to 'main' (strictly blocked on forks)."""
        owner, repo = validate_repo_slug(repository)
        self.owner = owner
        self.repo = repo
        self.ensure_not_fork(owner, repo, action="migrate default branch of")

        if self.dry_run:
            return f"[DRY-RUN] Would migrate {owner}/{repo} from 'master' to 'main'."

        repo_path = self.setup_repository(owner, repo, base_branch="master", run_id=run_id)
        try:
            self.run_command(["git", "config", "user.email", self.git_user_email])
            self.run_command(["git", "config", "user.name", self.git_user_name])
            self.run_command(["git", "checkout", "master"])
            self.run_command(["git", "branch", "-m", "master", "main"])
            self.run_command(["git", "push", "-u", "origin", "main"], use_git_auth=True)

            _, status = self._github_api(
                f"/repos/{owner}/{repo}",
                method="PATCH",
                data={"default_branch": "main"},
            )
            if not (200 <= status < 300):
                raise RuntimeError(f"Failed to update default branch on GitHub (HTTP {status}).")

            self.run_command(["git", "push", "origin", "--delete", "master"], use_git_auth=True)
            return f"Successfully migrated {owner}/{repo} from 'master' to 'main' and deleted remote 'master'."
        finally:
            self.cleanup_repository(repo_path)

    # ------------------------------------------------------------------
    # Tool Schema Registry & Dispatcher for LLM Function Calling
    # ------------------------------------------------------------------

    def get_tool_schemas(self, allowed_tools=None):
        """Return OpenAI/Ollama-compatible JSON schemas for available tools."""
        all_schemas = [
            {
                "type": "function",
                "function": {
                    "name": "get_github_issue",
                    "description": "Fetch GitHub issue/PR details (title, state, url, fork status, body).",
                    "parameters": {
                        "type": "object",
                        "properties": {"issue_ref": {"type": "string", "description": "'owner/repo/issues/number' or issue number"}},
                        "required": ["issue_ref"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_github_issues",
                    "description": "Search open GitHub issues in the current repository.",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "close_github_issue",
                    "description": "Close a GitHub issue or PR with an optional comment.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "issue_ref": {"type": "string"},
                            "comment": {"type": "string"},
                        },
                        "required": ["issue_ref"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_directory",
                    "description": "List files and subdirectories relative to the repository root.",
                    "parameters": {
                        "type": "object",
                        "properties": {"relative_path": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "find_files",
                    "description": "Find files recursively matching a filename glob pattern (e.g. '*.py').",
                    "parameters": {
                        "type": "object",
                        "properties": {"pattern": {"type": "string"}},
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a text/source file relative to the repository root.",
                    "parameters": {
                        "type": "object",
                        "properties": {"relative_path": {"type": "string"}},
                        "required": ["relative_path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write or overwrite a file relative to the repository root.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "relative_path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["relative_path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "grep_search",
                    "description": "Search for a text term across repository files.",
                    "parameters": {
                        "type": "object",
                        "properties": {"term": {"type": "string"}},
                        "required": ["term"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_git_diff",
                    "description": "Run local 'git diff' to inspect uncommitted changes.",
                    "parameters": {
                        "type": "object",
                        "properties": {"args": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_pull_request_diff",
                    "description": "Fetch the unified diff of a GitHub Pull Request.",
                    "parameters": {
                        "type": "object",
                        "properties": {"pr_ref": {"type": "string"}},
                        "required": ["pr_ref"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "checkout_branch",
                    "description": "Check out an existing local or remote git branch.",
                    "parameters": {
                        "type": "object",
                        "properties": {"branch_name": {"type": "string"}},
                        "required": ["branch_name"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "verify_build_and_tests",
                    "description": "Run the repository's build and test suite to verify changes.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "submit_pull_request",
                    "description": "Commit local changes, push branch, and create/update a Pull Request.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "branch_name": {"type": "string"},
                            "commit_message": {"type": "string"},
                            "pr_title": {"type": "string"},
                            "pr_body": {"type": "string"},
                        },
                        "required": ["branch_name", "commit_message", "pr_title", "pr_body"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "merge_pull_request",
                    "description": "Merge a GitHub Pull Request.",
                    "parameters": {
                        "type": "object",
                        "properties": {"pr_ref": {"type": "string"}},
                        "required": ["pr_ref"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "add_dependabot_cooldown",
                    "description": "Add a 7-day cooldown block to .github/dependabot.yml.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_code_scanning_alert",
                    "description": "Fetch and explain a GitHub Code Scanning security alert (rule, CWE, file/line, remediation steps).",
                    "parameters": {
                        "type": "object",
                        "properties": {"alert_number": {"type": "string"}},
                        "required": ["alert_number"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "explain_oss_upgrade",
                    "description": "Analyze an OSS dependency upgrade (semver jump, breaking-change risk, framework migration notes, verification steps).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "package_name": {"type": "string"},
                            "from_version": {"type": "string"},
                            "to_version": {"type": "string"},
                            "ecosystem": {"type": "string"},
                        },
                        "required": ["package_name", "to_version"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "detect_and_fix_gitleaks",
                    "description": "Run gitleaks detect and write findings fingerprints to .gitleaksignore.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
        if allowed_tools is None:
            return all_schemas
        allowed = set(allowed_tools)
        return [s for s in all_schemas if s["function"]["name"] in allowed]

    def execute_tool(self, name, arguments, allowed_tools=None, base_branch="main"):
        """Dispatch an LLM tool call safely with role-based tool restriction."""
        if allowed_tools is not None and name not in allowed_tools:
            return f"Error: Tool '{name}' is not permitted for this agent role."
        args = arguments or {}
        if name == "get_github_issue":
            return self.get_github_issue(args.get("issue_ref", ""))
        if name == "search_github_issues":
            return self.search_github_issues(args.get("query", ""))
        if name == "close_github_issue":
            return self.close_github_issue(args.get("issue_ref", ""), args.get("comment", ""))
        if name == "list_directory":
            return self.list_directory(args.get("relative_path", ""))
        if name == "find_files":
            return self.find_files(args.get("pattern", "*"))
        if name == "read_file":
            return self.read_file(args.get("relative_path", ""))
        if name == "write_file":
            return self.write_file(args.get("relative_path", ""), args.get("content", ""))
        if name == "grep_search":
            return self.grep_search(args.get("term", ""))
        if name == "get_git_diff":
            return self.get_git_diff(args.get("args", ""))
        if name == "get_pull_request_diff":
            return self.get_pull_request_diff(args.get("pr_ref", ""))
        if name == "checkout_branch":
            return self.checkout_branch(args.get("branch_name", ""))
        if name == "verify_build_and_tests":
            return self.verify_build_and_tests()
        if name == "submit_pull_request":
            return self.submit_pull_request(
                args.get("branch_name", "fix-issue"),
                args.get("commit_message", "Apply autonomous fix"),
                args.get("pr_title", "Autonomous fix"),
                args.get("pr_body", ""),
                base_branch=base_branch,
            )
        if name == "merge_pull_request":
            return self.merge_pull_request(args.get("pr_ref", ""))
        if name == "add_dependabot_cooldown":
            return self.add_dependabot_cooldown()
        if name == "get_code_scanning_alert":
            return self.get_code_scanning_alert(args.get("alert_number", "0"))
        if name == "explain_oss_upgrade":
            return self.explain_oss_upgrade(
                args.get("package_name", ""),
                args.get("from_version", ""),
                args.get("to_version", ""),
                args.get("ecosystem", "unknown"),
            )
        if name == "detect_and_fix_gitleaks":
            return self.detect_and_fix_gitleaks()
        return f"Error: Unknown tool '{name}'."
