"""Comprehensive unit tests for merged gh-issue-agent features and security guardrails."""

import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import github_helper_agent as gha
from gh_helper.code_scanning import explain_code_scanning_alert, extract_cwe_ids
from gh_helper.llm_client import DEFAULT_GEMINI_BASE_URL, LLMClient, ToolCircuitBreakerError, discover_models
from gh_helper.orchestrator import RESEARCHER_TOOLS, IssueOrchestrator, jaccard_similarity
from gh_helper.oss_upgrades import analyze_oss_upgrade, classify_semver_change
from gh_helper.repo_tools import RepoTools
from gh_helper.run_store import RunStore
from gh_helper.security import (
    SECURITY_HEADERS,
    ForkGuardrailError,
    SecurityValidationError,
    enforce_not_fork,
    redact_secrets,
    resolve_safe_path,
    validate_branch_name,
    validate_llm_base_url,
    validate_repo_slug,
)
from gh_helper.web_server import _parse_legacy_issue_ref, create_server, sort_repos_by_priority


class TestSecurityGuardrails(unittest.TestCase):
    def test_enforce_not_fork_blocks_fork(self):
        with self.assertRaises(ForkGuardrailError):
            enforce_not_fork({"fork": True, "parent": {"full_name": "upstream/repo"}}, "user/repo", action="modify")

    def test_enforce_not_fork_allows_standalone(self):
        enforce_not_fork({"fork": False}, "user/repo", action="modify")

    def test_validate_repo_slug(self):
        self.assertEqual(validate_repo_slug("jsoehner/gh-helper-agent"), ("jsoehner", "gh-helper-agent"))
        for bad in ("", "no-slash", "../evil/repo", "owner/repo;rm -rf", "a/b/c"):
            with self.assertRaises(SecurityValidationError):
                validate_repo_slug(bad)

    def test_validate_branch_name_strips_origin(self):
        self.assertEqual(validate_branch_name("origin/feature/test-1"), "feature/test-1")
        for bad in ("", "-bad", "a..b", "bad;cmd"):
            with self.assertRaises(SecurityValidationError):
                validate_branch_name(bad)

    def test_validate_llm_base_url_blocks_ssrf(self):
        self.assertEqual(validate_llm_base_url("http://localhost:11434/"), "http://localhost:11434")
        self.assertEqual(validate_llm_base_url("https://api.openai.com/v1"), "https://api.openai.com/v1")
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
        ):
            with self.assertRaises(SecurityValidationError):
                validate_llm_base_url(bad)

    def test_resolve_safe_path_blocks_traversal_and_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            outside = Path(tmp) / "secret.txt"
            root.mkdir()
            outside.write_text("top-secret", encoding="utf-8")
            (root / "ok.txt").write_text("hello", encoding="utf-8")
            symlink = root / "escape.txt"
            symlink.symlink_to(outside)

            self.assertEqual(resolve_safe_path(root, "ok.txt"), (root / "ok.txt").resolve())
            with self.assertRaises(SecurityValidationError):
                resolve_safe_path(root, "../secret.txt")
            with self.assertRaises(SecurityValidationError):
                resolve_safe_path(root, "/etc/passwd")
            with self.assertRaises(SecurityValidationError):
                resolve_safe_path(root, "escape.txt")

    def test_redact_secrets(self):
        fake_gh = "ghp_" + "1234567890abcdef1234"
        fake_oai = "sk-" + "abcdefghijklmnopqrstuvwxyz"
        fake_gem = "AIza" + "SyDummyGeminiKeyValue1234567890"
        raw = f"token={fake_gh} url=https://x-access-token:secret@github.com/a/b key={fake_oai} gkey={fake_gem}"
        redacted = redact_secrets(raw, extra_secrets=["my-custom-secret-value"])
        self.assertNotIn(fake_gh, redacted)
        self.assertNotIn("x-access-token:secret", redacted)
        self.assertNotIn(fake_oai, redacted)
        self.assertNotIn(fake_gem, redacted)
        self.assertIn("[REDACTED_GH_TOKEN]", redacted)
        self.assertIn("[REDACTED_API_KEY]", redacted)
        self.assertIn("[REDACTED_GEMINI_KEY]", redacted)


