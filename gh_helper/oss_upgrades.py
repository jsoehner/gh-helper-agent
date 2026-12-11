"""
Universal OSS Dependency & Upgrade Analyzer for gh-helper-agent.

Inspects open dependency upgrade PRs, Dependabot alerts, and repository manifests
across ecosystems (Python, JavaScript/TypeScript, Maven, Gradle, Go, Rust, Docker,
GitHub Actions) to classify semver jumps, assess breaking-change risk, and provide
actionable upgrade & migration guidance.

Zero external dependencies (stdlib only).
"""

import http.client
import json
import re
import ssl

# Known high-impact ecosystem/framework major migration notes
FRAMEWORK_MIGRATION_NOTES = {
    "spring-boot": "Check Spring Boot migration guide: verify Jakarta EE namespace, Spring Security 6/7 lambda DSL, Jackson 3 alignment, and Netty/Tomcat BOM compatibility.",
    "spring-security": "Verify SecurityFilterChain bean syntax, deprecated antMatchers -> requestMatchers, and CSRF/CORS defaults.",
    "jackson": "Jackson 3 changes package namespace (tools.jackson) and default mapper immutability; verify transitive Spring/Camel starter alignment.",
    "react": "React major upgrades may change lifecycle/ref handling, TypeScript @types/react signatures, and concurrent rendering behavior.",
    "next": "Next.js major upgrades can change App Router caching defaults, async request APIs (params/cookies/headers), and Node.js minimum version.",
    "typescript": "Review strictness and lib.dom type changes; run `tsc --noEmit` across the full workspace.",
    "actions/": "Verify GitHub Actions Node 24 runtime compatibility, updated action inputs, and preserve immutable 40-character commit SHA pinning.",
    "pydantic": "Pydantic v1 -> v2 changes model validators (@field_validator), ConfigDict, and .model_dump()/.model_validate() APIs.",
    "sqlalchemy": "SQLAlchemy 2.0 removes legacy Query patterns and requires explicit text() and future-style select() execution.",
    "netty": "Align Netty BOM with Spring Boot / Reactor Netty / Lettuce versions to avoid NoClassDefFoundError on EventLoopGroup classes.",
    "urllib3": "Verify OpenSSL/TLS version compatibility and removed deprecated Retry/HTTPResponse parameters.",
    "lodash": "Audit prototype-pollution fixes and removed deprecated aliases.",
}

ECOSYSTEM_VERIFICATION_COMMANDS = {
    "npm": "npm ci && npm test && npm audit",
    "pip": "python3 -m unittest discover -s . -p 'test_*.py'",
    "maven": "mvn clean test-compile test",
    "gradle": "./gradlew clean testClasses test",
    "gomod": "go mod tidy && go test ./...",
    "cargo": "cargo test",
    "docker": "docker build --no-cache . && trivy image --severity CRITICAL,HIGH <image>",
    "github-actions": "Validate workflow YAML syntax and pin updated action tags to full 40-char commit SHAs.",
}

_BUMP_TITLE_RE = re.compile(
    r"(?:bump|update|upgrade)\s+(?:the\s+\S+\s+group\s+with\s+\d+\s+updates|(?P<pkg>[^\s:]+))\s+from\s+v?(?P<from>[^\s]+)\s+to\s+v?(?P<to>[^\s]+)",
    re.IGNORECASE,
)


def parse_semver(version_str):
    """Parse a version string into (major, minor, patch, prerelease) or None."""
    if not version_str:
        return None
    m = re.search(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([A-Za-z0-9._-]+))?", str(version_str).strip())
    if not m:
        return None
    return (
        int(m.group(1)),
        int(m.group(2) or 0),
        int(m.group(3) or 0),
        m.group(4) or "",
    )


def classify_semver_change(from_version, to_version):
    """Classify an upgrade between two versions as PATCH, MINOR, MAJOR, PRERELEASE, or UNKNOWN."""
    if not to_version or to_version == "None Available":
        return "UNKNOWN"
    v_to = parse_semver(to_version)
    v_from = parse_semver(from_version) if from_version else None
    if v_to and v_to[3]:
        return "PRERELEASE"
    if not v_from or not v_to:
        return "UNKNOWN"
    if v_to[0] > v_from[0]:
        return "MAJOR"
    if v_to[1] > v_from[1]:
        return "MINOR"
    if v_to[2] > v_from[2]:
        return "PATCH"
    if v_to == v_from:
        return "NO_CHANGE"
    return "DOWNGRADE"


