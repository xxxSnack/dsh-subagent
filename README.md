# dsh-subagent

**零外部依赖的 [DeepSeek Harness (`dsh`)](https://github.com/deepseek-ai/deepseek-harness) 原生 MCP 子代理服务端。**

仅依赖 Python 标准库，通过托管 `dsh --profile sdk-preset`（JSON-RPC 2.0 over stdio）子进程，为 Antigravity、Codex、Cursor、Claude Code 等 MCP 客户端提供接近原生体验的子代理委派能力：上下文隔离、严格单写互斥、空闲进程复用、交互式审批/提问续跑以及零模型开销的旁路代码变更审查。

---

## 核心特性

- **零外部依赖**：纯 Python 标准库实现（单文件核心 [`mcp_server.py`](mcp_server.py)），无需 `pip install`，开箱即用。
- **协议级内置指引（`initialize.instructions`）**：`initialize` 响应直接返回高信号使用规范（`agent_mode`/`reasoning_effort` 选择、单写互斥、`dsh_wait`、旁路审查与 `trace`/`compact`），减少客户端提示词冗余。
- **双传输支持（stdio + 可选本地 Streamable HTTP / SSE）**：默认 stdio 保持 100% 向后兼容；传入 `--transport http` 可启用本地 Bearer 鉴权 `/mcp`、`/health` 与 SSE keep-alive / `notifications/progress` 流式保活。
- **有界轨迹阅读与原生会话压缩**：`dsh_manage` 支持 `action="trace"`（不受轮询冷却限制，按预算读取 `.jsonl` 高信号事件）与 `action="compact"`（通过 `session/query` 向空闲存活会话发送 `/compact`）。
- **类型化参数校验与可操作错误**：`tools/call` 参数/类型/枚举错误返回标准 JSON-RPC `-32602`，业务错误保持 `isError: true` 并附带下一步建议。
- **上下文隔离与低 Token 消耗**：
  - 子代理的完整 JSON-RPC 事件流落盘为 `.jsonl`，最终自然语言汇报另存为 `.report.md`；
  - 返回给主模型的内容仅包含紧凑元数据（耗时、步数、读写统计、Token 细分与缓存命中）及干净的最终正文，自动剥离冗长思考链与大块工具输出。
- **高性能进程与 I/O 架构**：
  - **v2 单进程多会话 Companion（默认自动启用，可优雅回退）**：通过零外部依赖 ESM 插件 [`dsh_companion.mjs`](dsh_companion.mjs) 与合并预设 [`all_presets.yml`](all_presets.yml) 启动 **1 个常驻 headless `dsh` 进程**，在同一进程内并发承载不同 `agent_mode`（`minimal`/`standard`/`ptc`）、`reasoning_effort`、`cwd` 与 `permissionMode` 的会话；支持单会话无损 `session/cancel` 与 `session/close`（释放句柄无内存累积）。若传入 `--no-companion`、companion 初始化失败或后端未声明 `capabilities.multiSession=true`，自动无缝回退至标准每会话独立 `sdk-preset` 进程模式；
  - **空闲进程借用池（标准回退模式）**：按 `(agent_mode, mode, reasoning_effort, cwd, add_dirs)` 复用已初始化的空闲 `dsh` 进程给新会话或 `session/resume`，免去重复冷启动（单进程服务满 16 个会话自动优雅退休防内存累积）；
  - **Windows `dsh.cmd` 自动去壳**：自动识别 Electron 包装脚本并直接启动目标可执行文件，省去中间 `cmd.exe` 层；
  - **增量 Git 工作区快照**：基于 `git status --porcelain=v1 -z` 仅捕获任务前后实际变动的文件，避免大仓库全盘扫描；
  - **事件驱动等待与三池隔离**：拆分 `control` / `dispatch` / `wait` 三类线程池，等待层采用 `Condition` 事件驱动唤醒（零轮询空转）并支持 MCP `notifications/progress` 25 秒心跳；
  - **批量缓冲日志 & 惰性变更摘要**：`.jsonl` 采用 64KB 缓冲与节流刷盘；符号级 diff 仅在归档或调用 `dsh_changes` 时按需计算并缓存。
- **严格单写互斥 + 只读并发**：同一时刻最多允许 **1 个修改任务**占用工作区写锁；期间可并发派发任意数量的 `mode="read-only"` 或 `role="recon"` / `role="verify"` 任务。
- **原地交互续跑**：支持捕获 `dsh` 的权限审批（`approval/request`）与提问（`user-question/ask`），暂停挂起并由主代理/用户通过 `dsh_approve` / `dsh_answer` 原地继续执行。
- **旁路代码审查（`dsh_changes`）**：无需重新调用大模型，按 `task_id` 直接提取改动文件、增删行数、Python/GDScript 符号摘要，或按 `path` / `symbol` 精准拉取局部 diff。
- **防递归与防高频轮询保护**：自动注入 `DSH_SUBAGENT_ACTIVE=1` 禁止子代理递归调用自身；对运行中任务的 `list` / `status` 启用冷却限频，引导改用阻塞式 `dsh_wait`。

---

## 环境要求

- **Python** 3.11+
- **DeepSeek Harness (`dsh`)** 已安装并位于 `PATH` 中（或通过 `--dsh-bin` 显式指定）
- **Git**（用于工作区根定位与增量变更摘要；非 Git 目录亦可运行，仅跳过 Git 级兜底 diff）
- **模型 API 凭据**：按 `dsh` 规范配置在本地 `$DSH_HOME/.credentials.yaml`（默认 `~/.dsh/.credentials.yaml`）中。**切勿在仓库任何配置文件中写入明文 API Key。**

---

## 快速开始

### 1. 克隆仓库

```bash
git clone <your-repo-url> dsh-subagent
cd dsh-subagent
```

### 2. 配置 MCP 客户端

以标准 `mcp_config.json`（适用于 Antigravity / Cursor / Claude Desktop 等）为例：

```json
{
  "mcpServers": {
    "dsh_subagent": {
      "command": "python",
      "args": [
        "-u",
        "/absolute/path/to/dsh-subagent/mcp_server.py",
        "--log-dir",
        "/absolute/path/to/dsh-subagent/logs"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 3. 命令行参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--dsh-bin` | 自动探测 `PATH` | 显式指定 `dsh` 可执行文件路径 |
| `--log-dir` | `./logs` | `.jsonl` 事件流、`.report.md` 正文与 `.stderr.log` 输出目录 |
| `--repo-root` | 当前工作目录 | 默认工作区根目录（传入外部 `cwd` 时自动按目标目录探测 Git 根） |
| `--idle-ttl` | `600.0` | 空闲温进程保留秒数（上限 `MAX_WARM_WORKERS=4`） |
| `--poll-cooldown` | `120.0` | 运行中任务重复 `dsh_manage list/status` 的冷却秒数 |
| `--progress-interval` | `25.0` | `dsh_run` / `dsh_wait` 发送 `notifications/progress` 心跳间隔秒数 |
| `--transport` | `stdio` | 传输模式：`stdio`（默认）或 `http`（本地 Streamable HTTP + SSE） |
| `--host` | `127.0.0.1` | HTTP 模式监听地址 |
| `--port` | `0` | HTTP 模式监听端口（`0` 由操作系统自动分配） |
| `--token` | 自动生成 | HTTP 模式 `Authorization: Bearer <token>`；省略时通过 `secrets` 随机生成 |
| `--endpoint-file` | 无 | HTTP 模式写入 `{url, token, pid, transport}` 的 JSON 路径（限制权限 `0600`） |
| `--sse-keepalive-sec` | `15.0` | HTTP SSE `: keep-alive` 注释心跳间隔秒数 |
| `--sse-delay-sec` | `10.0` | 非长耗时工具在客户端接受 `text/event-stream` 时升级为 SSE 前的等待秒数 |
| `--no-companion` | `false` | 禁用单进程多会话 companion 模式，强制使用标准每会话独立 `sdk-preset` 子进程 |

HTTP 模式快速启动示例：

```bash
python -u mcp_server.py --transport http --host 127.0.0.1 --port 0 --endpoint-file ./logs/endpoint.json
```

> `GET /health` 返回本地健康状态 JSON；`POST /mcp` 强制校验 `Authorization: Bearer <token>`（缺失或错误返回 HTTP `401`），并对长耗时工具（`dsh_run`、`dsh_wait` 以及默认 `wait=true` 的 `dsh_approve`/`dsh_answer`）或超过 `--sse-delay-sec` 的请求自动以 `text/event-stream` 保活推送进度与最终结果。

---

## MCP 工具一览

| 工具 | 用途 |
| --- | --- |
| `dsh_run` | 同步运行或续跑单个任务，阻塞至完成、失败、交互挂起或超时（单任务首选） |
| `dsh_spawn` | 异步后台拉起任务并立即返回 `task_id` / `session_id`（用于多只读并发或「1 写 + N 只读」） |
| `dsh_wait` | 阻塞等待一个或多个后台任务（`wait_all=false` 等任一，`true` 等全部；遇审批/提问提前返回） |
| `dsh_changes` | 零模型开销的旁路变更查询：`detail="summary"` 返回文件与符号摘要，`detail="diff"` 按 `path`/`symbol` 提取局部补丁 |
| `dsh_approve` | 响应 `status=needs_approval` 的权限审批挂起（`allow` / `reject` / `cancel`） |
| `dsh_answer` | 响应 `status=needs_input` 的子代理提问挂起 |
| `dsh_manage` | 任务管理、观测与维护：`list`、`status`、`cancel`、`cancel_all`、`metrics`、`trace`（有界 `.jsonl` 轨迹，`trace_mode="tail"\|"outline"`/`limit`/`max_chars`，不受冷却限制）、`compact`（对空闲存活会话通过 `session/query` 执行 `/compact`） |

---

## 模式（`agent_mode`）与思考强度（`reasoning_effort`）规范

服务端通过 `--patch` 注入不同预设，支持三种运行模式与四档思考强度（`low` / `medium` / `high` / `max`）：

| `agent_mode` | 对应补丁 | 定位与适用场景 |
| --- | --- | --- |
| **`minimal`**（默认） | [`minimal.yml`](minimal.yml) | 日常纯编码、定位修 Bug、本地仓库操作主力 |
| **`standard`** | [`standard.yml`](standard.yml) | 需要查外部文档、调用 Skills 或使用网络搜索时显式指定 |
| **`ptc`** | [`ptc.yml`](ptc.yml) | 特种批处理：仅用于 50+ 文件批量改造、大体积日志过滤与数据聚合；**会话中途禁止切换权限 `mode`** |

**推荐组合策略**：

1. **80% 日常编码 / 修复明确 Bug**：`agent_mode="minimal"` + `reasoning_effort="low"`
2. **陌生仓库深度排查 / 跨模块追踪**：先用 `minimal`（需查外部资料用 `standard`）+ `reasoning_effort="max"` 摸清调用链，再复用同一 `session_id` 切回 `reasoning_effort="low"` 落地修改
3. **大规模批处理 / 数据聚合**：`agent_mode="ptc"` + `reasoning_effort="low"`

> 同一 `session_id` 续跑时不允许切换 `agent_mode`（`session_id` 已内嵌模式标识），需要更换模式请新建会话。

---

## 并发与权限模型

- **权限模式（`mode`）**：支持 `read-only`、`workspace-write`（可配合 `add_dirs` 追加可写目录）、`danger-full-access`（默认，避免 Windows 沙箱 ACL 反复触发审批，高危命令由本地安全网与提示词范围约束）。
- **角色预设（`role`）**：
  - `recon`：只读调研汇报（**不占用写锁**，可任意并发）；
  - `verify`：测试与验收汇报（**不占用写锁**，可任意并发）；
  - `implement`：编码实现汇报（**占用全局单写互斥锁**）。
- **单写互斥规则**：同一时刻最多允许 1 个写任务处于活动状态（含 `running`、`needs_approval`、`needs_input`），期间可自由并发 `mode="read-only"` 及 `role="recon"` / `role="verify"` 任务。

---

## 项目结构与自定义模型

```text
dsh-subagent/
├── mcp_server.py                  # MCP 服务端主程序（纯 Python 标准库）
├── test_mcp_server.py             # 零依赖单元测试套件（内置 Mock DSH SDK 进程）
├── dsh_companion.mjs              # v2 轻量单进程多会话 companion 插件（纯 Node.js 内置模块）
├── all_presets.yml                # v2 合并预设补丁（同时注册 minimal / standard / ptc）
├── opencode_go_flash_max.yml      # 模型与供应商补丁（默认 opencode-go / deepseek-v4.1-flash）
├── sdk_subagent.yml               # SDK 轻量启动补丁（关闭桌面无关插件与启动等待）
├── minimal.yml                    # minimal 模式插件组合
├── standard.yml                   # standard 模式插件组合（含 fs-search / skill / web）
├── ptc.yml                        # ptc 批处理模式插件组合
└── DeepSeek子代理MCP接口手册.md    # 详细接口协议参考
```

如需切换自定义供应商或模型，编辑 [`opencode_go_flash_max.yml`](opencode_go_flash_max.yml) 并同步调整 [`mcp_server.py`](mcp_server.py) 中 `initialize` RPC 的 `provider` / `model` 字段即可。

---

## 运行测试

项目内置完整 Mock SDK 测试套件（不消耗真实模型 Token，也不依赖外部测试框架）：

```bash
python -m unittest discover -s . -p "test_*.py" -v
```

覆盖范围包括：JSON-RPC 握手与 `initialize.instructions`、单写互斥与 `recon`/`verify` 并发、空闲进程借用复用、v2 单进程多会话 companion 并发/单会话取消/自动回退/`--no-companion`、`dsh.cmd` 去壳、增量工作区 diff、审批/提问原地续跑、Token 细分遥测、`dsh_changes` 符号级过滤、轮询冷却、进度心跳、反递归保护、`trace` 有界轨迹与绕过冷却、`compact`（`session/query`）、`-32602` 参数校验与本地 HTTP + Bearer 鉴权 + SSE keep-alive 流式传输。

---

## 许可证

可按需补充 `LICENSE` 文件（如 MIT License）。
