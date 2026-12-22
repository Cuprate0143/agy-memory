#!/usr/bin/env bash
set -euo pipefail

# Install agy-memory plugin dependencies and configure local paths on macOS / Linux.
# Usage:
#   ./install.sh
#   ./install.sh --model-path BAAI/bge-small-zh-v1.5 --port 18765

PYTHON_BIN="${PYTHON_BIN:-python3}"
MODEL_PATH="BAAI/bge-m3"
PORT="18765"
SKIP_VENV="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) PYTHON_BIN="$2"; shift 2 ;;
    --model-path) MODEL_PATH="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --skip-venv) SKIP_VENV="1"; shift ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "[agy-memory] Plugin directory: ${PLUGIN_ROOT}"

if [[ "${SKIP_VENV}" == "0" ]]; then
  VENV_DIR="${PLUGIN_ROOT}/.venv"
  VENV_PYTHON="${VENV_DIR}/bin/python"
  if [[ ! -x "${VENV_PYTHON}" ]]; then
    echo "[agy-memory] Creating virtual environment at ${VENV_DIR} ..."
    "${PYTHON_BIN}" -m venv "${VENV_DIR}"
  fi
  echo "[agy-memory] Installing Python dependencies (chromadb, sentence-transformers)..."
  "${VENV_PYTHON}" -m pip install --upgrade pip
  "${VENV_PYTHON}" -m pip install -r "${PLUGIN_ROOT}/requirements.txt"
  TARGET_PYTHON="${VENV_PYTHON}"
else
  TARGET_PYTHON="$(command -v "${PYTHON_BIN}")"
fi

"${TARGET_PYTHON}" - "${PLUGIN_ROOT}" "${TARGET_PYTHON}" "${MODEL_PATH}" "${PORT}" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
py_bin = sys.argv[2]
model_path = sys.argv[3]
port = int(sys.argv[4])

mcp_cfg = {
    "mcpServers": {
        "agy-memory": {
            "command": py_bin,
            "args": [str(root / "memory_server" / "mcp_bridge.py")],
            "env": {
                "USER_MEMORY_MODEL_PATH": model_path,
                "USER_MEMORY_PORT": str(port),
            },
        }
    }
}
(root / "mcp_config.json").write_text(json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

hooks_cfg = {
    "agy-memory-scribe": {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": f'"{py_bin}" "./scribe/hook_stop.py"',
                "timeout": 10,
            }
        ],
    }
}
(root / "hooks.json").write_text(json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

scribe_path = root / "scribe" / "config.json"
if scribe_path.is_file():
    sc = json.loads(scribe_path.read_text(encoding="utf-8"))
    sc["memory_daemon_url"] = f"http://127.0.0.1:{port}"
    scribe_path.write_text(json.dumps(sc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

echo ""
echo "[agy-memory] Installation complete!"
echo "  - Interpreter : ${TARGET_PYTHON}"
echo "  - Model       : ${MODEL_PATH}"
echo "  - Daemon Port : ${PORT}"
echo "  - Memories Dir: ~/.gemini/config/agy-memory (or PLUGIN_DATA)"
echo ""
echo "Next steps:"
echo "  1. Ensure this folder is located at ~/.gemini/config/plugins/agy-memory"
echo "  2. Restart Antigravity (or refresh Plugins) and enable 'agy-memory'."
