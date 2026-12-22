"""Antigravity Stop Hook 入口脚本（毫秒级非阻塞派发）。

从 stdin 读取 Antigravity Stop Hook 的 JSON 载荷：
- 检测到 AGY_MEMORY_SCRIBE_INTERNAL=1 时立即短路退出，防止 Scribe 调用 agy CLI 时触发递归死循环；
- 仅在正常结束（terminationReason == "NO_TOOL_CALL"）时触发；
- 以脱离后台进程方式启动 scribe_worker.py，不等待其完成；
- 始终在几十毫秒内输出 {} 并退出 0，绝不阻塞主对话流程。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
WORKER_PATH = SCRIPT_DIR / "scribe_worker.py"
CONFIG_PATH = SCRIPT_DIR / "config.json"
RECURSION_GUARD_ENV = "AGY_MEMORY_SCRIBE_INTERNAL"


def main() -> int:
    # 防止 Scribe 内部调用 agy CLI 时再次触发本 Stop Hook 造成递归
    if os.environ.get(RECURSION_GUARD_ENV, "").strip() == "1":
        print("{}")
        return 0

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    try:
        reason = str(payload.get("terminationReason") or "")
        conv_id = str(payload.get("conversationId") or "").strip()
        transcript_path = str(payload.get("transcriptPath") or "").strip()
        workspaces = payload.get("workspacePaths") or []
        workspace = str(workspaces[0]) if isinstance(workspaces, list) and workspaces else ""

        if reason == "NO_TOOL_CALL" and conv_id and transcript_path and WORKER_PATH.is_file():
            cmd = [
                sys.executable,
                str(WORKER_PATH),
                "--config",
                str(CONFIG_PATH),
                "process",
                "--conversation-id",
                conv_id,
                "--transcript",
                transcript_path,
                "--workspace",
                workspace,
                "--notify-ts",
                f"{time.time():.6f}",
            ]
            kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
                "env": os.environ.copy(),
            }
            if os.name == "nt":
                detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                kwargs["creationflags"] = detached | no_window | new_group
            else:
                kwargs["start_new_session"] = True

            subprocess.Popen(cmd, **kwargs)
    except Exception:
        # Hook 必须 fail-open，绝不因异常影响 Antigravity
        pass

    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
