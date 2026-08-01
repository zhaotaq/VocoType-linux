#!/usr/bin/env bash
# Read-only candidate release gate.
# It never installs, restarts IBus, enables Overlay, or changes user config.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PRODUCTION_HOME="${HOME:?HOME 未设置}"

if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
    PYTHON="$PROJECT_DIR/.venv/bin/python"
else
    PYTHON="$(command -v python3 || true)"
fi
if [ -z "$PYTHON" ] || [ ! -x "$PYTHON" ]; then
    echo "找不到可用 Python；请准备项目虚拟环境或指定 python3" >&2
    exit 2
fi

echo "[1/4] 在隔离 HOME 中运行全量测试（不会触碰生产输入法）"
"$SCRIPT_DIR/dev-guard.sh"

echo "[2/4] 构建两次 wheel 并在临时环境安装验收"
"$SCRIPT_DIR/dev-guard.sh" -- \
    "$PYTHON" "$SCRIPT_DIR/check-release-artifact.py" \
    --project-dir "$PROJECT_DIR" \
    --json

echo "[3/4] 在私有 D-Bus/IBus 中验收候选引擎（不开麦克风）"
"$SCRIPT_DIR/candidate-lab.sh" --smoke --yes --json --timeout-seconds 20

echo "[4/4] 生成只读升级与发布门禁报告"
REPORT="$(
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -m app.diagnostics upgrade-plan \
        --project-dir "$PROJECT_DIR" \
        --home "$PRODUCTION_HOME" \
        --python "$PYTHON" \
        --json
)"
printf '%s\n' "$REPORT"

if ! printf '%s\n' "$REPORT" | "$PYTHON" -c '
import json
import sys

data = json.load(sys.stdin)
gate = data.get("release_gate", {})
if not gate.get("ready", False):
    blocking = ", ".join(str(item) for item in gate.get("blocking", []))
    print(
        "发布门禁未通过：" + (blocking or "未知阻断项"),
        file=sys.stderr,
    )
    raise SystemExit(1)
print("发布门禁通过：仍需用户明确决定是否部署。")
'; then
    exit 1
fi
