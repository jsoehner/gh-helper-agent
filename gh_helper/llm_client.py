"""
Zero-dependency LLM client supporting Ollama and OpenAI-compatible APIs.

Uses Python standard library http.client with explicit User-Agent headers,
SSRF URL validation, 45-minute read timeouts (for local/slow Ollama models),
and a per-stage tool-call circuit breaker (max 15 tool calls).
"""

import http.client
import json
import os
import ssl
import time
from urllib.parse import urlparse

from .security import redact_secrets, validate_llm_base_url

DEFAULT_TIMEOUT_SECONDS = 2700  # 45 minutes (matches gh-issue-agent for local LLMs)
DEFAULT_CLOUD_TIMEOUT_SECONDS = 120  # 2 minutes per turn for cloud APIs (Gemini/OpenAI)
MAX_TOOL_ITERATIONS = 20
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_LLAMACPP_BASE_URL = "http://127.0.0.1:9931/v1"


def _normalize_provider(provider):
    """Normalize provider aliases (e.g. llamacpp / llama-cpp -> llama.cpp)."""
    norm = (provider or "openai").strip().lower()
    if norm in ("llama.cpp", "llamacpp", "llama-cpp", "llama_cpp"):
        return "llama.cpp"
    return norm
_READ_ONLY_TOOLS = {
    "read_file",
    "list_directory",
    "find_files",
    "grep_search",
    "search_github_issues",
    "get_github_issue",
    "get_code_scanning_alert",
    "get_pull_request_diff",
    "get_git_diff",
}


class ToolCircuitBreakerError(RuntimeError):
    """Raised when an agent stage exceeds the maximum allowed tool iterations."""


class LLMClientError(RuntimeError):
    """Raised on unrecoverable LLM HTTP or protocol errors."""


def _http_json_request(url, method="GET", payload=None, headers=None, timeout=DEFAULT_TIMEOUT_SECONDS, retries=2):
    """Perform an HTTP/HTTPS JSON request using stdlib http.client with transient retry."""
    safe_url = validate_llm_base_url(url)
    parsed = urlparse(safe_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    req_headers = {
        "User-Agent": "gh-helper-agent",
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)

    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    attempts = max(1, int(retries))
    last_exc = None
    for attempt in range(attempts):
        conn = None
        try:
            if parsed.scheme == "https":
                context = ssl.create_default_context()
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)  # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                return json.loads(raw) if raw.strip() else {}
            err = LLMClientError(f"LLM API HTTP {resp.status}: {redact_secrets(raw[:500])}")
            if resp.status in (429, 502, 503, 504) and attempt + 1 < attempts:
                last_exc = err
                time.sleep(min(2 * (attempt + 1), 5))
                continue
            raise err
        except LLMClientError:
            raise
        except TimeoutError as exc:
            last_exc = LLMClientError("LLM Request Timed Out")
            if attempt + 1 < attempts:
                time.sleep(1)
                continue
            raise last_exc from exc
        except Exception as exc:
            raise LLMClientError(f"LLM request failed: {redact_secrets(str(exc))}") from exc
        finally:
            if conn:
                conn.close()
    raise last_exc or LLMClientError("LLM request failed")


