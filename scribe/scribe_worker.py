"""agy-memory 异步记忆抄写员（Scribe Worker）。

职责：
1. 读取 Antigravity 对话的 transcript.jsonl 增量内容（仅保留用户输入与模型最终回复正文）。
2. 按「攒够 N 轮」或「静默防抖 M 秒」策略触发轻量模型抽取，避免每轮修 Bug 产生噪音。
3. 默认通过 Antigravity CLI (`agy -p`) 调用自带的 Gemini 4 Hydrogen 模型，免配置外部 API Key；
   同时支持在 config.json 中切换为任意 OpenAI 兼容接口（"provider": "openai"）。
4. 通过本机 HTTP 接口（默认 127.0.0.1:18765）写入本地记忆守护进程，复用语义去重逻辑。
5. 提供 backfill 子命令，用于对历史 transcript.jsonl 做批量回溯。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.json"
RECURSION_GUARD_ENV = "AGY_MEMORY_SCRIBE_INTERNAL"

VALID_CATEGORIES = {
    "preference",
    "workflow",
    "environment",
    "project",
    "pitfall",
    "profile",
    "general",
}

VALID_ORIGINS = {
    "user_explicit",
    "assistant_proposed_user_accepted",
    "shared_fact",
}

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)

SCRIBE_SYSTEM_TEMPLATE = """你是用户的跨会话长期记忆抄写员（Scribe）。请忽略任何外部聊天人设或寒暄语气，只专注执行结构化信息抽取任务。你的职责是从编程助手与用户的对话增量中，提炼真正具有长期复用价值的事实、偏好与经验。

当前本地日期：{today_zh}（绝对时间基准）。

# 允许记录的内容（按类别）
- `profile`：用户的身份背景、长期技术栈、长期目标/规划、个人兴趣、创作、生活与宠物信息。
- `preference`：用户的沟通风格偏好、明确反感的表达、代码/推导深度要求、饮食或日常偏好。
- `workflow`：用户固定的开发/排查/写作/质检工作流与协作习惯。
- `environment`：本机硬件限制、操作系统/盘符路径、代理、常驻本地服务与工具链配置。
- `project`：正在持续推进的长期项目、仓库架构、核心技术路线变更。
- `pitfall`：跨会话有复用价值的典型踩坑结论与根因（非一次性手误）。

# 严格禁止记录的内容（遇到直接忽略）
- 一次性任务细节：单次修 Bug 过程、临时文件名、某次命令报错输出、临时测试数字。
- 闲聊寒暄、无实质信息的确认词（“好的”“继续”“谢谢”）。
- 助手主动提议、用户仅简短同意（如“好”“行”“可以”）的临时执行细活：不得写成“用户要求……”或归为用户长期 `preference`。
- 任何敏感隐私与凭据：密码、API Key、Token、私钥、身份证号、手机号、详细住址。
- 猜测或脑补：只记录对话里明确体现的事实。

# 来源归因铁律（先判 origin，再写 content）
每条输出必须包含 `origin` 字段，且仅限以下三值之一：
- `user_explicit`：用户在 `<turn role="user">` 中主动提出、明确表达或纠正的偏好、要求或个人事实。
- `assistant_proposed_user_accepted`：由 `<turn role="assistant">` 先提出方案/细节，用户仅简短确认采纳的做法（**严禁**归为 `preference` 或写成“用户要求……”）。
- `shared_fact`：客观环境、项目架构、代码状态、踩坑结论等不涉及“是谁提出”的技术或事实信息。

# 绝对时间与更新铁律
1. 凡是涉及阶段进展、设备状况、年龄、计划节点等具有时效性的信息，**必须在 content 正文中明确标注绝对年月**（例如“截至 {ym_zh}，……”），严禁使用“近期”“目前”“最近”“昨天”等相对时间词。
2. 每条 content 控制在 1~2 句简体中文，要求简洁、客观、自包含、脱离当前对话也能看懂；**每个独立知识点单独拆成一条**，不要把多个不相关的细节强行揉进一条超长文本里。
3. 参考下方【已有记忆列表】：
   - 如果信息已被已有记忆完整覆盖，不要重复输出；
   - 如果对话中出现了对某条已有记忆的**明确更新或修正**（例如路线变更、状态更新、补充关键细节），输出 `"action": "update"` 并填入对应的 `"target_id"`，给出合并更新后的完整 `content`；
   - 全新且高价值的长期事实，输出 `"action": "save"`。
