#!/usr/bin/env python3
"""Zero-dependency MCP stdio bridge for agy-memory (Antigravity Long-Term Memory).

- Speaks JSON-RPC 2.0 over stdio (Model Context Protocol).
- Lazily spawns and talks to the local HTTP daemon (memory_daemon.py) on 127.0.0.1.
- Uses Python standard library only so startup latency stays minimal.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DAEMON_SCRIPT = SCRIPT_DIR / "memory_daemon.py"
HOST = os.environ.get("USER_MEMORY_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("USER_MEMORY_PORT", "18765"))
BASE_URL = f"http://{HOST}:{PORT}"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {
    "name": "agy-memory",
    "version": "1.0.0",
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_search",
        "description": (
            "Search the user's cross-session long-term memory using local BGE-M3 semantic search. "
            "Use when recalling user preferences, past technical decisions, environment details, "
            "project habits, or prior lessons learned."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language search query.",
                },
                "top_k": {
                    "type": "integer",
                    "default": 5,
                    "description": "Maximum number of results to return (default 5).",
                },
                "category": {
                    "type": "string",
                    "description": "Optional category filter (e.g. preference, workflow, environment, project, pitfall, profile).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_save",
        "description": (
            "Save a concise, durable fact or preference into the user's cross-session long-term memory. "
            "Do not store temporary task details or secrets/passwords."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Concise, self-contained memory statement (1-3 sentences).",
                },
                "category": {
                    "type": "string",
                    "default": "general",
                    "description": "Category name: preference, workflow, environment, project, pitfall, profile, or general.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional short tags for organization.",
                },
                "source_workspace": {
                    "type": "string",
                    "description": "Optional workspace or project name where this memory originated.",
                },
                "allow_duplicate": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true to bypass semantic duplicate detection.",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_update",
        "description": "Update an existing long-term memory entry by ID when user preferences or facts change.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "id": {
                    "type": "string",
                    "description": "Memory ID (e.g. mem_xxxxxxxxxx).",
                },
                "content": {
                    "type": "string",
                    "description": "Updated memory content.",
                },
                "category": {
                    "type": "string",
                    "description": "Optional updated category.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional updated tag list.",
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_delete",
        "description": "Delete an obsolete or incorrect long-term memory entry by ID.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "id": {
                    "type": "string",
                    "description": "Memory ID to delete.",
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_list",
        "description": "List recent long-term memories (optionally filtered by category) and report daemon status.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Optional category filter.",
                },
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "description": "Max entries to return (default 20).",
                },
            },
        },
    },
]

TOOL_ROUTES = {
    "memory_search": "/search",
    "memory_save": "/save",
    "memory_update": "/update",
    "memory_delete": "/delete",
    "memory_list": "/list",
}


def _http_json(path: str, payload: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
    url = BASE_URL + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST" if payload is not None else "GET",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _is_daemon_alive() -> bool:
    try:
        _http_json("/health", payload=None, timeout=1.5)
        return True
    except Exception:
        return False


def _ensure_daemon(wait_sec: float = 12.0) -> None:
    if _is_daemon_alive():
        return
    if not DAEMON_SCRIPT.is_file():
        raise RuntimeError(f"memory_daemon.py not found at {DAEMON_SCRIPT}")

    kwargs: dict[str, Any] = {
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

    subprocess.Popen([sys.executable, str(DAEMON_SCRIPT)], **kwargs)

    deadline = time.time() + wait_sec
    while time.time() < deadline:
        if _is_daemon_alive():
            return
        time.sleep(0.2)
    raise RuntimeError(f"Memory daemon failed to start on {BASE_URL} within {wait_sec:.0f}s")


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    route = TOOL_ROUTES.get(name)
    if not route:
        return {
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            "isError": True,
        }
    try:
        _ensure_daemon()
        result = _http_json(route, payload=arguments or {}, timeout=30.0)
        return {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
            "isError": False,
        }
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return {
            "content": [{"type": "text", "text": f"Daemon HTTP {exc.code}: {body}"}],
            "isError": True,
        }
    except Exception as exc:
        return {
            "content": [{"type": "text", "text": f"Memory daemon error: {exc}"}],
            "isError": True,
        }


def _send_message(msg: dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))
    sys.stdout.buffer.flush()


def _handle_request(req: dict[str, Any]) -> None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no response.
    if req_id is None:
        return

    if method == "initialize":
        client_version = params.get("protocolVersion") or PROTOCOL_VERSION
        _send_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }
        )
        return

    if method == "ping":
        _send_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _send_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        tool_result = _call_tool(name, arguments)
        _send_message({"jsonrpc": "2.0", "id": req_id, "result": tool_result})
        return

    _send_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}",
            },
        }
    )


def main() -> int:
    # Pre-warm the daemon in background without blocking MCP handshake.
    try:
        if not _is_daemon_alive() and DAEMON_SCRIPT.is_file():
            kwargs: dict[str, Any] = {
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
            subprocess.Popen([sys.executable, str(DAEMON_SCRIPT)], **kwargs)
    except Exception:
        pass

    stdin = sys.stdin.buffer
    while True:
        raw_line = stdin.readline()
        if not raw_line:
            break
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        # Handle optional LSP-style Content-Length framing if a client uses it.
        if text.lower().startswith("content-length:"):
            try:
                length = int(text.split(":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                hdr = stdin.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdin.read(length).decode("utf-8", errors="replace")
            text = body.strip()
            if not text:
                continue

        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict):
            _handle_request(msg)

    return 0


if __name__ == "__main__":
    sys.exit(main())
