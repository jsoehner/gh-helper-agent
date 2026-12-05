# ADR-0003: Adopt jsi-depend-manager GitHub Action for Dependabot Governance

- **Status**: Accepted
- **Date**: 2026-12-05
- **Deciders**: Repository Maintainers

## Context

Previously, each repository maintained inline `.github/workflows/dependabot-auto-merge.yml` (and in some cases legacy `nightly-dependency-update.yml` / `dependency-update.yml` / `auto-manage-prs.yml`) workflows. Additionally, `.github/dependabot.yml` configurations using `multi-ecosystem-group` without a sibling `patterns` key fail GitHub Dependabot v2 schema validation.

## Decision

Standardize repository dependency governance on the SHA-pinned composite GitHub Action `jsoehner/jsi-depend-manager@a7e261255c8310474f45108fbbb9994c69b5626b` (`v1.1.0`) via `.github/workflows/dependabot-governance.yml`:

1. Validate `.github/dependabot.yml` on pull requests (`mode: validate`).
2. Run weekly severity-tiered Dependabot security alert checks (`mode: alert-gate`).
3. Enforce hardened, SHA-pinned Dependabot PR auto-merge for `minor`/`patch` updates with Critical/High major escalation and Medium manual-merge guidance (`mode: auto-merge`).
4. Remove superseded inline/legacy dependency workflows and remediate any `.github/dependabot.yml` schema errors.

## Consequences

- **Positive**: Eliminates workflow drift across repositories, enforces 40-character SHA pinning, catches Dependabot schema errors before merge, and surfaces severity-tiered security alert remediation.
- **Negative**: Requires keeping the pinned `jsoehner/jsi-depend-manager` commit SHA updated (handled automatically by Dependabot `github-actions` updates).
