# Multi-stage Dockerfile for gh-helper-agent
# Minimal, secure, zero-pip-dependency container powered by Chainguard Python base images
#
# Targets:
#   default (minimal) : Zero-CVE distroless Chainguard Python for CLI/API maintenance (--all, --check-alerts, --sync-forks)
#   serve             : Full git-enabled runtime for --serve Web UI, --resolve, --resolve-batch, --migrate-branch

FROM cgr.dev/chainguard/python:latest-dev AS builder

WORKDIR /app

# Copy repository source files
COPY github_helper_agent.py .
COPY gh_helper/ ./gh_helper/
COPY static/ ./static/
COPY test_github_helper_agent.py .
COPY tests/ ./tests/
COPY README.md .

# Run full unit test suite during container build phase
RUN python -m unittest discover -s . -p "test_*.py"

# Full runtime target with git for in-container autonomous resolution (--serve / --resolve / --migrate-branch)
FROM python:3.12-alpine AS serve

RUN apk add --no-cache git ca-certificates \
    && adduser -D -u 65532 nonroot \
    && mkdir -p /app/data /app/build/cloned-repos \
    && chown -R nonroot:nonroot /app

WORKDIR /app
COPY --from=builder --chown=nonroot:nonroot /app /app

USER nonroot
ENV PYTHONUNBUFFERED=1
ENV GH_HELPER_HOST=0.0.0.0
ENV PORT=8080

EXPOSE 8080

ENTRYPOINT ["python", "/app/github_helper_agent.py"]
CMD ["--serve", "--host", "0.0.0.0", "--port", "8080"]

# Final minimal & secure runtime image (distroless nonroot, default target)
FROM cgr.dev/chainguard/python:latest AS minimal

WORKDIR /app

# Copy built app from builder stage
COPY --from=builder --chown=nonroot:nonroot /app /app

# Set nonroot execution context & environment flags
USER nonroot
ENV PYTHONUNBUFFERED=1
ENV GH_HELPER_HOST=0.0.0.0
ENV PORT=8080

EXPOSE 8080

ENTRYPOINT ["python", "/app/github_helper_agent.py"]
CMD ["--all"]