def infer_ecosystem_from_pr(pr):
    """Infer package ecosystem from PR branch, title, or labels."""
    branch = (pr.get("head") or {}).get("ref", "").lower()
    title = (pr.get("title") or "").lower()
    labels = " ".join(str(l.get("name", "")).lower() for l in (pr.get("labels") or []))
    text = f"{branch} {title} {labels}"

    if "github_actions" in text or "github-actions" in text or "actions/" in text:
        return "github-actions"
    if "docker" in text or "dockerfile" in text:
        return "docker"
    if "npm" in text or "javascript" in text or "yarn" in text or "pnpm" in text:
        return "npm"
    if "pip" in text or "python" in text or "poetry" in text or "uv" in text:
        return "pip"
    if "gradle" in text:
        return "gradle"
    if "maven" in text or "java" in text:
        return "maven"
    if "gomod" in text or "go_modules" in text or "golang" in text:
        return "gomod"
    if "cargo" in text or "rust" in text:
        return "cargo"
    return "unknown"


def _framework_notes_for(package_name):
    pkg_lower = (package_name or "").lower()
    notes = []
    for key, note in FRAMEWORK_MIGRATION_NOTES.items():
        if key in pkg_lower:
            notes.append(note)
    return notes


def analyze_oss_upgrade(package_name, from_version, to_version, ecosystem="unknown", source="pr", reference="", security_advisory=None):
    """
    Analyze any OSS dependency upgrade and return a structured impact & migration assessment.
    """
    change_type = classify_semver_change(from_version, to_version)
    eco = (ecosystem or "unknown").lower()

    if change_type == "MAJOR":
        risk = "HIGH"
        breaking_likelihood = "High — Major semver bump may remove deprecated APIs or alter runtime defaults."
    elif change_type == "PRERELEASE":
        risk = "HIGH"
        breaking_likelihood = "High — Pre-release/milestone build may introduce unstable APIs."
    elif change_type == "MINOR":
        risk = "MEDIUM"
        breaking_likelihood = "Low-to-Medium — Backward-compatible features expected, but verify transitive behavior."
    elif change_type == "PATCH":
        risk = "LOW"
        breaking_likelihood = "Very Low — Bugfix or security patch; generally safe to auto-merge if CI passes."
    else:
        risk = "MEDIUM"
        breaking_likelihood = "Unknown — Review changelog and diff before merging."

    motivation = "SECURITY" if security_advisory else "MAINTENANCE"
    framework_notes = _framework_notes_for(package_name)
    verify_cmd = ECOSYSTEM_VERIFICATION_COMMANDS.get(eco, "Run full build and unit test suite before merging.")

    checklist = []
    if security_advisory:
        checklist.append(f"Confirm fix addresses security advisory ({security_advisory}).")
    if change_type == "MAJOR":
        checklist.append(f"Read `{package_name}` release notes/migration guide for {from_version or '?'} -> {to_version}.")
        checklist.append("Search codebase for deprecated/removed APIs and update call sites.")
    elif change_type == "MINOR":
        checklist.append("Verify CI checks pass and scan release notes for deprecation warnings.")
    else:
        checklist.append("Verify CI checks pass; safe candidate for squash auto-merge on non-fork repos.")
    if eco == "github-actions":
        checklist.append("Ensure action reference remains pinned to an immutable 40-character commit SHA.")
    checklist.append(f"Verification command: `{verify_cmd}`")

    return {
        "package_name": package_name,
        "ecosystem": eco,
        "from_version": from_version or "unknown",
        "to_version": to_version or "unknown",
        "change_type": change_type,
        "risk": risk,
        "motivation": motivation,
        "breaking_likelihood": breaking_likelihood,
        "framework_notes": framework_notes,
        "checklist": checklist,
        "verification_command": verify_cmd,
        "source": source,
        "reference": reference,
    }


