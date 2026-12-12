#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-serve}"
shift || true

mkdir -p ./build/cloned-repos ./data

case "$MODE" in
  serve)
    echo "[*] Building and starting gh-helper-agent Web UI (no Redis required)..."
    docker compose up --build -d
    echo "[+] Web UI available at: http://127.0.0.1:${PORT:-8080}"
    ;;
  cli)
    echo "[*] Running gh-helper-agent in CLI mode..."
    docker compose run --rm --no-deps gh-helper-agent "$@"
    ;;
  ghcr)
    IMAGE="ghcr.io/jsoehner/gh-helper-agent:latest"
    echo "[*] Pulling and running minimal GHCR image: $IMAGE"
    docker pull "$IMAGE"
    docker run --rm --env-file .env "$IMAGE" "${@:---all}"
    ;;
  stop)
    docker compose down
    ;;
  *)
    echo "Usage: ./run.sh [serve | cli <args...> | ghcr <args...> | stop]"
    echo "  serve       - Build git-enabled container and start Web UI on :8080"
    echo "  cli <args>  - Run any CLI command inside the git-enabled container (e.g. ./run.sh cli --check-alerts)"
    echo "  ghcr <args> - Pull and run the minimal distroless GHCR image"
    echo "  stop        - Stop the running Web UI container"
    exit 1
    ;;
esac
