# agy-memory

面向 [Google Antigravity](https://antigravity.google) 的**跨会话本地长期记忆插件**：基于本地 `BGE-M3` + `ChromaDB` 实现冷热分层语义检索，搭配后台异步记忆抄写员（Scribe）自动沉淀你的项目经验、开发偏好与踩坑复盘。

## 核心特性

- **冷热分层跨会话长期记忆 (`memory_server/`)**
  - **热层**：常驻 `rules/AGENTS.md`，仅保留高频核心偏好与规则，不占过多上下文。
  - **冷层**：基于本地 `BGE-M3` + `ChromaDB` 的语义检索记忆库，真相源为人类可读的 `memories.jsonl` + 自动生成的 `memories.md`，支持跨工作区召回、自动语义去重与更新。
  - **零依赖 MCP 桥接**：`mcp_bridge.py` 仅使用 Python 标准库实现 MCP stdio 协议，毫秒级握手，后台懒加载本地 HTTP 守护进程（默认 CPU 低优先级运行，模型预热期间自动降级关键词检索，不阻塞对话）。
- **后台异步记忆抄写员 (`scribe/`)**
  - 通过 Antigravity `Stop` Hook 非阻塞触发，采用「轮数阈值 + 静默防抖 + 文件锁」机制，避免单轮修 Bug 产生噪音。
  - **默认使用 Antigravity 自带的 Gemini 4 Hydrogen 模型（`agy -p`）**，免配置外部 API Key，并内置 `AGY_MEMORY_SCRIBE_INTERNAL=1` 防递归保护，杜绝 Hook 套娃。
  - 同时支持切换至任意 OpenAI 兼容接口（OpenAI / DeepSeek / 本地 Ollama 等），并提供历史会话 `backfill` 回溯命令。
- **可自由定制的人设与行为规则 (`rules/AGENTS.md`)**
  - 插件默认附带了一套轻快可靠的“哈基米”编程搭档人设，**但你完全不需要沿用该人设**——随时可以直接编辑 `rules/AGENTS.md`，将其替换为你喜欢的助手风格，或直接删掉人设段落（仅保留第 4 节的长期记忆召回/沉淀规则即可），完全不影响记忆与 Scribe 功能。

## 架构概览

```mermaid
flowchart LR
    AGY["Antigravity Agent"] -->|MCP stdio| Bridge["memory_server/mcp_bridge.py"]
    Bridge -->|HTTP 127.0.0.1:18765| Daemon["memory_server/memory_daemon.py"]
    Daemon --> Store["memories.jsonl + memories.md + ChromaDB"]

    AGY -->|Stop Hook| Hook["scribe/hook_stop.py"]
    Hook -->|Detached Process| Worker["scribe/scribe_worker.py"]
    Worker -->|Default: agy -p Hydrogen| LLM["Gemini 4 Hydrogen / OpenAI API"]
    Worker -->|POST /save & /update| Daemon
```

## 快速开始

### 前置条件

- 已安装 [Antigravity](https://antigravity.google)（以及 `agy` CLI，用于默认 Scribe 的 Hydrogen 调用）
- Python 3.10+
- 磁盘空间：默认嵌入模型 `BAAI/bge-m3` 首次加载会从 HuggingFace 自动下载（约 2.2 GB）；若机器内存有限，可在安装时指定轻量模型（如 `BAAI/bge-small-zh-v1.5`）。

### 1. 克隆到 Antigravity 插件目录

**Windows (PowerShell):**

```powershell
git clone https://github.com/Cuprate0143/agy-memory.git "$env:USERPROFILE\.gemini\config\plugins\agy-memory"
cd "$env:USERPROFILE\.gemini\config\plugins\agy-memory"
.\install.ps1
```

**macOS / Linux:**

```bash
git clone https://github.com/Cuprate0143/agy-memory.git ~/.gemini/config/plugins/agy-memory
cd ~/.gemini/config/plugins/agy-memory
chmod +x install.sh
./install.sh
```

> 可选参数：
> - 换更轻量的中文嵌入模型：`.\install.ps1 -ModelPath "BAAI/bge-small-zh-v1.5"` 或 `./install.sh --model-path BAAI/bge-small-zh-v1.5`
> - 指定已下载的本地模型目录：`.\install.ps1 -ModelPath "D:\models\bge-m3"`
> - 自定义守护进程端口：`.\install.ps1 -Port 18765`

### 2. 在 Antigravity 中启用插件

重启 Antigravity（或刷新插件列表），在 **Customizations / Plugins** 中确认 `agy-memory` 已开启即可使用。

## 自定义与配置说明

### 1. 自定义人设与规则 (`rules/AGENTS.md`)

`rules/AGENTS.md` 默认包含两部分内容：
- 第 1~3 节：默认的“哈基米”编程搭档人设（轻快风格 + 工程严谨性红线）
- 第 4 节：冷热分层长期记忆的召回、沉淀与安全红线

你可以随时手动编辑 `rules/AGENTS.md`：
- **不需要人设**：直接删除第 1~3 节，仅保留第 4 节的长期记忆规则即可；
- **换自己喜欢的人设/工作习惯**：直接改写第 1~3 节，或在热层补充你的高频全局偏好。

### 2. 长期记忆数据存储位置

所有记忆数据**完全存储在本地**，默认位于：
- 插件受管数据目录 `$PLUGIN_DATA/memory`，或
- `~/.gemini/config/agy-memory/`

目录内包含：
- `memories.jsonl`：结构化真相源
- `memories.md`：自动生成的 Markdown 视图，方便随时人工查阅或备份
- `chroma_db/`：本地向量索引（可随时通过 `python memory_server/memory_daemon.py --rebuild` 重建）

### 3. Scribe 抄写员配置 (`scribe/config.json`)

- **默认模式 (`"provider": "agy-cli"`)**：调用本机 `agy -p --model gemini-4-hydrogen-low`，无需额外 API Key（会消耗少量 Antigravity Hydrogen 额度，也可按需改为 `gemini-4-hydrogen-medium` / `high`）。
- **OpenAI 兼容模式 (`"provider": "openai"`)**：
  1. 将 `scribe/config.json` 中的 `"provider"` 改为 `"openai"`，并填写 `openai_api.base_url` 与 `openai_api.model`。
  2. 复制 `scribe/.env.example` 为 `scribe/.env`，填入 `AGY_MEMORY_SCRIBE_API_KEY=...`（或直接配置为系统环境变量）。
- **关闭自动抄写**：将 `scribe/config.json` 中 `"enabled"` 设为 `false`，或在 `hooks.json` 中将 `agy-memory-scribe.enabled` 设为 `false`。

### 4. 手动回溯历史会话

```bash
# 先试跑预览（不写入记忆库）
python ./scribe/scribe_worker.py backfill --days 14 --limit 10 --dry-run

# 确认无误后正式入库
python ./scribe/scribe_worker.py backfill --days 14 --limit 10
```

## 隐私与安全

- `.gitignore` 默认排除了 `.env`、`scribe/data/`、`chroma_db/`、`memories.jsonl`、`memories.md` 与所有日志/锁文件。
- 规则与抄写员提示词均内置安全红线，禁止记录密码、API Key、Token、证件号等敏感凭据。
- `scribe_worker.py` 在调用 `agy` 子进程时会自动注入 `AGY_MEMORY_SCRIBE_INTERNAL=1`，`hook_stop.py` 检测到该环境变量后立即短路退出，确保不会发生 Stop Hook 递归死循环。

## 卸载或禁用

- **临时关闭**：在 Antigravity 的 **Customizations / Plugins** 中关闭 `agy-memory` 开关即可，所有规则、MCP 工具与 Hook 会同时停用。
- **彻底卸载**：删除 `~/.gemini/config/plugins/agy-memory` 目录；如需同时清理历史记忆，删除 `~/.gemini/config/agy-memory` 目录即可。

## License

[MIT](./LICENSE)
