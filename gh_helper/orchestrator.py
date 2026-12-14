"""
Autonomous Issue/PR Resolution Orchestrator.

Unifies gh-issue-agent's orchestration patterns into Python:
1. Multi-Agent Pipeline (Researcher -> Worker -> Reviewer) with least-privilege tool scoping.
2. Single-Agent Batch Evaluator (oldest-first sequential evaluation across open issues & PRs).
3. Jaccard-similarity duplicate issue assessment.
4. Branch migration (master -> main).
5. Hard Fork Guardrail: refuses all mutating operations on forked repositories
   (forks may only be updated from upstream via sync_forks).
"""

import io
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

from .code_scanning import assess_code_scanning_alerts, get_code_scanning_alert_detail
from .llm_client import LLMClient
from .oss_upgrades import assess_repo_oss_upgrades
from .repo_tools import RepoTools
from .security import ForkGuardrailError, redact_secrets, validate_branch_name, validate_repo_slug

RESEARCHER_TOOLS = {
    "get_github_issue",
    "get_code_scanning_alert",
    "explain_oss_upgrade",
    "search_github_issues",
    "close_github_issue",
    "list_directory",
    "find_files",
    "read_file",
    "grep_search",
    "get_pull_request_diff",
}

WORKER_TOOLS = {
    "list_directory",
    "find_files",
    "read_file",
    "write_file",
    "grep_search",
    "get_git_diff",
    "checkout_branch",
    "verify_build_and_tests",
    "add_dependabot_cooldown",
    "detect_and_fix_gitleaks",
}

REVIEWER_TOOLS = {
    "get_github_issue",
    "get_code_scanning_alert",
    "explain_oss_upgrade",
    "get_git_diff",
    "get_pull_request_diff",
    "verify_build_and_tests",
    "submit_pull_request",
    "merge_pull_request",
}

CODE_SCANNING_RESEARCHER_TOOLS = {
    "read_file",
    "grep_search",
    "list_directory",
    "find_files",
}

CODE_SCANNING_RESEARCHER_PROMPT = (
    "You are a focused Security Analyst Researcher Agent. The Code Scanning alert details and the "
    "affected file contents are ALREADY provided in the user prompt. Do NOT search GitHub issues, "
    "do NOT re-fetch the alert, and do NOT explore unrelated directories. Only read another file if "
    "strictly required to understand a direct import or caller. Produce a concise, exact "
    "Implementation Plan (which file, exact lines/changes, and how to test) in as few tool calls as possible (ideally 0-2)."
)

RESEARCHER_SYSTEM_PROMPT = (
    "You are an Expert Technical Analyst Researcher Agent. Your goal is to navigate the codebase, "
    "understand the issue or PR, and create a strict Implementation Plan detailing exactly which "
    "files to change and how. Keep tool calls minimal and focused (avoid broad directory walks). "
    "Before starting, check once for duplicate open issues using 'search_github_issues'. "
    "Do NOT attempt to write files or submit PRs."
)

WORKER_SYSTEM_PROMPT = (
    "You are an Expert Software Engineer Worker Agent. Your goal is to execute the Implementation Plan "
    "provided to you by editing the exact files requested. Do NOT explore the codebase broadly or submit PRs. "
    "Once you apply changes, you MUST run 'verify_build_and_tests' to verify the codebase compiles and all tests pass."
)

REVIEWER_SYSTEM_PROMPT = (
    "You are a Senior Code Reviewer and Committer Agent. Your goal is to review the applied changes "
    "and finalize the task by submitting or merging the Pull Request. Do NOT modify files. "
    "When creating a Pull Request, you MUST:\n"
    "1. Verify that the build compiles and tests pass using 'verify_build_and_tests' if not already verified.\n"
    "2. Use a valid Conventional Commits format for `commit_message` (e.g., `fix(security): ...`, `chore(deps): ...`, `ci: ...`, `docs: ...`, `refactor: ...`; never invent non-standard types like `security:`).\n"
    "3. Generate a comprehensive PR body with:\n"
    "   - **PR Summary**: Executive summary of key changes.\n"
    "   - **Detailed Description**: What was changed and why.\n"
    "   - **Risk Assessment**: Potential risks and mitigations.\n"
    "   - **Review Checklist**: Reviewer verification checklist.\n"
    "   - **Link to Issue**: Include 'Fixes #<issue_number>' so GitHub closes the issue when merged."
)