def discover_models(provider, base_url, api_key=None):
    """Discover available models from Ollama (/api/tags + /api/ps), llama.cpp, Gemini, or OpenAI (/models)."""
    provider_norm = _normalize_provider(provider)
    if not base_url:
        if provider_norm == "ollama":
            base_url = os.environ.get("OLLAMA_URL", "http://localhost:11434")
        elif provider_norm == "llama.cpp":
            base_url = os.environ.get("LLAMACPP_URL", DEFAULT_LLAMACPP_BASE_URL)
        elif provider_norm == "gemini":
            base_url = DEFAULT_GEMINI_BASE_URL
        else:
            base_url = "https://api.openai.com/v1"
    safe_base = validate_llm_base_url(base_url)

    if provider_norm == "ollama":
        try:
            tags_data = _http_json_request(f"{safe_base}/api/tags", timeout=15)
            models = tags_data.get("models") or []
            loaded = set()
            try:
                ps_data = _http_json_request(f"{safe_base}/api/ps", timeout=10)
                for m in ps_data.get("models") or []:
                    if isinstance(m, dict) and m.get("name"):
                        loaded.add(m["name"])
            except Exception:
                pass
            result = []
            for m in models:
                if isinstance(m, dict) and m.get("name"):
                    name = m["name"]
                    result.append({"name": name, "status": "Loaded" if name in loaded else "Available"})
            if result:
                return result
        except Exception:
            pass
        return [
            {"name": "llama3.2:latest", "status": "Offline Fallback"},
            {"name": "qwen2.5:latest", "status": "Offline Fallback"},
            {"name": "qwen3:14B", "status": "Offline Fallback"},
        ]

    # OpenAI / Gemini (OpenAI-compatible) / OpenAI-compatible
    try:
        headers = {}
        effective_key = (api_key or "").strip().strip("'\"")
        if not effective_key and provider_norm == "gemini":
            effective_key = (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or os.environ.get("GOOGLE_GEMINI_API_KEY")
                or os.environ.get("LLM_API_KEY", "")
            ).strip().strip("'\"")
        elif not effective_key and provider_norm == "llama.cpp":
            effective_key = (
                os.environ.get("LLAMACPP_API_KEY")
                or os.environ.get("LLM_API_KEY", "")
            ).strip().strip("'\"")
        elif not effective_key and provider_norm == "openai":
            effective_key = (
                os.environ.get("LLM_API_KEY")
                or os.environ.get("SPRING_AI_OPENAI_API_KEY")
                or os.environ.get("OPENAI_API_KEY", "")
            ).strip().strip("'\"")
        if effective_key and effective_key != "YOUR_OPENAI_API_KEY_HERE":
            headers["Authorization"] = f"Bearer {effective_key}"
        models_data = _http_json_request(f"{safe_base}/models", headers=headers, timeout=15)
        data = models_data.get("data") or []
        result = []
        for m in data:
            if isinstance(m, dict) and m.get("id"):
                model_id = str(m["id"])
                if provider_norm == "gemini":
                    if model_id.startswith("models/"):
                        model_id = model_id[len("models/"):]
                    lower_id = model_id.lower()
                    if any(skip in lower_id for skip in ("embedding", "imagen", "veo", "aqa", "tts", "audio", "robotics")):
                        continue
                result.append({"name": model_id, "status": "Available"})
        if result:
            if provider_norm == "gemini":
                result.sort(
                    key=lambda x: (
                        0 if x["name"] == "gemini-3-flash-preview" else (1 if "gemini-3" in x["name"] else (2 if "flash" in x["name"] else 3)),
                        x["name"],
                    )
                )
            return result
    except Exception:
        pass
    if provider_norm == "llama.cpp":
        return [
            {"name": "local-model", "status": "Offline Fallback"},
        ]
    if provider_norm == "gemini":
        return [
            {"name": "gemini-3-flash-preview", "status": "Offline Fallback"},
            {"name": "gemini-3.8-flash", "status": "Offline Fallback"},
            {"name": "gemini-3.1-pro-preview", "status": "Offline Fallback"},
        ]
    return [
        {"name": "gpt-4o", "status": "Offline Fallback"},
        {"name": "gpt-4o-mini", "status": "Offline Fallback"},
        {"name": "gpt-3.5-turbo", "status": "Offline Fallback"},
    ]