class TestForkGuardrailInHelperAgent(unittest.TestCase):
    def test_process_repository_skips_mutations_on_fork(self):
        agent = gha.GitHubHelperAgent(token="tok", owner="jsoehner", dry_run=False)
        agent.get_open_issues_and_prs = MagicMock(return_value=(
            [{"number": 1, "title": "Security Scan 1"}, {"number": 2, "title": "Security Scan 2"}],
            [{"number": 10, "title": "Bump lodash", "user": {"login": "dependabot[bot]"}, "head": {"sha": "abc"}}],
        ))
        agent.assess_dependabot_alerts = MagicMock(return_value={"total": 0, "critical": 0, "high": 0, "medium": 0, "low": 0, "alerts": []})
        agent.merge_pr = MagicMock()
        agent.close_issue = MagicMock()
        agent.comment_on_issue_or_pr = MagicMock()

        summary = agent.process_repository("forked-repo", is_fork=True)

        self.assertTrue(summary.get("skipped_fork"))
        agent.merge_pr.assert_not_called()
        agent.close_issue.assert_not_called()
        agent.comment_on_issue_or_pr.assert_not_called()

    def test_force_reset_fork_to_upstream_discards_local_and_refuses_non_fork(self):
        agent = gha.GitHubHelperAgent(token="tok", owner="jsoehner", dry_run=False)
        calls = []

        def fake_api(endpoint, method="GET", data=None, retries=3):
            calls.append((method, endpoint, data))
            if endpoint == "/repos/jsoehner/my-fork" and method == "GET":
                return {
                    "name": "my-fork",
                    "fork": True,
                    "default_branch": "main",
                    "parent": {"name": "my-fork", "default_branch": "main", "owner": {"login": "upstream-org"}},
                }
            if endpoint == "/repos/upstream-org/my-fork/git/ref/heads/main":
                return {"object": {"sha": "1111111111111111111111111111111111111111"}}
            if endpoint == "/repos/jsoehner/my-fork/git/ref/heads/main":
                return {"object": {"sha": "2222222222222222222222222222222222222222"}}
            if endpoint == "/repos/jsoehner/my-fork/git/refs/heads/main" and method == "PATCH":
                return {"object": {"sha": data["sha"]}}
            if endpoint == "/repos/jsoehner/standalone" and method == "GET":
                return {"name": "standalone", "fork": False, "default_branch": "main"}
            return {}

        agent._api_call = fake_api
        # Force reset on forked repo succeeds with force=True
        self.assertTrue(agent.force_reset_fork_to_upstream("my-fork"))
        self.assertIn(
            ("PATCH", "/repos/jsoehner/my-fork/git/refs/heads/main", {"sha": "1111111111111111111111111111111111111111", "force": True}),
            calls,
        )
        # Refuses non-forked repo
        self.assertFalse(agent.force_reset_fork_to_upstream("standalone"))

    def test_sync_forks_with_force_reset_flag(self):
        agent = gha.GitHubHelperAgent(token="tok", owner="jsoehner", dry_run=False)
        fork_repo = {
            "name": "my-fork",
            "fork": True,
            "archived": False,
            "default_branch": "main",
            "parent": {"name": "my-fork", "default_branch": "main", "owner": {"login": "upstream-org"}},
        }
        agent.get_all_repositories = MagicMock(return_value=[fork_repo])
        agent.force_reset_fork_to_upstream = MagicMock(return_value=True)

        agent.sync_forks(force_reset=True)
        agent.force_reset_fork_to_upstream.assert_called_once_with(fork_repo, "main")