def _clean_words(text):
    if not text:
        return set()
    return {w for w in re.split(r"\W+", text.lower()) if len(w) >= 3}


def jaccard_similarity(text_a, text_b):
    """Compute Jaccard similarity over words of length >= 3."""
    s1 = _clean_words(text_a)
    s2 = _clean_words(text_b)
    if not s1 or not s2:
        return 0.0
    return len(s1 & s2) / len(s1 | s2)


class IssueOrchestrator:
    """Coordinates autonomous multi-agent, batch, migration, and maintenance runs."""

    def __init__(self, run_store, helper_agent_factory=None, max_workers=4):
        self.run_store = run_store
        self.helper_agent_factory = helper_agent_factory
        self.executor = ThreadPoolExecutor(max_workers=max_workers)

    def _default_key_for_provider(self, provider):
        prov = (provider or "openai").strip().lower()
        if prov == "ollama":
            return ""
        if prov in ("llama.cpp", "llamacpp", "llama-cpp", "llama_cpp"):
            return os.environ.get("LLAMACPP_API_KEY", "").strip().strip("'\"")
        if prov == "gemini":
            return (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or os.environ.get("GOOGLE_GEMINI_API_KEY")
                or os.environ.get("LLM_API_KEY", "")
            ).strip().strip("'\"")
        return (
            os.environ.get("LLM_API_KEY")
            or os.environ.get("SPRING_AI_OPENAI_API_KEY")
            or os.environ.get("OPENAI_API_KEY", "")
        ).strip().strip("'\"")

    def _resolve_llm_defaults(self, config):
        cfg = dict(config or {})
        provider = (cfg.get("llmProvider") or os.environ.get("LLM_PROVIDER", "openai")).strip()
        prov_lower = provider.lower()
        if prov_lower in ("llama.cpp", "llamacpp", "llama-cpp", "llama_cpp"):
            provider = "llama.cpp"
            prov_lower = "llama.cpp"
            default_url = os.environ.get("LLAMACPP_URL", "http://127.0.0.1:9931/v1")
            default_model = os.environ.get("LLAMACPP_MODEL", "")
        elif prov_lower == "ollama":
            default_url = os.environ.get("OLLAMA_URL", "http://localhost:11434")
            default_model = "qwen3:14B"
        elif prov_lower == "gemini":
            default_url = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
            default_model = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
        else:
            default_url = os.environ.get("SPRING_AI_OPENAI_BASE_URL", os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"))
            default_model = "gpt-4o"

        base_url = cfg.get("llmBaseUrl") or default_url
        api_key = (cfg.get("llmApiKey") or "").strip().strip("'\"") or self._default_key_for_provider(provider)
        model = (
            cfg.get("llmModel")
            or os.environ.get("LLM_MODEL")
            or os.environ.get("SPRING_AI_OPENAI_CHAT_OPTIONS_MODEL")
            or default_model
        )
        planner_provider = (cfg.get("plannerProvider") or provider).strip()
        worker_provider = (cfg.get("workerProvider") or provider).strip()
        return {
            "provider": provider,
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "planner_provider": planner_provider,
            "planner_base_url": cfg.get("plannerBaseUrl") or base_url,
            "planner_api_key": (cfg.get("plannerApiKey") or "").strip().strip("'\"") or api_key or self._default_key_for_provider(planner_provider),
            "planner_model": cfg.get("plannerModel") or model,
            "worker_provider": worker_provider,
            "worker_base_url": cfg.get("workerBaseUrl") or base_url,
            "worker_api_key": (cfg.get("workerApiKey") or "").strip().strip("'\"") or api_key or self._default_key_for_provider(worker_provider),
            "worker_model": cfg.get("workerModel") or model,
            "reviewer_model": cfg.get("reviewerModel") or model,
            "git_user_name": cfg.get("gitUserName") or "GitHub Helper Agent",
            "git_user_email": cfg.get("gitUserEmail") or "agent@gh-helper.local",
        }

    def _find_similar_issues(self, tools, owner, repo, current_issue_num):
        """Find open non-PR issues with Jaccard title similarity >= 0.3."""
        items, status = tools._github_api(f"/repos/{owner}/{repo}/issues?state=open&per_page=100")
        if not (200 <= status < 300) or not isinstance(items, list):
            return []

        current_issue = next((i for i in items if str(i.get("number")) == str(current_issue_num)), None)
        if not current_issue:
            data, st = tools._github_api(f"/repos/{owner}/{repo}/issues/{current_issue_num}")
            if 200 <= st < 300 and isinstance(data, dict):
                current_issue = data
        if not current_issue:
            return []

        current_title = current_issue.get("title", "")
        similar = []
        for issue in items:
            if "pull_request" in issue:
                continue
            sim = jaccard_similarity(current_title, issue.get("title", ""))
            if sim >= 0.3 or str(issue.get("number")) == str(current_issue_num):
                similar.append(issue)
        return similar

    def start_resolve_async(self, payload, github_token=None, dry_run=False):
        """Launch single-issue/PR multi-agent resolution asynchronously and return run_id."""
        repository = payload.get("repository", "")
        issue_ref = str(payload.get("issueRef", "")).strip()
        is_pr = str(payload.get("isPr", "false")).lower() == "true"
        validate_repo_slug(repository)
        if not issue_ref:
            raise ValueError("issueRef is required.")
        run = self.run_store.create_run(issue_ref, "PR" if is_pr else "ISSUE", repository)
        self.executor.submit(self.resolve_item, payload, github_token, dry_run, run["id"])
        return run["id"]

    def resolve_item(self, payload, github_token=None, dry_run=False, run_id=None):
        """Run the Multi-Agent Pipeline (Researcher -> Worker -> Reviewer) for an issue or PR."""
        repository = payload.get("repository", "")
        issue_ref = str(payload.get("issueRef", "")).strip()
        base_branch = validate_branch_name(payload.get("baseBranch") or "main")
        is_pr = str(payload.get("isPr", "false")).lower() == "true"
        owner, repo = validate_repo_slug(repository)

        if not run_id:
            run = self.run_store.create_run(issue_ref, "PR" if is_pr else "ISSUE", repository)
            run_id = run["id"]

        llm_cfg = self._resolve_llm_defaults(payload)
        secrets = [github_token, llm_cfg["api_key"], llm_cfg["planner_api_key"], llm_cfg["worker_api_key"]]

        def log(msg):
            self.run_store.append_log(run_id, msg, extra_secrets=secrets)

        tools = RepoTools(
            github_token=github_token,
            owner=owner,
            repo=repo,
            git_user_name=llm_cfg["git_user_name"],
            git_user_email=llm_cfg["git_user_email"],
            logger=log,
            dry_run=dry_run,
        )

        repo_path = None
        try:
            log(f"Starting autonomous resolution run: {run_id}")
            log(f"Target: {'PR' if is_pr else 'Issue'} #{issue_ref} in {owner}/{repo}")
            log(
                f"Models -> Planner: {llm_cfg['planner_model']} | "
                f"Worker: {llm_cfg['worker_model']} | Reviewer: {llm_cfg['reviewer_model']}"
            )

            # HARD FORK GUARDRAIL — never mutate forked repositories
            tools.ensure_not_fork(owner, repo, action="run autonomous issue/PR resolution on")

            active_issue_ref = issue_ref.split("/")[-1]
            if not is_pr:
                similar = self._find_similar_issues(tools, owner, repo, active_issue_ref)
                log(f"Similar issues assessment: found {len(similar)} related issue(s).")
                if len(similar) > 1:
                    similar.sort(key=lambda x: int(x["number"]))
                    lowest = int(similar[0]["number"])
                    highest = int(similar[-1]["number"])
                    if int(active_issue_ref) == highest:
                        for dup in similar:
                            dup_num = int(dup["number"])
                            if dup_num != highest:
                                log(f"Closing older duplicate issue #{dup_num} (superseded by #{highest})")
                                tools.close_github_issue(str(dup_num), f"Closed as duplicate of #{highest}")
                    else:
                        log(f"Redirecting resolution to lowest numbered related issue #{lowest}")
                        active_issue_ref = str(lowest)

            if is_pr:
                repo_path = tools.setup_repository_for_pr(owner, repo, active_issue_ref, run_id=run_id)
                task_prompt = (
                    f"Please review and resolve GitHub Pull Request #{active_issue_ref} in {owner}/{repo}. "
                    f"Inspect the files, fix any issues or apply requested changes, and submit/push the updates."
                )
            else:
                repo_path = tools.setup_repository(owner, repo, base_branch=base_branch, run_id=run_id)
                task_prompt = (
                    f"Please resolve GitHub issue '{owner}/{repo}/issues/{active_issue_ref}'. "
                    f"The base branch is '{base_branch}'."
                )

            researcher = LLMClient(
                llm_cfg["planner_provider"], llm_cfg["planner_base_url"],
                llm_cfg["planner_model"], llm_cfg["planner_api_key"],
            )
            worker = LLMClient(
                llm_cfg["worker_provider"], llm_cfg["worker_base_url"],
                llm_cfg["worker_model"], llm_cfg["worker_api_key"],
            )
            reviewer = LLMClient(
                llm_cfg["provider"], llm_cfg["base_url"],
                llm_cfg["reviewer_model"], llm_cfg["api_key"],
            )

            log("Stage 1/3: Invoking Researcher Agent to analyze and plan...")
            researcher_output = researcher.run_agent_loop(
                RESEARCHER_SYSTEM_PROMPT,
                task_prompt,
                tools.get_tool_schemas(RESEARCHER_TOOLS),
                lambda n, a: tools.execute_tool(n, a, RESEARCHER_TOOLS, base_branch=base_branch),
                logger=log,
            )

            log("Stage 2/3: Invoking Worker Agent to apply changes and verify tests...")
            worker_prompt = f"Original Task: {task_prompt}\n\nImplementation Plan:\n{researcher_output}"
            worker_output = worker.run_agent_loop(
                WORKER_SYSTEM_PROMPT,
                worker_prompt,
                tools.get_tool_schemas(WORKER_TOOLS),
                lambda n, a: tools.execute_tool(n, a, WORKER_TOOLS, base_branch=base_branch),
                logger=log,
            )

            log("Stage 3/3: Invoking Reviewer Agent to validate and submit/merge PR...")
            reviewer_prompt = f"Original Task: {task_prompt}\n\nWorker Output:\n{worker_output}"
            reviewer_output = reviewer.run_agent_loop(
                REVIEWER_SYSTEM_PROMPT,
                reviewer_prompt,
                tools.get_tool_schemas(REVIEWER_TOOLS),
                lambda n, a: tools.execute_tool(n, a, REVIEWER_TOOLS, base_branch=base_branch),
                logger=log,
            )

            log(f"Run completed successfully:\n{reviewer_output}")
            self.run_store.update_status(run_id, "SUCCESS", result=reviewer_output, extra_secrets=secrets)

            # Auto-trigger PR review if a new PR URL was created during an issue run
            pr_match = re.search(r"github\.com/[^/]+/[^/]+/pull/([0-9]+)", reviewer_output or "")
            if not is_pr and pr_match and not dry_run:
                new_pr_num = pr_match.group(1)
                log(f"Automatically triggering PR review for newly created PR #{new_pr_num}")
                pr_payload = dict(payload)
                pr_payload["issueRef"] = new_pr_num
                pr_payload["isPr"] = "true"
                self.start_resolve_async(pr_payload, github_token=github_token, dry_run=dry_run)

            return self.run_store.get_run(run_id)
        except ForkGuardrailError as exc:
            log(str(exc))
            self.run_store.update_status(run_id, "FAILED", error=str(exc), extra_secrets=secrets)
            return self.run_store.get_run(run_id)
        except Exception as exc:
            err = redact_secrets(str(exc), extra_secrets=secrets)
            log(f"Fatal error in agent execution: {err}")
            self.run_store.update_status(run_id, "FAILED", error=err, extra_secrets=secrets)
            return self.run_store.get_run(run_id)
        finally:
            if repo_path:
                tools.cleanup_repository(repo_path)

    def start_batch_async(self, payload, github_token=None, dry_run=False):
        """Launch sequential batch evaluation asynchronously and return batch_id."""
        repository = payload.get("repository", "")
        validate_repo_slug(repository)
        batch_id = str(uuid.uuid4())
        self.executor.submit(self.resolve_batch, payload, github_token, dry_run, batch_id)
        return batch_id

    def resolve_batch(self, payload, github_token=None, dry_run=False, batch_id=None):
        """Single-Agent Batch Evaluator: sequentially processes all open issues/PRs oldest-first."""
        repository = payload.get("repository", "")
        owner, repo = validate_repo_slug(repository)
        batch_id = batch_id or str(uuid.uuid4())
        llm_cfg = self._resolve_llm_defaults(payload)
        secrets = [github_token, llm_cfg["api_key"]]

        tools = RepoTools(
            github_token=github_token,
            owner=owner,
            repo=repo,
            git_user_name=llm_cfg["git_user_name"],
            git_user_email=llm_cfg["git_user_email"],
            dry_run=dry_run,
        )

        # HARD FORK GUARDRAIL before fetching/processing batch
        try:
            tools.ensure_not_fork(owner, repo, action="run batch issue/PR resolution on")
        except ForkGuardrailError as exc:
            run = self.run_store.create_run("BATCH", "BATCH", repository)
            self.run_store.append_log(run["id"], str(exc))
            self.run_store.update_status(run["id"], "FAILED", error=str(exc))
            return [self.run_store.get_run(run["id"])]

        items, status = tools._github_api(f"/repos/{owner}/{repo}/issues?state=open&per_page=100&direction=asc&sort=created")
        if not (200 <= status < 300) or not isinstance(items, list) or not items:
            return []

        results = []
        shared_repo_path = None
        try:
            for item in items:
                num = item["number"]
                is_pr = "pull_request" in item
                title = item.get("title", "")
                run = self.run_store.create_run(str(num), "PR" if is_pr else "ISSUE", repository)
                run_id = run["id"]

                def make_logger(rid):
                    return lambda m: self.run_store.append_log(rid, m, extra_secrets=secrets)

                log = make_logger(run_id)
                tools.logger = log
                log(f"Starting batch evaluation for {'PR' if is_pr else 'Issue'} #{num}: {title}")

                try:
                    if is_pr:
                        shared_repo_path = tools.setup_repository_for_pr(owner, repo, str(num), run_id=batch_id)
                        sys_prompt = (
                            "You are an expert autonomous software engineer agent. "
                            "Inspect the Pull Request using get_github_issue and get_pull_request_diff. "
                            "Analyze if it is still needed. Close if obsolete using close_github_issue, "
                            "merge if ready using merge_pull_request, or apply fixes with write_file and submit_pull_request."
                        )
                        user_prompt = f"Review Pull Request #{num} in {owner}/{repo}."
                    else:
                        shared_repo_path = tools.setup_repository(owner, repo, base_branch="main", run_id=batch_id)
                        sys_prompt = (
                            "You are an expert autonomous software engineer agent. "
                            "Inspect the issue using get_github_issue. Determine if already resolved in the codebase "
                            "(close with close_github_issue if so). Otherwise inspect files, apply fixes with write_file, "
                            "run verify_build_and_tests, and submit a PR with submit_pull_request."
                        )
                        user_prompt = f"Review Issue #{num} in {owner}/{repo}."

                    client = LLMClient(
                        llm_cfg["provider"], llm_cfg["base_url"],
                        llm_cfg["model"], llm_cfg["api_key"],
                    )
                    output = client.run_agent_loop(
                        sys_prompt,
                        user_prompt,
                        tools.get_tool_schemas(),
                        lambda n, a: tools.execute_tool(n, a),
                        logger=log,
                    )
                    log(f"Batch item completed: {output}")
                    self.run_store.update_status(run_id, "SUCCESS", result=output, extra_secrets=secrets)
                except Exception as exc:
                    err = redact_secrets(str(exc), extra_secrets=secrets)
                    log(f"Batch item failed: {err}")
                    self.run_store.update_status(run_id, "FAILED", error=err, extra_secrets=secrets)
                results.append(self.run_store.get_run(run_id))
        finally:
            if shared_repo_path:
                tools.cleanup_repository(shared_repo_path)

        return results

    def start_resolve_code_scanning_async(self, payload, github_token=None, dry_run=False):
        """Launch autonomous Multi-Agent remediation for a Code Scanning defect."""
        repository = payload.get("repository", "")
        alert_num = str(payload.get("alertNumber", "")).strip()
        validate_repo_slug(repository)
        if not alert_num.isdigit():
            raise ValueError("alertNumber (numeric) is required.")
        run = self.run_store.create_run(f"SAST #{alert_num}", "CODE_SCANNING", repository)
        self.executor.submit(self.resolve_code_scanning_alert, payload, github_token, dry_run, run["id"])
        return run["id"]

    def resolve_code_scanning_alert(self, payload, github_token=None, dry_run=False, run_id=None):
        """
        Multi-Agent Pipeline to understand and remediate a GitHub Code Scanning defect.
        Enforces hard fork guardrail before cloning or editing.
        """
        repository = payload.get("repository", "")
        alert_num = str(payload.get("alertNumber", "")).strip()
        base_branch = validate_branch_name(payload.get("baseBranch") or "main")
        owner, repo = validate_repo_slug(repository)

        if not run_id:
            run = self.run_store.create_run(f"SAST #{alert_num}", "CODE_SCANNING", repository)
            run_id = run["id"]

        llm_cfg = self._resolve_llm_defaults(payload)
        secrets = [github_token, llm_cfg["api_key"], llm_cfg["planner_api_key"], llm_cfg["worker_api_key"]]

        def log(msg):
            self.run_store.append_log(run_id, msg, extra_secrets=secrets)

        tools = RepoTools(
            github_token=github_token,
            owner=owner,
            repo=repo,
            git_user_name=llm_cfg["git_user_name"],
            git_user_email=llm_cfg["git_user_email"],
            logger=log,
            dry_run=dry_run,
        )

        repo_path = None
        try:
            log(f"Starting Code Scanning defect remediation run: {run_id}")
            log(f"Target: Code Scanning Alert #{alert_num} in {owner}/{repo}")

            # HARD FORK GUARDRAIL
            tools.ensure_not_fork(owner, repo, action="remediate code scanning alert in")

            # Validate LLM credentials BEFORE cloning the repository
            researcher = LLMClient(
                llm_cfg["planner_provider"], llm_cfg["planner_base_url"],
                llm_cfg["planner_model"], llm_cfg["planner_api_key"],
            )
            worker = LLMClient(
                llm_cfg["worker_provider"], llm_cfg["worker_base_url"],
                llm_cfg["worker_model"], llm_cfg["worker_api_key"],
            )
            reviewer = LLMClient(
                llm_cfg["provider"], llm_cfg["base_url"],
                llm_cfg["reviewer_model"], llm_cfg["api_key"],
            )
            researcher.validate_credentials()
            worker.validate_credentials()
            reviewer.validate_credentials()

            alert_info = get_code_scanning_alert_detail(owner, repo, int(alert_num), token=github_token)
            if not alert_info:
                raise RuntimeError(f"Code Scanning Alert #{alert_num} not found or inaccessible.")

            log(f"Alert #{alert_num} [{alert_info['severity'].upper()}] {alert_info['rule_id']} at {alert_info['location']}")
            log(f"Category: {alert_info['category']} | CWEs: {', '.join(alert_info['cwes']) or 'N/A'}")
            log(f"Why: {alert_info['explanation']}")

            repo_path = tools.setup_repository(owner, repo, base_branch=base_branch, run_id=run_id)
            target_file_snippet = ""
            if alert_info.get("path"):
                raw_file = tools.read_file(alert_info["path"])
                if not raw_file.startswith("Error:"):
                    lines = raw_file.splitlines()
                    if len(lines) <= 200:
                        numbered = "\n".join(f"{i + 1}: {ln}" for i, ln in enumerate(lines))
                    else:
                        sl = max(1, (alert_info.get("start_line") or 1) - 40)
                        el = min(len(lines), (alert_info.get("end_line") or sl) + 60)
                        numbered = "\n".join(f"{i + 1}: {lines[i]}" for i in range(sl - 1, el))
                    target_file_snippet = (
                        f"\n\nPre-loaded Target File (`{alert_info['path']}`):\n```\n{numbered}\n```\n"
                    )

            steps_text = "\n".join(f"- {s}" for s in alert_info["remediation_steps"])
            task_prompt = (
                f"Remediate GitHub Code Scanning Alert #{alert_num} in {owner}/{repo} (base branch '{base_branch}').\n"
                f"Tool: {alert_info['tool']} | Rule: {alert_info['rule_id']} | Severity: {alert_info['severity']}\n"
                f"CWEs: {', '.join(alert_info['cwes']) or 'N/A'} | Category: {alert_info['category']}\n"
                f"Location: {alert_info['location']}\n"
                f"Scanner Message: {alert_info['message']}\n"
                f"Why this is dangerous: {alert_info['explanation']}\n"
                f"Recommended Remediation Steps:\n{steps_text}"
                f"{target_file_snippet}\n"
                f"Inspect the vulnerable code, apply a clean defense-in-depth fix, add or run tests if applicable, "
                f"and submit a Pull Request."
            )

            log("Stage 1/3: Researcher analyzing vulnerable code and drafting remediation plan...")
            plan = researcher.run_agent_loop(
                CODE_SCANNING_RESEARCHER_PROMPT,
                task_prompt,
                tools.get_tool_schemas(CODE_SCANNING_RESEARCHER_TOOLS),
                lambda n, a: tools.execute_tool(n, a, CODE_SCANNING_RESEARCHER_TOOLS, base_branch=base_branch),
                logger=log,
            )

            log("Stage 2/3: Worker applying security fix and running build/tests...")
            worker_out = worker.run_agent_loop(
                WORKER_SYSTEM_PROMPT,
                f"Security Task:\n{task_prompt}\n\nRemediation Plan:\n{plan}",
                tools.get_tool_schemas(WORKER_TOOLS),
                lambda n, a: tools.execute_tool(n, a, WORKER_TOOLS, base_branch=base_branch),
                logger=log,
            )

            log("Stage 3/3: Reviewer validating fix and submitting security PR...")
            reviewer_out = reviewer.run_agent_loop(
                REVIEWER_SYSTEM_PROMPT,
                f"Security Task:\n{task_prompt}\n\nWorker Output:\n{worker_out}",
                tools.get_tool_schemas(REVIEWER_TOOLS),
                lambda n, a: tools.execute_tool(n, a, REVIEWER_TOOLS, base_branch=base_branch),
                logger=log,
            )

            log(f"Code Scanning remediation completed:\n{reviewer_out}")
            self.run_store.update_status(run_id, "SUCCESS", result=reviewer_out, extra_secrets=secrets)
            return self.run_store.get_run(run_id)
        except ForkGuardrailError as exc:
            log(str(exc))
            self.run_store.update_status(run_id, "FAILED", error=str(exc), extra_secrets=secrets)
            return self.run_store.get_run(run_id)
        except Exception as exc:
            err = redact_secrets(str(exc), extra_secrets=secrets)
            log(f"Code Scanning remediation failed: {err}")
            self.run_store.update_status(run_id, "FAILED", error=err, extra_secrets=secrets)
            return self.run_store.get_run(run_id)
        finally:
            if repo_path:
                tools.cleanup_repository(repo_path)

    def start_migrate_branch_async(self, repository, github_token=None, dry_run=False, git_user_name=None, git_user_email=None):
        """Launch master -> main branch migration asynchronously and return run_id."""
        validate_repo_slug(repository)
        run = self.run_store.create_run("Migration: master -> main", "MIGRATION", repository)
        self.executor.submit(self.migrate_branch, repository, github_token, dry_run, run["id"], git_user_name, git_user_email)
        return run["id"]

    def migrate_branch(self, repository, github_token=None, dry_run=False, run_id=None, git_user_name=None, git_user_email=None):
        """Migrate repository default branch from master to main (blocked on forks)."""
        validate_repo_slug(repository)
        if not run_id:
            run = self.run_store.create_run("Migration: master -> main", "MIGRATION", repository)
            run_id = run["id"]

        def log(msg):
            self.run_store.append_log(run_id, msg, extra_secrets=[github_token])

        tools = RepoTools(
            github_token=github_token,
            git_user_name=git_user_name or "GitHub Helper Agent",
            git_user_email=git_user_email or "agent@gh-helper.local",
            logger=log,
            dry_run=dry_run,
        )
        try:
            res = tools.migrate_repository_branch(repository, run_id=run_id)
            log(res)
            self.run_store.update_status(run_id, "SUCCESS", result=res, extra_secrets=[github_token])
        except Exception as exc:
            err = redact_secrets(str(exc), extra_secrets=[github_token])
            log(f"Migration failed: {err}")
            self.run_store.update_status(run_id, "FAILED", error=err, extra_secrets=[github_token])
        return self.run_store.get_run(run_id)

    def start_helper_task_async(self, task_type, repository=None, github_token=None, dry_run=False, force_reset=False):
        """Run gh-helper-agent maintenance tasks (sync-forks or scan-repo) with live log streaming."""
        label = repository or "all-repos"
        display_type = "FORCE-SYNC-FORKS" if (task_type == "sync-forks" and force_reset) else task_type.upper()
        run = self.run_store.create_run(task_type, display_type, label)
        self.executor.submit(self._run_helper_task, run["id"], task_type, repository, github_token, dry_run, force_reset)
        return run["id"]

    def _run_helper_task(self, run_id, task_type, repository, github_token, dry_run, force_reset=False):
        def log(msg):
            self.run_store.append_log(run_id, msg, extra_secrets=[github_token])

        if not self.helper_agent_factory:
            self.run_store.update_status(run_id, "FAILED", error="Helper agent factory not configured.")
            return

        try:
            owner = None
            repo_name = None
            if repository and "/" in repository:
                owner, repo_name = validate_repo_slug(repository)
            agent = self.helper_agent_factory(token=github_token, owner=owner, dry_run=dry_run)
            buf = io.StringIO()
            with redirect_stdout(buf):
                if task_type == "sync-forks":
                    agent.sync_forks(target_repo=repo_name, force_reset=force_reset)
                elif task_type == "scan-repo":
                    if repo_name:
                        summary = agent.process_repository(repo_name)
                        agent.print_execution_summary({repo_name: summary})
                    else:
                        agent.scan_and_fix_all()
                elif task_type == "check-alerts":
                    agent.check_all_dependabot_alerts(target_repo=repo_name)
                elif task_type == "check-code-scanning":
                    if owner and repo_name:
                        assess_code_scanning_alerts(owner, repo_name, token=github_token or agent.token, verbose=True)
                    else:
                        for r in agent.get_all_repositories(verbose=False):
                            assess_code_scanning_alerts(agent.owner, r["name"], token=github_token or agent.token, verbose=True)
                elif task_type == "check-oss-upgrades":
                    if owner and repo_name:
                        assess_repo_oss_upgrades(owner, repo_name, token=github_token or agent.token, verbose=True)
                    else:
                        for r in agent.get_all_repositories(verbose=False):
                            assess_repo_oss_upgrades(agent.owner, r["name"], token=github_token or agent.token, verbose=True)
                elif task_type == "check-stale":
                    agent.identify_and_manage_stale_repos(interactive=False)
                elif task_type == "run-all":
                    if repo_name:
                        summary = agent.process_repository(repo_name)
                        agent.print_execution_summary({repo_name: summary})
                    else:
                        agent.scan_and_fix_all()
                    agent.sync_forks(target_repo=repo_name, force_reset=force_reset)
                    agent.identify_and_manage_stale_repos(interactive=False)
                else:
                    raise ValueError(f"Unknown helper task: {task_type}")

            output = buf.getvalue()
            for line in output.splitlines():
                if line.strip():
                    log(line)
            self.run_store.update_status(run_id, "SUCCESS", result=output[-4000:] if output else "Completed.", extra_secrets=[github_token])
        except Exception as exc:
            err = redact_secrets(str(exc), extra_secrets=[github_token])
            log(f"Task failed: {err}")
            self.run_store.update_status(run_id, "FAILED", error=err, extra_secrets=[github_token])