class LLMClient:
    """Unified chat-with-tools client for Ollama, llama.cpp, Google Gemini, and OpenAI-compatible endpoints."""

    def __init__(self, provider, base_url, model, api_key=None, timeout=None, max_tool_calls=MAX_TOOL_ITERATIONS):
        self.provider = _normalize_provider(provider)
        if not base_url:
            if self.provider == "ollama":
                base_url = os.environ.get("OLLAMA_URL", "http://localhost:11434")
            elif self.provider == "llama.cpp":
                base_url = os.environ.get("LLAMACPP_URL", DEFAULT_LLAMACPP_BASE_URL)
            elif self.provider == "gemini":
                base_url = DEFAULT_GEMINI_BASE_URL
            else:
                base_url = "https://api.openai.com/v1"
        self.base_url = validate_llm_base_url(base_url)
        if not model:
            if self.provider == "ollama":
                model = "qwen3:14B"
            elif self.provider == "llama.cpp":
                discovered = discover_models("llama.cpp", self.base_url, api_key=api_key)
                if discovered and discovered[0].get("status") != "Offline Fallback":
                    model = discovered[0]["name"]
                else:
                    model = "local-model"
            elif self.provider == "gemini":
                model = "gemini-3-flash-preview"
            else:
                model = "gpt-4o"
        self.model = model
        clean_key = (api_key or "").strip().strip("'\"")
        if not clean_key:
            if self.provider == "gemini":
                clean_key = (
                    os.environ.get("GEMINI_API_KEY")
                    or os.environ.get("GOOGLE_API_KEY")
                    or os.environ.get("GOOGLE_GEMINI_API_KEY")
                    or os.environ.get("LLM_API_KEY", "")
                ).strip().strip("'\"")
            elif self.provider == "llama.cpp":
                clean_key = (
                    os.environ.get("LLAMACPP_API_KEY")
                    or os.environ.get("LLM_API_KEY", "")
                ).strip().strip("'\"")
            elif self.provider == "openai":
                clean_key = (
                    os.environ.get("LLM_API_KEY")
                    or os.environ.get("SPRING_AI_OPENAI_API_KEY")
                    or os.environ.get("OPENAI_API_KEY", "")
                ).strip().strip("'\"")
        self.api_key = clean_key
        if timeout is None:
            self.timeout = (
                DEFAULT_TIMEOUT_SECONDS
                if self.provider in ("ollama", "llama.cpp")
                else DEFAULT_CLOUD_TIMEOUT_SECONDS
            )
        else:
            self.timeout = timeout
        self.max_tool_calls = max_tool_calls

    def validate_credentials(self):
        """Fail fast before cloning repos if a cloud LLM provider is missing its API key."""
        if self.provider == "gemini" and not self.api_key:
            raise LLMClientError(
                "Google Gemini API key is missing. Set GEMINI_API_KEY (or GOOGLE_API_KEY) in .env / environment, "
                "or enter your Gemini API key in the Web UI 'API Key' field."
            )
        if self.provider == "openai" and "api.openai.com" in self.base_url and not self.api_key:
            raise LLMClientError(
                "OpenAI API key is missing. Set OPENAI_API_KEY in .env / environment, "
                "or enter your API key in the Web UI 'API Key' field."
            )

    def _chat_once(self, messages, tools):
        """Send a single chat turn and return (content, tool_calls, raw_assistant_message)."""
        if self.provider == "ollama":
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": False,
            }
            if tools:
                payload["tools"] = tools
            data = _http_json_request(
                f"{self.base_url}/api/chat",
                method="POST",
                payload=payload,
                timeout=self.timeout,
            )
            msg = data.get("message") or {}
            content = msg.get("content") or ""
            raw_calls = msg.get("tool_calls") or []
            norm_calls = []
            for idx, call in enumerate(raw_calls):
                fn = call.get("function") or {}
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                norm_calls.append({
                    "id": call.get("id") or f"ollama_call_{idx}",
                    "name": fn.get("name", ""),
                    "arguments": args if isinstance(args, dict) else {},
                })
            return content, norm_calls, msg

        # OpenAI / Gemini (OpenAI-compatible)
        self.validate_credentials()
        headers = {}
        if self.api_key and self.api_key != "YOUR_OPENAI_API_KEY_HERE":
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": messages,
        }
        if self.provider == "gemini" and "gemini-3" in (self.model or "").lower():
            effort = os.environ.get("GEMINI_REASONING_EFFORT", "low").strip().lower()
            if effort and effort != "none":
                payload["reasoning_effort"] = effort
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        try:
            data = _http_json_request(
                f"{self.base_url}/chat/completions",
                method="POST",
                payload=payload,
                headers=headers,
                timeout=self.timeout,
            )
        except LLMClientError as exc:
            if "reasoning_effort" in payload and "400" in str(exc):
                payload.pop("reasoning_effort", None)
                data = _http_json_request(
                    f"{self.base_url}/chat/completions",
                    method="POST",
                    payload=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
            else:
                raise
        choices = data.get("choices") or []
        if not choices:
            return "", [], None
        msg = choices[0].get("message") or {}
        content = msg.get("content") or ""
        raw_calls = msg.get("tool_calls") or []
        norm_calls = []
        for idx, call in enumerate(raw_calls):
            fn = call.get("function") or {}
            args = fn.get("arguments") or "{}"
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            norm_calls.append({
                "id": call.get("id") or f"call_{idx}",
                "name": fn.get("name", ""),
                "arguments": args if isinstance(args, dict) else {},
            })
        return content, norm_calls, msg

    def run_agent_loop(
        self,
        system_prompt,
        user_prompt,
        tool_schemas,
        tool_executor,
        logger=None,
        strict_circuit_breaker=False,
    ):
        """
        Execute an autonomous tool-calling conversation loop until the LLM returns
        a final response without tool calls.

        Anti-thrashing safeguards:
        - Deduplicates repeated identical read-only tool calls.
        - Warns the model when approaching the tool budget.
        - When the budget is exhausted, performs a final tool-less synthesis turn
          (unless strict_circuit_breaker=True, which raises ToolCircuitBreakerError).
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        tool_calls_count = 0
        seen_readonly_calls = {}
        consecutive_cached_turns = 0

        while True:
            content, tool_calls, raw_msg = self._chat_once(messages, tool_schemas)
            if not tool_calls:
                return content

            # Preserve the raw assistant message verbatim so provider-specific fields
            # (such as Gemini 3+ extra_content.google.thought_signature on tool_calls)
            # are echoed back intact on subsequent turns.
            if isinstance(raw_msg, dict) and raw_msg.get("tool_calls"):
                assistant_entry = dict(raw_msg)
                assistant_entry.setdefault("role", "assistant")
                messages.append(assistant_entry)
            elif self.provider == "ollama":
                messages.append({
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {"function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in tool_calls
                    ],
                })
            else:
                messages.append({
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": json.dumps(c["arguments"]),
                            },
                        }
                        for c in tool_calls
                    ],
                })

            budget_exhausted = False
            turn_cached_count = 0
            for call in tool_calls:
                tool_calls_count += 1
                tool_name = call["name"]
                tool_args = call["arguments"]
                if tool_calls_count > self.max_tool_calls:
                    if strict_circuit_breaker:
                        raise ToolCircuitBreakerError(
                            f"Circuit Breaker Tripped: Exceeded maximum tool iterations ({self.max_tool_calls})"
                        )
                    budget_exhausted = True
                    result_str = (
                        f"[Tool budget reached ({self.max_tool_calls}/{self.max_tool_calls})]. "
                        "Do not call any more tools; provide your final response now."
                    )
                else:
                    arg_preview = ", ".join(
                        f"{k}={repr(str(v)[:60])}" for k, v in (tool_args or {}).items()
                    )
                    if logger:
                        logger(f"[Tool #{tool_calls_count}/{self.max_tool_calls}] {tool_name}({arg_preview})")

                    dedup_key = (tool_name, json.dumps(tool_args or {}, sort_keys=True))
                    if tool_name in _READ_ONLY_TOOLS and dedup_key in seen_readonly_calls:
                        turn_cached_count += 1
                        result_str = (
                            f"[Cached] Already called {tool_name} with identical arguments earlier. "
                            "Reuse the previous output and proceed to your next step."
                        )
                    else:
                        try:
                            result = tool_executor(tool_name, tool_args)
                        except Exception as exc:
                            result = f"Tool error ({tool_name}): {redact_secrets(str(exc))}"
                        result_str = str(result)
                        if len(result_str) > 20000:
                            result_str = result_str[:20000] + "\n... (output truncated)"
                        if tool_name in _READ_ONLY_TOOLS:
                            seen_readonly_calls[dedup_key] = True
                        else:
                            # Mutating tool changed repository/PR state; invalidate read-only cache
                            seen_readonly_calls.clear()

                    remaining = self.max_tool_calls - tool_calls_count
                    if remaining in (3, 1):
                        result_str += (
                            f"\n\n[BUDGET NOTICE: Only {remaining} tool call(s) remaining in this stage. "
                            "Stop exploring and complete your final response.]"
                        )

                if self.provider == "ollama":
                    messages.append({
                        "role": "tool",
                        "content": result_str,
                    })
                else:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": tool_name,
                        "content": result_str,
                    })

            if not budget_exhausted:
                if turn_cached_count == len(tool_calls):
                    consecutive_cached_turns += 1
                else:
                    consecutive_cached_turns = 0

            if budget_exhausted or (consecutive_cached_turns >= 2 and not strict_circuit_breaker):
                if logger:
                    reason = (
                        f"Tool budget ({self.max_tool_calls}) reached"
                        if budget_exhausted
                        else "Repeated cached read-only tool loop detected"
                    )
                    logger(f"[*] {reason}; requesting final synthesis without tools...")
                messages.append({
                    "role": "user",
                    "content": "Stop calling tools and synthesize your final response now using the information already gathered.",
                })
                final_content, _, _ = self._chat_once(messages, tools=None)
                return final_content