class TestRunStore(unittest.TestCase):
    def test_sqlite_run_store_crud_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(db_path=os.path.join(tmp, "runs.db"))
            run = store.create_run("42", "ISSUE", "jsoehner/demo")
            rid = run["id"]
            fake_gh = "ghp_" + "1234567890abcdef1234"
            store.append_log(rid, f"Using token {fake_gh}")
            store.update_status(rid, "SUCCESS", result="PR created")

            fetched = store.get_run(rid)
            self.assertEqual(fetched["status"], "SUCCESS")
            self.assertEqual(fetched["result"], "PR created")
            self.assertIn("[REDACTED_GH_TOKEN]", fetched["logs"][0])
            self.assertEqual(len(store.list_runs()), 1)

            self.assertTrue(store.delete_run(rid))
            self.assertIsNone(store.get_run(rid))


class TestLLMClient(unittest.TestCase):
    @patch("gh_helper.llm_client._http_json_request")
    def test_openai_tool_loop_and_circuit_breaker(self, mock_req):
        # Normal 1-tool-call then final answer
        mock_req.side_effect = [
            {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"relative_path": "a.py"}'},
                        }],
                    }
                }]
            },
            {
                "choices": [{
                    "message": {"content": "Done!", "tool_calls": []}
                }]
            },
        ]
        client = LLMClient("openai", "https://api.openai.com/v1", "gpt-4o", api_key="test", max_tool_calls=5)
        out = client.run_agent_loop("sys", "usr", [], lambda n, a: f"read:{a['relative_path']}")
        self.assertEqual(out, "Done!")

        # Circuit breaker trips when max_tool_calls exceeded
        mock_req.side_effect = None
        mock_req.return_value = {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "call_loop",
                        "type": "function",
                        "function": {"name": "list_directory", "arguments": "{}"},
                    }],
                }
            }]
        }
        # Strict circuit breaker trips when max_tool_calls exceeded
        client_low = LLMClient("openai", "https://api.openai.com/v1", "gpt-4o", api_key="test", max_tool_calls=2)
        with self.assertRaises(ToolCircuitBreakerError):
            client_low.run_agent_loop("sys", "usr", [], lambda n, a: "ok", strict_circuit_breaker=True)

        # Graceful wrap-up synthesizes final answer instead of crashing when budget exhausted
        mock_req.side_effect = [
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_directory", "arguments": "{}"}}]}}]},
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "list_directory", "arguments": "{}"}}]}}]},
            {"choices": [{"message": {"content": "Synthesized plan!", "tool_calls": []}}]},
        ]
        client_graceful = LLMClient("openai", "https://api.openai.com/v1", "gpt-4o", api_key="test", max_tool_calls=1)
        out_graceful = client_graceful.run_agent_loop("sys", "usr", [], lambda n, a: "file1.py")
        self.assertEqual(out_graceful, "Synthesized plan!")

    @patch("gh_helper.llm_client._http_json_request")
    def test_gemini_provider_defaults_discovery_and_chat(self, mock_req):
        fake_gem = "AIza" + "SyTestKey1234567890123456"
        mock_req.return_value = {"data": [{"id": "models/gemini-3.8-flash"}, {"id": "models/gemini-3-flash-preview"}, {"id": "models/text-embedding-004"}]}
        models = discover_models("gemini", "", api_key=fake_gem)
        self.assertEqual([m["name"] for m in models], ["gemini-3-flash-preview", "gemini-3.8-flash"])

        mock_req.side_effect = [
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_gem_1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"relative_path": ".github/dependabot.yml"}'},
                            "extra_content": {"google": {"thought_signature": "sig-abc-123"}},
                        }],
                    }
                }]
            },
            {
                "choices": [{"message": {"content": "Gemini fixed it!", "tool_calls": []}}]
            },
        ]
        client = LLMClient("gemini", None, None, api_key=fake_gem)
        self.assertEqual(client.base_url, DEFAULT_GEMINI_BASE_URL)
        self.assertEqual(client.model, "gemini-3-flash-preview")
        out = client.run_agent_loop("sys", "usr", [], lambda n, a: "version: 2")
        self.assertEqual(out, "Gemini fixed it!")
        # Verify Gemini thought_signature was preserved in the second turn payload
        second_call_messages = mock_req.call_args_list[-1].kwargs["payload"]["messages"]
        assistant_turn = [m for m in second_call_messages if m.get("role") == "assistant"][0]
        self.assertEqual(
            assistant_turn["tool_calls"][0]["extra_content"]["google"]["thought_signature"],
            "sig-abc-123",
        )

        # Missing Gemini API key fails fast with actionable message
        with patch.dict(os.environ, {}, clear=True):
            missing_client = LLMClient("gemini", None, None, api_key="")
            with self.assertRaises(Exception) as ctx:
                missing_client.validate_credentials()
            self.assertIn("GEMINI_API_KEY", str(ctx.exception))

    @patch("gh_helper.llm_client._http_json_request")
    def test_tool_calling_cache_invalidation_loop_breaker_and_timeouts(self, mock_req):
        from gh_helper.llm_client import DEFAULT_CLOUD_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS

        # Cloud providers default to 120s timeout; Ollama and llama.cpp retain 45m local timeout
        self.assertEqual(LLMClient("gemini", None, "gemini-3.8-flash", api_key="k").timeout, DEFAULT_CLOUD_TIMEOUT_SECONDS)
        self.assertEqual(LLMClient("openai", None, "gpt-4o", api_key="k").timeout, DEFAULT_CLOUD_TIMEOUT_SECONDS)
        self.assertEqual(LLMClient("ollama", None, "qwen3:14B").timeout, DEFAULT_TIMEOUT_SECONDS)
        llamacpp_client = LLMClient("llamacpp", None, "qwen4-local")
        self.assertEqual(llamacpp_client.provider, "llama.cpp")
        self.assertEqual(llamacpp_client.base_url, "http://127.0.0.1:9931/v1")
        self.assertEqual(llamacpp_client.timeout, DEFAULT_TIMEOUT_SECONDS)
        llamacpp_client.validate_credentials()

        # Mutating tool invalidates read-only cache so subsequent get_git_diff runs fresh
        executed = []
        mock_req.side_effect = [
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_git_diff", "arguments": "{}"}}]}}]},
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "write_file", "arguments": '{"relative_path": "a.txt", "content": "x"}'}}]}}]},
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "get_git_diff", "arguments": "{}"}}]}}]},
            {"choices": [{"message": {"content": "Fresh diff seen!", "tool_calls": []}}]},
        ]
        client = LLMClient("gemini", None, "gemini-3.8-flash", api_key="k")
        out = client.run_agent_loop("sys", "usr", [], lambda n, a: (executed.append(n) or f"res:{n}:{len(executed)}"))
        self.assertEqual(out, "Fresh diff seen!")
        self.assertEqual(executed, ["get_git_diff", "write_file", "get_git_diff"])

        # Repeated cached read-only tool loop breaks after 2 consecutive cached turns
        mock_req.side_effect = [
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "l1", "type": "function", "function": {"name": "read_file", "arguments": '{"relative_path": "a.txt"}'}}]}}]},
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "l2", "type": "function", "function": {"name": "read_file", "arguments": '{"relative_path": "a.txt"}'}}]}}]},
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "l3", "type": "function", "function": {"name": "read_file", "arguments": '{"relative_path": "a.txt"}'}}]}}]},
            {"choices": [{"message": {"content": "Broke out cleanly!", "tool_calls": []}}]},
        ]
        out_loop = client.run_agent_loop("sys", "usr", [], lambda n, a: "file-body")
        self.assertEqual(out_loop, "Broke out cleanly!")

        # Budget exhaustion on first call in a turn does not raise UnboundLocalError
        mock_req.side_effect = [
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "b1", "type": "function", "function": {"name": "list_directory", "arguments": "{}"}}]}}]},
            {"choices": [{"message": {"content": "Immediate wrap-up!", "tool_calls": []}}]},
        ]
        client_zero = LLMClient("gemini", None, "gemini-3.8-flash", api_key="k", max_tool_calls=0)
        self.assertEqual(client_zero.run_agent_loop("sys", "usr", [], lambda n, a: "ok"), "Immediate wrap-up!")


