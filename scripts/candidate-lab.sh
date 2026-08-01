#!/usr/bin/env bash
# Launch the disposable candidate IBus lab behind the production guard.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
PYTHON="$PROJECT_DIR/.venv/bin/python"

if [ ! -x "$PYTHON" ]; then
    echo "候选实验室需要项目虚拟环境：$PYTHON" >&2
    exit 2
fi

if [ -n "${VOCOTYPE_PRODUCTION_HOME:-}" ]; then
    exec "$PYTHON" -m app.candidate_lab "$@"
fi

exec "$SCRIPT_DIR/dev-guard.sh" \
    "$PYTHON" -m app.candidate_lab "$@"
