"""
Security guardrails, validation helpers, and fork protection for gh-helper-agent.

Enforces:
- Hard fork guardrail (no direct code/PR/branch mutations on forked repositories;
  forks may only be synced from upstream).
- Strict repository, branch, and path validation (path traversal & symlink protection).
- SSRF validation for LLM base URLs.
- Secret redaction for logs and error messages.
- Defense-in-depth HTTP security headers.
"""

import ipaddress
import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse


class ForkGuardrailError(PermissionError):
    """Raised when a mutating operation is attempted on a forked repository."""


class SecurityValidationError(ValueError):
    """Raised when an input fails security validation."""


_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
    "Cache-Control": "no-store",
}


def validate_repo_slug(repository):
    """Validate 'owner/repo' format and return (owner, repo)."""
    if not repository or not isinstance(repository, str) or "/" not in repository:
        raise SecurityValidationError("Invalid repository format. Expected 'owner/repo'.")
    parts = repository.strip().split("/")
    if len(parts) != 2:
        raise SecurityValidationError("Invalid repository format. Expected 'owner/repo'.")
    owner, repo = parts
    if not _SAFE_NAME_RE.match(owner) or not _SAFE_NAME_RE.match(repo):
        raise SecurityValidationError(f"Unsafe characters in repository slug: {repository}")
    if owner in (".", "..") or repo in (".", ".."):
        raise SecurityValidationError(f"Invalid repository slug: {repository}")
    return owner, repo


def validate_branch_name(branch_name):
    """Validate and sanitize a git branch name (strips leading 'origin/')."""
    if not branch_name or not isinstance(branch_name, str):
        raise SecurityValidationError("Branch name is required.")
    clean = branch_name.strip()
    if clean.startswith("origin/"):
        clean = clean[len("origin/"):]
    if (
        not clean
        or clean.startswith("-")
        or ".." in clean
        or clean.startswith("/")
        or clean.endswith("/")
        or not _SAFE_BRANCH_RE.match(clean)
    ):
        raise SecurityValidationError(f"Unsafe branch name: {branch_name}")
    return clean


def validate_llm_base_url(base_url):
    """
    Validate an LLM base URL against SSRF to cloud metadata endpoints and
    disallowed schemes. Localhost/private Ollama hosts are permitted intentionally,
    while link-local cloud metadata endpoints (169.254.x.x) and non-HTTP(S)
    schemes are blocked.
    """
    if not base_url or not isinstance(base_url, str):
        raise SecurityValidationError("LLM base URL is required.")
    parsed = urlparse(base_url.strip())
    if parsed.scheme not in ("http", "https"):
        raise SecurityValidationError(f"Unsupported URL scheme: {parsed.scheme}")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise SecurityValidationError("LLM base URL must include a hostname.")
    if hostname in _BLOCKED_METADATA_HOSTS:
        raise SecurityValidationError(f"Blocked metadata host in LLM URL: {hostname}")

    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_link_local:
            raise SecurityValidationError(f"Blocked link-local IP in LLM URL: {hostname}")
    except ValueError:
        # Hostname is a domain name; check DNS resolution if resolvable
        try:
            for info in socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80)):
                addr = info[4][0]
                ip = ipaddress.ip_address(addr)
                if ip.is_link_local:
                    raise SecurityValidationError(f"Hostname resolves to blocked link-local IP: {hostname}")
        except socket.gaierror:
            # Allow unresolved hostnames (e.g., offline tests or Docker service names)
            pass

    return base_url.strip().rstrip("/")


def resolve_safe_path(repo_root, relative_path):
    """
    Resolve relative_path inside repo_root while preventing path traversal
    and symlink escapes outside repo_root.
    """
    root = Path(repo_root).resolve()
    if relative_path is None or relative_path == "null":
        relative_path = ""
    rel = str(relative_path).strip()
    if os.path.isabs(rel):
        raise SecurityValidationError("Absolute paths are not permitted.")
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise SecurityValidationError(
            f"Access denied (path traversal or symlink escape prevented): {relative_path}"
        ) from exc
    return candidate


def redact_secrets(text, extra_secrets=None):
    """Redact GitHub tokens, API keys, and credentials from log/error text."""
    if not text:
        return text
    redacted = str(text)
    secrets_to_mask = set()
    for env_key in (
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "SPRING_AI_OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "LLM_API_KEY",
    ):
        val = os.environ.get(env_key)
        if val and len(val) >= 6:
            secrets_to_mask.add(val)
    if extra_secrets:
        for s in extra_secrets:
            if s and len(s) >= 6:
                secrets_to_mask.add(s)

    for secret in secrets_to_mask:
        redacted = redacted.replace(secret, "[REDACTED]")

    # Mask common GitHub token prefixes & embedded HTTPS credentials
    redacted = re.sub(r"gh[pousr]_[A-Za-z0-9_]{10,}", "[REDACTED_GH_TOKEN]", redacted)
    redacted = re.sub(r"github_pat_[A-Za-z0-9_]{10,}", "[REDACTED_GH_PAT]", redacted)
    redacted = re.sub(r"sk-[A-Za-z0-9_-]{16,}", "[REDACTED_API_KEY]", redacted)
    redacted = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[REDACTED_GEMINI_KEY]", redacted)
    redacted = re.sub(r"(https?://)[^/@\s]+@", r"\1[REDACTED]@", redacted)
    return redacted


def enforce_not_fork(repo_metadata, repository_slug, action="modify"):
    """
    Hard guardrail enforcing okf:forked_repository_governance_and_upstream_sync_policy.
    Raises ForkGuardrailError if repo_metadata indicates the repository is a fork.
    """
    if isinstance(repo_metadata, dict) and repo_metadata.get("fork") is True:
        parent = (repo_metadata.get("parent") or {}).get("full_name", "upstream")
        raise ForkGuardrailError(
            f"FORK GUARDRAIL BLOCKED: Refusing to {action} forked repository "
            f"'{repository_slug}' (fork of '{parent}'). "
            f"Forked repositories may only be updated from upstream via --sync-forks / /api/sync-forks."
        )
