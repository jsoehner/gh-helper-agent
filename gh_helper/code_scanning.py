"""
GitHub Code Scanning (SAST) defect analysis, CWE-aware remediation playbooks,
and alert management for gh-helper-agent.

Zero external dependencies (stdlib http.client + json).
"""

import http.client
import json
import re
import ssl

from .security import enforce_not_fork

# CWE-keyed remediation playbooks for common SAST/Code Scanning findings
CWE_PLAYBOOKS = {
    "CWE-78": {
        "category": "OS Command Injection (OWASP A03: Injection)",
        "why": "Untrusted input is passed into a shell or OS command string, allowing attackers to execute arbitrary commands.",
        "remediation": [
            "Pass command arguments as an explicit array/list (`subprocess.run([...], shell=False)` or `ProcessBuilder(List<String>)`) instead of invoking a shell.",
            "Validate or allowlist any dynamic arguments (e.g., branch names, filenames) with strict regexes before execution.",
            "Avoid `os.system`, `shell=True`, `Runtime.exec(String)`, or `bash -c` with interpolated variables.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-89": {
        "category": "SQL Injection (OWASP A03: Injection)",
        "why": "Dynamic string concatenation in SQL queries allows attackers to alter query logic, exfiltrate data, or modify database state.",
        "remediation": [
            "Replace string-concatenated/formatted SQL with parameterized queries / prepared statements (`?` or `:param` placeholders).",
            "For dynamic identifiers (table/column names, ORDER BY), enforce a strict static allowlist.",
            "Add a unit test verifying malicious SQL payloads are treated as literal values.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-79": {
        "category": "Cross-Site Scripting / XSS (OWASP A03: Injection)",
        "why": "Unescaped untrusted data is rendered into HTML/DOM, allowing arbitrary JavaScript execution in the user's browser.",
        "remediation": [
            "Use `textContent` instead of `innerHTML` when inserting dynamic text into the DOM.",
            "HTML-escape all dynamic values (`&`, `<`, `>`, `\"`, `'`) before HTML interpolation, and enforce a strict `Content-Security-Policy` header.",
            "Validate URLs placed in `href`/`src` to permit only `http:`, `https:`, or relative paths.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-22": {
        "category": "Path Traversal (OWASP A01: Broken Access Control)",
        "why": "User-controlled file paths containing `../` or symlinks can escape the intended base directory and read/overwrite arbitrary files.",
        "remediation": [
            "Canonicalize paths with `Path.resolve()` and verify containment with `candidate.relative_to(base_root)`.",
            "Reject absolute paths and validate filename components against an allowlist regex.",
            "Add a regression test attempting `../` traversal and symlink escape.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-918": {
        "category": "Server-Side Request Forgery / SSRF (OWASP A10: SSRF)",
        "why": "The server fetches a user-supplied URL without restricting schemes or destinations, enabling access to internal services or cloud metadata endpoints.",
        "remediation": [
            "Enforce `http://` or `https://` schemes only (block `file://`, `ftp://`, `gopher://`).",
            "Resolve hostnames and block link-local/cloud metadata IPs (`169.254.0.0/16`, `metadata.google.internal`) and unintended private ranges.",
            "Use an explicit host allowlist where possible and disable unsafe redirects.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-798": {
        "category": "Hardcoded Credentials / Secret Exposure (OWASP A07: Identification & Auth Failures)",
        "why": "Secrets committed in source code or configs can be extracted from git history or build artifacts and abused for unauthorized access.",
        "remediation": [
            "Immediately rotate/revoke the exposed credential at the issuing provider.",
            "Remove the hardcoded secret from source code and load it from environment variables or a secret manager.",
            "Ensure `.env` and key files are in `.gitignore` and scrub/audit git history if needed.",
        ],
        "strategy": "SECRET_ROTATION_REQUIRED",
    },
    "CWE-502": {
        "category": "Insecure Deserialization (OWASP A08: Software & Data Integrity Failures)",
        "why": "Deserializing untrusted binary/object streams (e.g., Python `pickle`, unsafe YAML `yaml.load`, Java `ObjectInputStream`) can lead to remote code execution.",
        "remediation": [
            "Replace unsafe deserializers with safe data formats (`json.loads`, `yaml.safe_load`).",
            "If object deserialization is unavoidable, enforce strict class allowlists and cryptographic integrity signatures.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-295": {
        "category": "Improper Certificate Validation (OWASP A02: Cryptographic Failures)",
        "why": "Disabling TLS certificate verification (`verify=False`, custom trusting TrustManagers) enables man-in-the-middle attacks.",
        "remediation": [
            "Use the platform default verified SSL/TLS context (`ssl.create_default_context()` / `verify=True`).",
            "Never disable hostname verification or accept self-signed certs in production code.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-327": {
        "category": "Weak or Broken Cryptographic Algorithm (OWASP A02: Cryptographic Failures)",
        "why": "Weak algorithms (MD5, SHA-1, DES, RC4, ECB mode) are vulnerable to collisions or key recovery.",
        "remediation": [
            "Use modern AEAD ciphers (AES-256-GCM / ChaCha20-Poly1305) and SHA-256/SHA-384/SHA-512 for integrity.",
            "Use Argon2id, scrypt, or PBKDF2-HMAC-SHA256 for password hashing and `secrets` / `SecureRandom` for tokens.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-611": {
        "category": "XML External Entity / XXE (OWASP A05: Security Misconfiguration)",
        "why": "XML parsers with external entity resolution enabled can disclose local files or perform SSRF.",
        "remediation": [
            "Disable DTDs and external entity resolution in the XML parser (or use `defusedxml` in Python).",
            "Prefer JSON over XML where feasible.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-352": {
        "category": "Cross-Site Request Forgery / CSRF (OWASP A01: Broken Access Control)",
        "why": "State-changing endpoints accept cross-origin requests without CSRF tokens or SameSite/Origin validation.",
        "remediation": [
            "Enforce CSRF tokens or strict `Origin`/`Referer` checks and `SameSite=Lax`/`Strict` cookies.",
            "Avoid wildcard `Access-Control-Allow-Origin: *` on authenticated endpoints.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-601": {
        "category": "Open Redirect (OWASP A01: Broken Access Control)",
        "why": "Redirecting to an unvalidated user-supplied URL enables phishing and credential theft.",
        "remediation": [
            "Restrict redirect targets to relative paths or an explicit allowlist of trusted hosts.",
            "Reject protocol-relative URLs (`//evil.com`) and non-HTTP(S) schemes.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
    "CWE-829": {
        "category": "Supply Chain / Untrusted Control Sphere (OWASP A08: Integrity Failures)",
        "why": "Automated dependency updates without a cooldown window or immutable pinning risk pulling freshly compromised packages.",
        "remediation": [
            "Add a `cooldown: { default-days: 7 }` block to each ecosystem entry in `.github/dependabot.yml` (or call `add_dependabot_cooldown`).",
            "Pin third-party GitHub Actions to immutable 40-character commit SHAs and verify integrity hashes/checksums.",
        ],
        "strategy": "AUTOMATED_LLM_FIX",
    },
}

_KEYWORD_TO_CWE = [
    ("command-injection", "CWE-78"),
    ("subprocess", "CWE-78"),
    ("process-builder", "CWE-78"),
    ("sql-injection", "CWE-89"),
    ("sqli", "CWE-89"),
    ("xss", "CWE-79"),
    ("innerhtml", "CWE-79"),
    ("path-traversal", "CWE-22"),
    ("tarfile", "CWE-22"),
    ("ssrf", "CWE-918"),
    ("urllib", "CWE-918"),
    ("secret", "CWE-798"),
    ("hardcoded", "CWE-798"),
    ("password", "CWE-798"),
    ("pickle", "CWE-502"),
    ("deserial", "CWE-502"),
    ("yaml.load", "CWE-502"),
    ("ssl", "CWE-295"),
    ("tls", "CWE-295"),
    ("certificate", "CWE-295"),
    ("md5", "CWE-327"),
    ("sha1", "CWE-327"),
    ("weak-hash", "CWE-327"),
    ("xxe", "CWE-611"),
    ("csrf", "CWE-352"),
    ("cors", "CWE-352"),
    ("redirect", "CWE-601"),
]


def extract_cwe_ids(rule):
    """Extract normalized CWE IDs (e.g. ['CWE-78']) from GitHub code scanning rule tags/metadata."""
    cwes = []
    if not isinstance(rule, dict):
        return cwes
    for tag in rule.get("tags") or []:
        m = re.search(r"cwe-0*(\d+)", str(tag), re.IGNORECASE)
        if m:
            cwe = f"CWE-{int(m.group(1))}"
            if cwe not in cwes:
                cwes.append(cwe)
    # Fallback keyword inference from rule id/description
    if not cwes:
        haystack = " ".join([
            str(rule.get("id") or ""),
            str(rule.get("name") or ""),
            str(rule.get("description") or ""),
        ]).lower()
        for kw, cwe in _KEYWORD_TO_CWE:
            if kw in haystack and cwe not in cwes:
                cwes.append(cwe)
                break
    return cwes


def explain_code_scanning_alert(alert):
    """
    Transform a raw GitHub Code Scanning alert JSON object into a structured,
    human-readable analysis and actionable remediation plan.
    """
    number = alert.get("number")
    state = alert.get("state", "open")
    html_url = alert.get("html_url", "")
    rule = alert.get("rule") or {}
    tool = alert.get("tool") or {}
    instance = alert.get("most_recent_instance") or {}
    location = instance.get("location") or {}

    rule_id = rule.get("id") or rule.get("name") or "unknown-rule"
    rule_desc = rule.get("description") or rule.get("full_description") or "No rule description available."
    rule_help = rule.get("help") or ""
    severity = (
        rule.get("security_severity_level")
        or rule.get("severity")
        or "medium"
    ).lower()
    tool_name = tool.get("name") or "code-scanning"

    file_path = location.get("path") or ""
    start_line = location.get("start_line")
    end_line = location.get("end_line") or start_line
    message = (instance.get("message") or {}).get("text") or rule_desc
    ref = instance.get("ref") or ""

    cwes = extract_cwe_ids(rule)
    primary_cwe = cwes[0] if cwes else None
    playbook = CWE_PLAYBOOKS.get(primary_cwe)

    if playbook:
        category = playbook["category"]
        explanation = playbook["why"]
        remediation_steps = list(playbook["remediation"])
        strategy = playbook["strategy"]
    else:
        category = f"Static Analysis Security Finding ({tool_name})"
        explanation = rule_desc
        remediation_steps = [
            f"Inspect `{file_path}:{start_line}` and trace how external/untrusted data reaches this sink.",
            "Apply input validation, safe APIs, or least-privilege configuration as recommended by the scanner rule.",
            "Add a unit test covering the security edge case and re-run static analysis to verify closure.",
        ]
        strategy = "AUTOMATED_LLM_FIX" if file_path else "MANUAL_SECURITY_REVIEW"

    loc_str = f"{file_path}:{start_line}" if file_path and start_line else (file_path or "unknown location")

    return {
        "number": number,
        "state": state,
        "severity": severity,
        "tool": tool_name,
        "rule_id": rule_id,
        "description": rule_desc,
        "rule_help": rule_help[:2000] if rule_help else "",
        "message": message,
        "cwes": cwes,
        "primary_cwe": primary_cwe,
        "category": category,
        "explanation": explanation,
        "remediation_steps": remediation_steps,
        "strategy": strategy,
        "path": file_path,
        "start_line": start_line,
        "end_line": end_line,
        "location": loc_str,
        "ref": ref,
        "html_url": html_url,
    }


def _github_api_request(endpoint, token=None, method="GET", data=None, timeout=30):
    if not endpoint.startswith("/"):
        endpoint = f"/{endpoint}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gh-helper-agent",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")

    conn = None
    try:
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection("api.github.com", timeout=timeout, context=context)  # nosemgrep: httpsconnection-detected, python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
        conn.request(method, endpoint, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status == 204:
            return True, resp.status
        parsed = json.loads(raw) if raw.strip() else {}
        return parsed, resp.status
    finally:
        if conn:
            conn.close()


def fetch_code_scanning_alerts(owner, repo, token=None, state="open", severity=None, tool_name=None):
    """Fetch open code-scanning alerts for a repo with pagination. Gracefully returns [] if disabled."""
    results = []
    page = 1
    while True:
        qs = f"state={state}&per_page=100&page={page}"
        if severity:
            qs += f"&severity={severity}"
        if tool_name:
            qs += f"&tool_name={tool_name}"
        data, status = _github_api_request(f"/repos/{owner}/{repo}/code-scanning/alerts?{qs}", token=token)
        if not (200 <= status < 300) or not isinstance(data, list):
            break
        results.extend(data)
        if len(data) < 100:
            break
        page += 1
    return results


def get_code_scanning_alert_detail(owner, repo, alert_number, token=None):
    """Fetch a single code-scanning alert with full rule help and explain it."""
    data, status = _github_api_request(
        f"/repos/{owner}/{repo}/code-scanning/alerts/{int(alert_number)}", token=token
    )
    if not (200 <= status < 300) or not isinstance(data, dict):
        return None
    return explain_code_scanning_alert(data)


def assess_code_scanning_alerts(owner, repo, token=None, severity=None, tool_name=None, verbose=False):
    """Fetch and explain all open code-scanning alerts for a repository."""
    raw_alerts = fetch_code_scanning_alerts(
        owner, repo, token=token, state="open", severity=severity, tool_name=tool_name
    )
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "warning": 0, "note": 0, "error": 0}
    assessed = []
    for raw in raw_alerts:
        info = explain_code_scanning_alert(raw)
        assessed.append(info)
        sev = info["severity"]
        counts[sev] = counts.get(sev, 0) + 1

    if verbose and assessed:
        print(f"\n    [🔍] Code Scanning Security Defects for {owner}/{repo} ({len(assessed)} open):")
        print("        " + "-" * 72)
        for idx, a in enumerate(assessed, 1):
            cwe_tag = f" [{', '.join(a['cwes'])}]" if a["cwes"] else ""
            print(f"        [{idx}] Alert #{a['number']} [{a['severity'].upper()}]{cwe_tag} {a['rule_id']} ({a['tool']})")
            print(f"            Location: {a['location']}")
            print(f"            Category: {a['category']}")
            print(f"            Message : {a['message']}")
            print(f"            Why     : {a['explanation']}")
            print(f"            Strategy: {a['strategy']}")
            print("            Remediation Steps:")
            for step in a["remediation_steps"]:
                print(f"              - {step}")
            print()

    return {
        "total": len(assessed),
        "critical": counts.get("critical", 0) + counts.get("error", 0),
        "high": counts.get("high", 0),
        "medium": counts.get("medium", 0) + counts.get("warning", 0),
        "low": counts.get("low", 0) + counts.get("note", 0),
        "alerts": assessed,
    }


def dismiss_code_scanning_alert(owner, repo, alert_number, reason="false positive", comment="", token=None, dry_run=False):
    """Dismiss a code-scanning alert via GitHub REST API (blocked on forked repos)."""
    valid_reasons = ("false positive", "won't fix", "used in tests")
    if reason not in valid_reasons:
        raise ValueError(f"Invalid dismissal reason '{reason}'. Must be one of {valid_reasons}.")

    repo_meta, status = _github_api_request(f"/repos/{owner}/{repo}", token=token)
    if 200 <= status < 300 and isinstance(repo_meta, dict):
        enforce_not_fork(repo_meta, f"{owner}/{repo}", action="dismiss code scanning alert in")

    if dry_run:
        return True
    _, patch_status = _github_api_request(
        f"/repos/{owner}/{repo}/code-scanning/alerts/{int(alert_number)}",
        token=token,
        method="PATCH",
        data={"state": "dismissed", "dismissed_reason": reason, "dismissed_comment": comment},
    )
    return 200 <= patch_status < 300