class TestRepoToolsAndOrchestrator(unittest.TestCase):
    def test_file_tools_and_dependabot_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".github").mkdir()
            (root / ".github" / "dependabot.yml").write_text(
                "version: 2\nupdates:\n  - package-ecosystem: 'pip'\n    directory: '/'\n",
                encoding="utf-8",
            )
            tools = RepoTools(github_token="tok", owner="jsoehner", repo="demo", repo_root=root)
            tools._repo_metadata_cache["jsoehner/demo"] = {"fork": False}

            self.assertIn("Successfully wrote", tools.write_file("hello.py", "print('hi')\n"))
            self.assertIn("print('hi')", tools.read_file("hello.py"))
            self.assertIn("hello.py", tools.find_files("*.py"))
            self.assertIn("hello.py:1", tools.grep_search("print"))
            # Role restriction blocks Researcher from write_file
            self.assertIn("not permitted", tools.execute_tool("write_file", {"relative_path": "x.py", "content": "1"}, allowed_tools=RESEARCHER_TOOLS))

            # Cooldown injection & idempotency
            self.assertIn("Successfully added cooldown", tools.add_dependabot_cooldown())
            self.assertIn("default-days: 7", (root / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
            self.assertIn("already present", tools.add_dependabot_cooldown())

    def test_orchestrator_blocks_forked_repo_before_cloning(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(db_path=os.path.join(tmp, "runs.db"))
            orch = IssueOrchestrator(store)
            with patch.object(RepoTools, "get_repo_metadata", return_value={"fork": True, "parent": {"full_name": "orig/repo"}}):
                res = orch.resolve_item({"repository": "jsoehner/forked", "issueRef": "12"}, github_token="tok")
                self.assertEqual(res["status"], "FAILED")
                self.assertIn("FORK GUARDRAIL BLOCKED", res["error"])

                batch_res = orch.resolve_batch({"repository": "jsoehner/forked"}, github_token="tok")
                self.assertEqual(batch_res[0]["status"], "FAILED")
                self.assertIn("FORK GUARDRAIL BLOCKED", batch_res[0]["error"])

                mig_res = orch.migrate_branch("jsoehner/forked", github_token="tok")
                self.assertEqual(mig_res["status"], "FAILED")
                self.assertIn("FORK GUARDRAIL BLOCKED", mig_res["error"])

    def test_jaccard_similarity(self):
        self.assertGreaterEqual(jaccard_similarity("Fix login timeout bug", "Fix login timeout error"), 0.3)
        self.assertLess(jaccard_similarity("Update README badges", "Fix PostgreSQL deadlock"), 0.3)

    def test_legacy_issue_ref_parser(self):
        self.assertEqual(_parse_legacy_issue_ref("jsoehner/demo/issues/42"), ("jsoehner/demo", "42", False))
        self.assertEqual(_parse_legacy_issue_ref("jsoehner/demo/42"), ("jsoehner/demo", "42", False))
        self.assertEqual(_parse_legacy_issue_ref("42", "jsoehner/demo"), ("jsoehner/demo", "42", False))


class TestHardenedWebServer(unittest.TestCase):
    def test_sort_repos_by_priority_places_gt_1_findings_first(self):
        repos = [
            {"name": "clean-recent", "open_issues_count": 0, "dependabot_alerts_count": 0, "security_findings_count": 0, "updated_at": "2026-12-11T08:00:00Z"},
            {"name": "one-issue", "open_issues_count": 1, "dependabot_alerts_count": 0, "security_findings_count": 0, "updated_at": "2026-12-11T07:00:00Z"},
            {"name": "two-alerts", "open_issues_count": 0, "dependabot_alerts_count": 1, "security_findings_count": 1, "updated_at": "2026-12-01T00:00:00Z"},
            {"name": "five-total", "open_issues_count": 2, "dependabot_alerts_count": 2, "security_findings_count": 1, "updated_at": "2026-11-01T00:00:00Z"},
        ]
        ordered = [r["name"] for r in sort_repos_by_priority(repos)]
        self.assertEqual(ordered, ["five-total", "two-alerts", "one-issue", "clean-recent"])

    def test_endpoints_security_headers_and_no_secret_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(db_path=os.path.join(tmp, "runs.db"))
            orch = IssueOrchestrator(store)
            server = create_server("127.0.0.1", 0, orch, store)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                # 1. GET / serves HTML with security headers
                conn.request("GET", "/")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("GitHub Helper", body)
                self.assertIn('value="no-forks"', body)
                self.assertIn('id="repo-sort"', body)
                for h_name in ("X-Content-Type-Options", "X-Frame-Options", "Content-Security-Policy", "Referrer-Policy"):
                    self.assertEqual(resp.getheader(h_name), SECURITY_HEADERS[h_name])
                self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))

                # 2. GET /api/config must NEVER leak API keys
                fake_oai = "sk-" + "supersecretkeyvalue12345"
                fake_gem = "AIza" + "SySuperSecretGeminiKey123456"
                with patch.dict(os.environ, {"OPENAI_API_KEY": fake_oai, "GEMINI_API_KEY": fake_gem}):
                    conn.request("GET", "/api/config")
                    resp = conn.getresponse()
                    cfg = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(cfg["hasApiKey"])
                    self.assertTrue(cfg["hasGeminiApiKey"])
                    self.assertIn("generativelanguage.googleapis.com", cfg["defaultGeminiUrl"])
                    self.assertNotIn("defaultApiKey", cfg)
                    self.assertNotIn(fake_oai, json.dumps(cfg))
                    self.assertNotIn(fake_gem, json.dumps(cfg))

                # 3. POST /api/resolve rejects invalid repo slug
                conn.request("POST", "/api/resolve", body=json.dumps({"repository": "../bad", "issueRef": "1"}), headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400)

                # 4. GET /api/runs returns list
                conn.request("GET", "/api/runs")
                resp = conn.getresponse()
                runs = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertIsInstance(runs, list)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()


class TestCodeScanningAndOssUpgrades(unittest.TestCase):
    def test_code_scanning_cwe_extraction_and_playbook(self):
        raw_alert = {
            "number": 7,
            "state": "open",
            "html_url": "https://github.com/jsoehner/demo/security/code-scanning/7",
            "tool": {"name": "Semgrep"},
            "rule": {
                "id": "python.lang.security.audit.subprocess-shell-true",
                "security_severity_level": "high",
                "description": "Subprocess call with shell=True identified.",
                "tags": ["security", "external/cwe/cwe-078"],
            },
            "most_recent_instance": {
                "location": {"path": "app/runner.py", "start_line": 42},
                "message": {"text": "Found subprocess call with shell=True"},
                "ref": "refs/heads/main",
            },
        }
        self.assertEqual(extract_cwe_ids(raw_alert["rule"]), ["CWE-78"])
        explained = explain_code_scanning_alert(raw_alert)
        self.assertEqual(explained["primary_cwe"], "CWE-78")
        self.assertIn("Command Injection", explained["category"])
        self.assertEqual(explained["location"], "app/runner.py:42")
        self.assertEqual(explained["strategy"], "AUTOMATED_LLM_FIX")
        self.assertGreaterEqual(len(explained["remediation_steps"]), 2)

    def test_resolve_code_scanning_blocks_fork(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(db_path=os.path.join(tmp, "runs.db"))
            orch = IssueOrchestrator(store)
            with patch.object(RepoTools, "get_repo_metadata", return_value={"fork": True, "parent": {"full_name": "orig/repo"}}):
                res = orch.resolve_code_scanning_alert(
                    {"repository": "jsoehner/forked", "alertNumber": "7"}, github_token="tok"
                )
                self.assertEqual(res["status"], "FAILED")
                self.assertIn("FORK GUARDRAIL BLOCKED", res["error"])

    def test_oss_upgrade_semver_classification_and_framework_notes(self):
        self.assertEqual(classify_semver_change("1.2.3", "1.2.4"), "PATCH")
        self.assertEqual(classify_semver_change("1.2.3", "1.3.0"), "MINOR")
        self.assertEqual(classify_semver_change("3.5.0", "4.0.0"), "MAJOR")
        self.assertEqual(classify_semver_change("4.0.0", "4.1.0-M2"), "PRERELEASE")

        info = analyze_oss_upgrade(
            "org.springframework.boot:spring-boot-starter-web",
            "3.5.16",
            "4.0.0",
            ecosystem="gradle",
            security_advisory="CVE-2026-0001",
        )
        self.assertEqual(info["change_type"], "MAJOR")
        self.assertEqual(info["risk"], "HIGH")
        self.assertEqual(info["motivation"], "SECURITY")
        self.assertTrue(any("Spring Boot" in n for n in info["framework_notes"]))
        self.assertIn("./gradlew", info["verification_command"])


class TestCliUiParityAndConsolidation(unittest.TestCase):
    def test_submit_pull_request_returns_existing_pr_url_on_422(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = RepoTools(github_token="tok", owner="jsoehner", repo="demo", repo_root=tmp)
            tools._repo_metadata_cache["jsoehner/demo"] = {"fork": False}
            with patch.object(tools, "run_command", side_effect=["M app.py", "main", "", "", "", "", "", ""]):
                with patch.object(
                    tools,
                    "_github_api",
                    side_effect=[
                        ({"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]}, 422),
                        ([{"html_url": "https://github.com/jsoehner/demo/pull/99"}], 200),
                    ],
                ):
                    msg = tools.submit_pull_request("fix-42", "fix: bug", "Fix #42", "Fixes #42")
                    self.assertIn("Pull Request already exists: https://github.com/jsoehner/demo/pull/99", msg)

    def test_web_api_check_stale_and_run_all_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(db_path=os.path.join(tmp, "runs.db"))
            mock_agent = MagicMock()
            mock_agent.owner = "jsoehner"
            mock_agent.token = "tok"
            orch = IssueOrchestrator(store, helper_agent_factory=lambda **kw: mock_agent)
            server = create_server("127.0.0.1", 0, orch, store, helper_agent_factory=lambda **kw: mock_agent)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                for endpoint in ("/api/check-stale", "/api/run-all"):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("POST", endpoint, body=b'{"dryRun":"true"}', headers={"Content-Type": "application/json"})
                    resp = conn.getresponse()
                    body = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200, f"{endpoint} failed")
                    self.assertIn("runId", body)
            finally:
                server.shutdown()
                server.server_close()

    def test_cli_run_history_management_commands(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "runs.db")
            store = RunStore(db_path=db_path)
            run = store.create_run("42", "ISSUE", "jsoehner/demo")
            store.append_log(run["id"], "Test log line")
            store.update_status(run["id"], "SUCCESS")

            script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "github_helper_agent.py")
            # --list-runs
            out_list = subprocess.run(
                [sys.executable, script, "--db-path", db_path, "--list-runs"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn(run["id"], out_list)

            # --show-run
            out_show = subprocess.run(
                [sys.executable, script, "--db-path", db_path, "--show-run", run["id"]],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("Test log line", out_show)

            # --delete-run
            out_del = subprocess.run(
                [sys.executable, script, "--db-path", db_path, "--delete-run", run["id"]],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("Deleted run", out_del)
            self.assertIsNone(store.get_run(run["id"]))

    def test_ui_includes_full_cli_parity_controls_and_per_run_delete(self):
        ui_path = Path(__file__).resolve().parent.parent / "static" / "index.html"
        html = ui_path.read_text(encoding="utf-8")
        for expected in ("btn-check-alerts", "btn-check-stale", "btn-scan-all", "btn-run-all", "deleteSingleRun"):
            self.assertIn(expected, html)


if __name__ == "__main__":
    unittest.main()