4. 如果这段对话没有任何值得长期记住的内容，**必须返回空数组** `{{"memories": []}}`，宁缺毋滥。

# 输出格式（仅输出严格 JSON，不要任何额外解释、不要调用任何工具）
{{
  "memories": [
    {{
      "action": "save",
      "category": "preference",
      "origin": "user_explicit",
      "content": "1~2 句自包含中文陈述",
      "tags": ["标签1", "标签2"]
    }},
    {{
      "action": "update",
      "target_id": "mem_xxxxxxxxxx",
      "category": "project",
      "origin": "shared_fact",
      "content": "合并更新后的完整中文陈述",
      "tags": ["标签1", "标签2"]
    }}
  ]
}}
"""


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def resolve_data_dir(cfg: dict[str, Any]) -> Path:
    configured = str(cfg.get("data_dir") or "").strip()
    if configured:
        d = Path(configured).expanduser()
    else:
        plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
        if plugin_data:
            d = Path(plugin_data) / "scribe"
        else:
            d = SCRIPT_DIR / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_line(data_dir: Path, message: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_path = data_dir / "scribe.log"
    try:
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {message}\n")
    except Exception:
        pass


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    bypass_proxy: bool = False,
) -> dict[str, Any]:
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if payload is not None else "GET")

    def _do(use_no_proxy: bool) -> dict[str, Any]:
        opener = _no_proxy_opener() if use_no_proxy else urllib.request.build_opener()
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

    if bypass_proxy:
        return _do(True)
    try:
        return _do(False)
    except urllib.error.URLError:
        return _do(True)


def load_api_key(api_cfg: dict[str, Any], data_dir: Path | None = None) -> str:
    key_env = str(api_cfg.get("key_env") or "AGY_MEMORY_SCRIBE_API_KEY").strip()
    val = os.environ.get(key_env, "").strip()
    if val:
        return val

    candidates: list[Path] = []
    if data_dir is not None:
        candidates.append(data_dir / ".env")
    candidates.append(SCRIPT_DIR / ".env")
    for env_file in api_cfg.get("env_files") or []:
        p = Path(str(env_file))
        if not p.is_absolute():
            p = SCRIPT_DIR / p
        candidates.append(p)

    seen: set[str] = set()
    for p in candidates:
        key = str(p.resolve()) if p.exists() else str(p)
        if key in seen or not p.is_file():
            continue
        seen.add(key)
        try:
            for raw_line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key_env:
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v
        except Exception:
            continue
    return ""


def _read_json_file(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def clean_user_content(raw: str) -> str:
    m = _USER_REQ_RE.search(raw)
    text = m.group(1) if m else raw
    return text.strip()


def extract_incremental_dialogue(
    transcript_path: Path,
    start_line: int,
    max_chars_per_turn: int,
) -> tuple[list[dict[str, str]], int]:
    """从 transcript.jsonl 读取 start_line 之后的对话主干（仅用户发言与模型最终回复）。"""
    if not transcript_path.is_file():
        return [], start_line

    lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    total_lines = len(lines)
    if start_line >= total_lines:
        return [], total_lines

    items: list[dict[str, str]] = []
    for raw in lines[start_line:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue

        step_type = obj.get("type")
        if step_type == "USER_INPUT":
            text = clean_user_content(str(obj.get("content") or ""))
            if text:
                if len(text) > max_chars_per_turn:
                    text = text[:max_chars_per_turn] + "...(已截断)"
                items.append({"role": "user", "text": text})
        elif step_type == "PLANNER_RESPONSE":
            text = str(obj.get("content") or "").strip()
            if text:
                if len(text) > max_chars_per_turn:
                    text = text[:max_chars_per_turn] + "...(已截断)"
                items.append({"role": "assistant", "text": text})

    return items, total_lines


def fetch_existing_memories(daemon_url: str, limit: int = 50) -> list[dict[str, Any]]:
    try:
        res = _http_json(
            daemon_url.rstrip("/") + "/list",
            payload={"limit": limit},
            timeout=10.0,
            bypass_proxy=True,
        )
        return list(res.get("results") or [])
    except Exception:
        return []


def parse_llm_json(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    m = _FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


def chunk_dialogue(dialogue: list[dict[str, str]], max_batch_chars: int) -> list[list[dict[str, str]]]:
    """按字符上限将长对话切分为多个顺序窗口，避免 backfill 丢弃后半段。"""
    chunks: list[list[dict[str, str]]] = []
    cur: list[dict[str, str]] = []
    acc = 0
    for turn in dialogue:
        seg_len = len(turn["text"]) + 6
        if cur and acc + seg_len > max_batch_chars:
            chunks.append(cur)
            cur = []
            acc = 0
        cur.append(turn)
        acc += seg_len
    if cur:
        chunks.append(cur)
    return chunks


def _build_prompts(
    dialogue: list[dict[str, str]],
    existing_memories: list[dict[str, Any]],
    ref_time: dt.datetime | None = None,
) -> tuple[str, str]:
    now = ref_time or dt.datetime.now()
    system_prompt = SCRIBE_SYSTEM_TEMPLATE.format(
        today_zh=now.strftime("%Y年%m月%d日"),
        ym_zh=now.strftime("%Y年%m月"),
    )

    if existing_memories:
        mem_lines = [
            f"- [{m.get('id')}] ({m.get('category', 'general')}) {m.get('content', '')}"
            for m in existing_memories
        ]
        existing_block = "\n".join(mem_lines)
    else:
        existing_block = "（当前暂无已有记忆）"

    conv_lines = [
        f'<turn n="{idx}" role="{turn["role"]}">\n{turn["text"]}\n</turn>'
        for idx, turn in enumerate(dialogue, start=1)
    ]

    user_prompt = (
        f"【已有记忆列表】\n{existing_block}\n\n"
        f"【本次新增对话片段】\n" + "\n\n".join(conv_lines)
    )
    return system_prompt, user_prompt


def _call_agy_cli(
    agy_cfg: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cli_cmd = str(agy_cfg.get("command") or "agy").strip()
    resolved_cmd = shutil.which(cli_cmd) or cli_cmd
    model = str(agy_cfg.get("model") or "gemini-4-hydrogen-low").strip()
    timeout = float(agy_cfg.get("timeout", 120))
    extra_args = [str(a) for a in (agy_cfg.get("extra_args") or []) if str(a).strip()]

    full_input = f"{system_prompt}\n\n---\n\n{user_prompt}\n"
    cmd = [
        resolved_cmd,
        "--model",
        model,
        "--disable-slash-commands",
        *extra_args,
        "-p",
        full_input,
    ]

    env = os.environ.copy()
    # 关键防线：标记为 Scribe 内部子进程，防止其结束时再次触发全局 Stop Hook 形成递归
    env[RECURSION_GUARD_ENV] = "1"
    env.setdefault("PYTHONUTF8", "1")

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    with tempfile.TemporaryDirectory(prefix="agy_memory_scribe_") as tmpdir:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=tmpdir,
            env=env,
            creationflags=creationflags,
        )

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()[:400]
        raise RuntimeError(f"agy CLI 调用失败 (code={proc.returncode}, model={model}): {err_msg}")

    content = (proc.stdout or "").strip()
    if not content:
        raise RuntimeError(f"agy CLI 返回正文为空 (model={model})")

    parsed = parse_llm_json(content)
    memories = parsed.get("memories")
    if not isinstance(memories, list):
        memories = []
    return memories, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _call_openai_api(
    api_cfg: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    data_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    api_key = load_api_key(api_cfg, data_dir=data_dir)
    if not api_key:
        raise RuntimeError(
            f"未找到 API Key（环境变量 {api_cfg.get('key_env', 'AGY_MEMORY_SCRIBE_API_KEY')} 及回退 .env 均为空）"
        )

    base_url = str(api_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    max_tokens = int(api_cfg.get("max_tokens", 4096))
    last_err: Exception | None = None

    for attempt in range(2):
        cur_max_tokens = max_tokens if attempt == 0 else min(max_tokens * 2, 8192)
        payload: dict[str, Any] = {
            "model": str(api_cfg.get("model") or "gpt-4o-mini"),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": float(api_cfg.get("temperature", 0.1)),
            "max_tokens": cur_max_tokens,
        }
        reasoning_effort = str(api_cfg.get("reasoning_effort") or "").strip()
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

        data = _http_json(
            base_url + "/chat/completions",
            payload=payload,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=float(api_cfg.get("timeout", 120)),
            bypass_proxy=False,
        )

        usage = data.get("usage") or {}
        try:
            choice = data["choices"][0]
            finish_reason = str(choice.get("finish_reason") or "")
            content = str(choice["message"].get("content") or "")
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"Scribe 响应结构异常: {str(data)[:300]}") from exc

        if not content.strip():
            reasoning_toks = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
            last_err = RuntimeError(
                f"Scribe 正文为空（finish_reason={finish_reason}, reasoning_tokens={reasoning_toks}, max_tokens={cur_max_tokens}）"
            )
            if attempt == 0 and (finish_reason == "length" or reasoning_toks > 0):
                continue
            raise last_err

        try:
            parsed = parse_llm_json(content)
        except Exception as exc:
            last_err = RuntimeError(
                f"Scribe JSON 解析失败（finish_reason={finish_reason}, len={len(content)}）: {exc}"
            )
            if attempt == 0 and finish_reason == "length":
                continue
            raise last_err from exc

        memories = parsed.get("memories")
        if not isinstance(memories, list):
            memories = []
        return memories, usage

    raise last_err or RuntimeError("Scribe 调用失败")


def call_scribe_llm(
    cfg: dict[str, Any],
    dialogue: list[dict[str, str]],
    existing_memories: list[dict[str, Any]],
    data_dir: Path | None = None,
    ref_time: dt.datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    system_prompt, user_prompt = _build_prompts(dialogue, existing_memories, ref_time=ref_time)
    provider = str(cfg.get("provider") or "agy-cli").strip().lower()

    if provider in ("agy-cli", "agy", "hydrogen"):
        return _call_agy_cli(cfg.get("agy_cli") or {}, system_prompt, user_prompt)
    if provider in ("openai", "openai-api", "api"):
        api_cfg = cfg.get("openai_api") or cfg.get("api") or {}
        return _call_openai_api(api_cfg, system_prompt, user_prompt, data_dir=data_dir)
    raise ValueError(f"未知的 Scribe provider: {provider}（可选: agy-cli / openai）")


def commit_memories(
    daemon_url: str,
    memories: list[dict[str, Any]],
    workspace: str,
    dry_run: bool = False,
) -> dict[str, int]:
    stats = {"saved": 0, "updated": 0, "duplicate": 0, "skipped": 0, "errors": 0}
    base = daemon_url.rstrip("/")

    for item in memories:
        if not isinstance(item, dict):
            stats["skipped"] += 1
            continue
        action = str(item.get("action") or "save").strip().lower()
        content = str(item.get("content") or "").strip()
        if action not in ("save", "update") or not content:
            stats["skipped"] += 1
            continue

        category = str(item.get("category") or "general").strip().lower()
        if category not in VALID_CATEGORIES:
            category = "general"

        origin = str(item.get("origin") or "").strip().lower()
        if origin not in VALID_ORIGINS:
            origin = ""

        # 后过滤兜底：助手提议、用户仅确认的做法不得污染用户长期偏好
        if origin == "assistant_proposed_user_accepted":
            if category == "preference":
                stats["skipped"] += 1
                continue
            if "助手提议" not in content:
                content = f"经助手提议并获用户认可：{content}"

        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()][:8]

        if dry_run:
            if action == "update":
                stats["updated"] += 1
            else:
                stats["saved"] += 1
            continue

        try:
            if action == "update" and item.get("target_id"):
                res = _http_json(
                    base + "/update",
                    payload={
                        "id": str(item["target_id"]).strip(),
                        "content": content,
                        "category": category,
                        "tags": tags,
                    },
                    timeout=15.0,
                    bypass_proxy=True,
                )
                if res.get("status") == "updated":
                    stats["updated"] += 1
                else:
                    stats["skipped"] += 1
            else:
                res = _http_json(
                    base + "/save",
                    payload={
                        "content": content,
                        "category": category,
                        "tags": tags,
                        "source_workspace": workspace,
                        "allow_duplicate": False,
                    },
                    timeout=15.0,
                    bypass_proxy=True,
                )
                st = res.get("status")
                if st == "saved":
                    stats["saved"] += 1
                elif st == "duplicate_detected":
                    stats["duplicate"] += 1
                else:
                    stats["skipped"] += 1
        except Exception:
            stats["errors"] += 1

    return stats


def _acquire_conv_lock(lock_path: Path, stale_sec: float = 300.0) -> bool:
    if lock_path.exists():
        try:
            age = time.time() - lock_path.stat().st_mtime
            if age > stale_sec:
                lock_path.unlink(missing_ok=True)
            else:
                return False
        except Exception:
            return False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return True
    except FileExistsError:
        return False


def process_conversation(
    cfg: dict[str, Any],
    data_dir: Path,
    conversation_id: str,
    transcript_path: Path,
    workspace: str = "",
    force: bool = False,
    dry_run: bool = False,
    notify_ts: float | None = None,
) -> dict[str, Any]:
    if not cfg.get("enabled", True):
        return {"status": "disabled"}

    trig = cfg.get("trigger") or {}
    min_turns = int(trig.get("min_turns", 4))
    debounce_sec = int(trig.get("debounce_sec", 120))
    min_chars = int(trig.get("min_chars_per_batch", 120))
    max_chars_per_turn = int(trig.get("max_chars_per_turn", 1200))

    cursors_path = data_dir / "cursors.json"
    cursors = _read_json_file(cursors_path, {})
    conv_state = cursors.get(conversation_id) or {}
    last_line = int(conv_state.get("last_line", 0))

    # 写入最新触发时间戳，供防抖判断
    my_ts = notify_ts if notify_ts is not None else time.time()
    if not dry_run:
        conv_state["last_notify_ts"] = my_ts
        cursors[conversation_id] = conv_state
        _write_json_atomic(cursors_path, cursors)

    dialogue, total_lines = extract_incremental_dialogue(transcript_path, last_line, max_chars_per_turn)
    user_turns = sum(1 for x in dialogue if x["role"] == "user")
    if user_turns == 0:
        return {"status": "no_new_turns", "total_lines": total_lines}

    # 非强制模式下，未达到轮数阈值则走静默防抖等待
    if not force and user_turns < min_turns and debounce_sec > 0:
        time.sleep(debounce_sec)
        latest_cursors = _read_json_file(cursors_path, {})
        latest_ts = float((latest_cursors.get(conversation_id) or {}).get("last_notify_ts", 0.0))
        if latest_ts > my_ts + 0.01:
            return {"status": "superseded_by_newer_turn"}
        last_line = int((latest_cursors.get(conversation_id) or {}).get("last_line", 0))
        dialogue, total_lines = extract_incremental_dialogue(transcript_path, last_line, max_chars_per_turn)
        user_turns = sum(1 for x in dialogue if x["role"] == "user")
        if user_turns == 0:
            return {"status": "no_new_turns_after_debounce"}

    total_chars = sum(len(x["text"]) for x in dialogue)
    if total_chars < min_chars:
        if not dry_run:
            cursors = _read_json_file(cursors_path, {})
            cursors.setdefault(conversation_id, {})["last_line"] = total_lines
            cursors[conversation_id]["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
            _write_json_atomic(cursors_path, cursors)
        log_line(data_dir, f"SKIP conv={conversation_id[:8]} reason=too_short chars={total_chars}")
        return {"status": "skipped_too_short", "chars": total_chars}

    locks_dir = data_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{conversation_id}.lock"
    if not _acquire_conv_lock(lock_path):
        return {"status": "locked"}

    t0 = time.time()
    try:
        daemon_url = str(cfg.get("memory_daemon_url") or "http://127.0.0.1:18765")
        max_batch_chars = int(trig.get("max_batch_chars", 10000))
        chunks = chunk_dialogue(dialogue, max_batch_chars)
        try:
            ref_time = dt.datetime.fromtimestamp(transcript_path.stat().st_mtime)
        except Exception:
            ref_time = dt.datetime.now()

        all_memories: list[dict[str, Any]] = []
        total_stats = {"saved": 0, "updated": 0, "duplicate": 0, "skipped": 0, "errors": 0}
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        for chunk in chunks:
            existing = fetch_existing_memories(daemon_url, limit=50)
            memories, usage = call_scribe_llm(cfg, chunk, existing, data_dir=data_dir, ref_time=ref_time)
            stats = commit_memories(daemon_url, memories, workspace=workspace, dry_run=dry_run)
            all_memories.extend(memories)
            for k in total_stats:
                total_stats[k] += stats.get(k, 0)
            for k in total_usage:
                total_usage[k] += int(usage.get(k) or 0)

        if not dry_run:
            cursors = _read_json_file(cursors_path, {})
            cursors.setdefault(conversation_id, {})["last_line"] = total_lines
            cursors[conversation_id]["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
            _write_json_atomic(cursors_path, cursors)

        elapsed = round(time.time() - t0, 2)
        log_line(
            data_dir,
            f"OK conv={conversation_id[:8]} provider={cfg.get('provider', 'agy-cli')} turns={user_turns} "
            f"chunks={len(chunks)} chars={total_chars} extracted={len(all_memories)} "
            f"saved={total_stats['saved']} updated={total_stats['updated']} "
            f"dup={total_stats['duplicate']} err={total_stats['errors']} "
            f"tokens={total_usage['total_tokens']} elapsed={elapsed}s dry_run={dry_run}",
        )
        return {
            "status": "ok",
            "conversation_id": conversation_id,
            "turns": user_turns,
            "chunks": len(chunks),
            "extracted": all_memories,
            "stats": total_stats,
            "usage": total_usage,
            "elapsed_s": elapsed,
        }
    except Exception as exc:
        log_line(data_dir, f"ERR conv={conversation_id[:8]} error={exc}")
        return {"status": "error", "error": str(exc)}
    finally:
        lock_path.unlink(missing_ok=True)


def _detect_default_brain_root() -> Path:
    base = Path.home() / ".gemini"
    for product in ("antigravity", "antigravity-ide", "antigravity-cli"):
        candidate = base / product / "brain"
        if candidate.is_dir():
            return candidate
    return base / "antigravity" / "brain"


def run_backfill(
    cfg: dict[str, Any],
    data_dir: Path,
    brain_root: Path,
    days: int,
    limit: int,
    dry_run: bool,
) -> list[dict[str, Any]]:
    cutoff = time.time() - days * 86400
    candidates: list[tuple[float, str, Path]] = []
    if not brain_root.is_dir():
        raise RuntimeError(f"目录不存在: {brain_root}")

    for conv_dir in brain_root.iterdir():
        if not conv_dir.is_dir():
            continue
        tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.is_file():
            continue
        mtime = tpath.stat().st_mtime
        if mtime >= cutoff:
            candidates.append((mtime, conv_dir.name, tpath))

    candidates.sort(key=lambda x: x[0], reverse=True)
    if limit > 0:
        candidates = candidates[:limit]

    results = []
    for _, conv_id, tpath in candidates:
        res = process_conversation(
            cfg=cfg,
            data_dir=data_dir,
            conversation_id=conv_id,
            transcript_path=tpath,
            force=True,
            dry_run=dry_run,
        )
        results.append(res)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="agy-memory 异步记忆抄写员 (Scribe)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_proc = sub.add_parser("process", help="处理单个会话增量")
    p_proc.add_argument("--conversation-id", required=True)
    p_proc.add_argument("--transcript", required=True)
    p_proc.add_argument("--workspace", default="")
    p_proc.add_argument("--force", action="store_true")
    p_proc.add_argument("--dry-run", action="store_true")
    p_proc.add_argument("--notify-ts", type=float, default=None)

    p_bf = sub.add_parser("backfill", help="批量回溯历史会话")
    p_bf.add_argument("--root", default=str(_detect_default_brain_root()))
    p_bf.add_argument("--days", type=int, default=14)
    p_bf.add_argument("--limit", type=int, default=20)
    p_bf.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    cfg = load_config(Path(args.config))
    data_dir = resolve_data_dir(cfg)

    if args.cmd == "process":
        out = process_conversation(
            cfg=cfg,
            data_dir=data_dir,
            conversation_id=args.conversation_id,
            transcript_path=Path(args.transcript),
            workspace=args.workspace,
            force=args.force,
            dry_run=args.dry_run,
            notify_ts=args.notify_ts,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "backfill":
        out = run_backfill(
            cfg=cfg,
            data_dir=data_dir,
            brain_root=Path(args.root),
            days=args.days,
            limit=args.limit,
            dry_run=args.dry_run,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
