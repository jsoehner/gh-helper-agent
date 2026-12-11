# Multi-stage Dockerfile for gh-helper-agent
# Minimal, secure, zero-pip-dependency container powered by Chainguard Python base images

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

# Final minimal & secure runtime image (distroless nonroot)
FROM cgr.dev/chainguard/python:latest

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