def _github_get(endpoint, token=None, timeout=15):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gh-helper-agent",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn = None
    try:
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection("api.github.com", timeout=timeout, context=context)  # nosemgrep: httpsconnection-detected, python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
        conn.request("GET", endpoint, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return (json.loads(raw) if raw.strip() else {}), resp.status
    finally:
        if conn:
            conn.close()


def detect_repo_ecosystems(owner, repo, token=None):
    """Detect OSS ecosystems present in a repository root via GitHub Contents API."""
    data, status = _github_get(f"/repos/{owner}/{repo}/contents", token=token)
    if not (200 <= status < 300) or not isinstance(data, list):
        return []
    names = {item.get("name", "") for item in data if isinstance(item, dict)}
    ecosystems = []
    if "package.json" in names:
        ecosystems.append("npm")
    if "requirements.txt" in names or "pyproject.toml" in names or "setup.py" in names:
        ecosystems.append("pip")
    if "pom.xml" in names:
        ecosystems.append("maven")
    if "build.gradle" in names or "build.gradle.kts" in names:
        ecosystems.append("gradle")
    if "go.mod" in names:
        ecosystems.append("gomod")
    if "Cargo.toml" in names:
        ecosystems.append("cargo")
    if "Dockerfile" in names:
        ecosystems.append("docker")
    if ".github" in names:
        ecosystems.append("github-actions")
    return ecosystems


def assess_repo_oss_upgrades(owner, repo, token=None, open_prs=None, dependabot_alerts=None, verbose=False):
    """
    Aggregate and explain all OSS upgrades for a repository from:
    1. Open dependency PRs (Dependabot / Renovate / bump PRs)
    2. Open Dependabot security alerts
    3. Detected repository ecosystems
    """
    ecosystems = detect_repo_ecosystems(owner, repo, token=token)

    if open_prs is None:
        pr_data, st = _github_get(f"/repos/{owner}/{repo}/pulls?state=open&per_page=100", token=token)
        open_prs = pr_data if (200 <= st < 300 and isinstance(pr_data, list)) else []

    if dependabot_alerts is None:
        al_data, st = _github_get(f"/repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100", token=token)
        dependabot_alerts = al_data if (200 <= st < 300 and isinstance(al_data, list)) else []

    upgrades = []
    seen_pkgs = set()

    # 1. Analyze open dependency PRs
    for pr in open_prs:
        title = pr.get("title") or ""
        author = ((pr.get("user") or {}).get("login") or "").lower()
        m = _BUMP_TITLE_RE.search(title)
        if m or "dependabot" in author or "renovate" in author:
            pkg = (m.group("pkg") if m and m.group("pkg") else title[:60])
            v_from = m.group("from") if m else None
            v_to = m.group("to") if m else None
            eco = infer_ecosystem_from_pr(pr)
            upgrades.append(
                analyze_oss_upgrade(
                    package_name=pkg,
                    from_version=v_from,
                    to_version=v_to,
                    ecosystem=eco,
                    source="pr",
                    reference=f"PR #{pr.get('number')}: {title}",
                )
            )
            seen_pkgs.add(pkg.lower())

    # 2. Analyze open Dependabot security alerts without already-listed PRs
    for alert in dependabot_alerts:
        dep = alert.get("dependency") or {}
        pkg = (dep.get("package") or {}).get("name", "unknown")
        eco = (dep.get("package") or {}).get("ecosystem", "unknown")
        vuln = alert.get("security_vulnerability") or {}
        adv = alert.get("security_advisory") or {}
        v_range = vuln.get("vulnerable_version_range") or ""
        patched = (vuln.get("first_patched_version") or {}).get("identifier")
        advisory_id = adv.get("cve_id") or adv.get("ghsa_id") or "security-advisory"
        if pkg.lower() in seen_pkgs:
            continue
        upgrades.append(
            analyze_oss_upgrade(
                package_name=pkg,
                from_version=v_range,
                to_version=patched,
                ecosystem=eco,
                source="dependabot-alert",
                reference=f"Alert #{alert.get('number')} ({advisory_id})",
                security_advisory=advisory_id,
            )
        )

    counts = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for u in upgrades:
        counts[u["risk"]] = counts.get(u["risk"], 0) + 1

    if verbose and upgrades:
        print(f"\n    [📦] OSS Upgrade Analysis for {owner}/{repo} (Ecosystems: {', '.join(ecosystems) or 'none detected'}):")
        print(f"        Total Upgrades: {len(upgrades)} | High Risk: {counts['HIGH']}, Medium: {counts['MEDIUM']}, Low: {counts['LOW']}")
        print("        " + "-" * 72)
        for idx, u in enumerate(upgrades, 1):
            print(f"        [{idx}] {u['package_name']} ({u['ecosystem']}): {u['from_version']} -> {u['to_version']} [{u['change_type']} | Risk: {u['risk']} | {u['motivation']}]")
            print(f"            Source: {u['reference']}")
            print(f"            Impact: {u['breaking_likelihood']}")
            for note in u["framework_notes"]:
                print(f"            Framework Note: {note}")
            for step in u["checklist"]:
                print(f"              - {step}")
            print()

    return {
        "ecosystems": ecosystems,
        "total": len(upgrades),
        "high_risk": counts["HIGH"],
        "medium_risk": counts["MEDIUM"],
        "low_risk": counts["LOW"],
        "upgrades": upgrades,
    }
