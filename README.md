# dsh-subagent

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-yellow.svg)](LICENSE)
[![CI](https://github.com/xxxSnack/dsh-subagent/actions/workflows/ci.yml/badge.svg)](https://github.com/xxxSnack/dsh-subagent/actions/workflows/ci.yml)

**零外部依赖的 [DeepSeek Harness (`dsh`)](https://github.com/deepseek-ai/deepseek-harness) 无头原生 MCP 子代理服务端。**

仅依赖 Python 标准库与极薄的纯 Node.js 伴生插件，无需常驻 DSH 桌面 GUI，即可为 Antigravity、Codex、Cursor、Claude Code 等任意 MCP 客户端提供接近原生的子代理委派能力：**单常驻无头进程多会话并发、严格单写互斥、旁路符号级代码验收、交互式审批/提问续跑，以及内置协议级委派规范（无需额外配置 Skill）。**

```text
MCP Client (Antigravity / Cursor / Codex / Claude Code)
   │  stdio（默认）或 Streamable HTTP + SSE Keep-Alive
   ▼
dsh-subagent (mcp_server.py · 纯 Python 标准库)
   ├─ 内置 initialize.instructions（零额外 Skill 配置）
   ├─ 严格单写互斥锁 + read-only / recon / verify 自由并发
   ├─ 零模型开销旁路验收 dsh_changes（增量 Git + 符号级 Diff）
   └─ 托管全局唯一常驻无头 dsh 进程（dsh_companion.mjs，异常自动回退标准模式）
```

---

## 核心特性

- **零外部依赖、开箱即用**：核心服务端 [`mcp_server.py`](mcp_server.py) 仅依赖 Python 标准库，伴生插件 [`dsh_companion.mjs`](dsh_companion.mjs) 仅依赖 Node.js 内置模块（不 `import` 任何 DSH 内部包），无需 `pip install` 或 `npm install`。
- **内置委派规范，无需额外配置 Skill**：通过 MCP `initialize.instructions` 自动向主模型注入完整的委派纪律（何时委派、模式与思考强度选择、单写互斥、审批自审、等待策略、`Goal / Scope / Contract / Checks / Report` 派发模板），客户端只需配置一段 MCP 即可完整生效。
- **v2 单常驻无头进程多会话并发（可自动降级）**：
  - 默认通过 [`dsh_companion.mjs`](dsh_companion.mjs) 与合并预设 [`all_presets.yml`](all_presets.yml) 启动 **1 个常驻无头 `dsh` 进程**，同进程并发托管不同 `agent_mode`（`minimal` / `standard` / `ptc`）、不同供应商、模型和 `reasoning_effort`、不同 `cwd` 的多个会话；
  - 原生支持单会话精准 `session/cancel`（取消单任务绝不误杀同进程并发任务）与 `session/close`（用完即释放内存句柄，无单进程会话数上限）；
  - 若传入 `--no-companion`、伴生插件加载失败或后端未声明 `capabilities.multiSession=true`，**自动无缝回退**至标准 `sdk-preset` 模式（带空闲进程借用池）。
- **双传输支持（stdio + Streamable HTTP / SSE 保活）**：
  - 默认 `stdio` 100% 向后兼容；
  - 传入 `--transport http` 可启用本地回环 Streamable HTTP（`127.0.0.1` + Bearer Token 鉴权），对长耗时任务自动以 `text/event-stream` 输出 `: keep-alive` 心跳与 `notifications/progress`，彻底避免客户端 180s/300s 响应头超时。
- **上下文隔离与极低 Token 消耗**：
  - 完整 JSON-RPC 事件流落盘为 `.jsonl`，最终汇报另存为 `.report.md`；
  - 返回给主模型的内容自动剥离思考链与大块工具原始输出，仅含紧凑元数据（耗时、步数、读写统计、Token 细分与缓存命中）及干净正文。
- **低锁竞争与高性能 I/O 架构**：
  - **增量 Git 工作区快照**：基于 `git status --porcelain=v1 -z` 仅捕获任务前后实际变动文件，避免大仓库全盘扫描；
  - **锁外计算与真正惰性归档**：归档仅在全局锁内做 O(1) 不可变引用拷贝，符号正则提取、Diff 格式化与取消时的报告写盘全部在锁外执行，且取消期间保留写锁/会话占位直至后台彻底停止；
  - **三池隔离 + 事件驱动等待**：拆分 `control` / `dispatch` / `wait` 线程池，等待层基于 `Condition` 事件驱动唤醒（零轮询空转）；
  - **批量缓冲日志 & Windows `dsh.cmd` 自动去壳**：`.jsonl` 采用 64KB 缓冲与节流刷盘；Windows 下自动解析标准 Electron 包装脚本直启目标可执行文件，省去中间 `cmd.exe` 层。
- **旁路代码审查与排错维护**：
  - `dsh_changes`：零模型开销，按 `task_id` 返回改动文件、增删行数、多语言符号摘要（Python/GDScript、Rust、JS/TS/Vue/Svelte、Go、Java/Kotlin/C#/Swift/Scala、C/C++、Ruby、PHP、Lua、Shell、SQL）与语言感知的公开 API / 持久化 / 疑似重写（`rewritten`）标记，内置 EOL 归一化与 hunk 所属符号标注，或按 `path` / `symbol` 精准切片提取局部 diff（含大 hunk 与整文件新增）；
  - `dsh_manage(action="trace")`：渐进式有界读取 `.jsonl` 高信号轨迹（`tail` / `outline`，工具参数优先保留 `description` 并为 `tool/call` 配对 `ok` 状态，不含思考链与结果体，不受运行期轮询冷却限制）；
  - `dsh_manage(action="compact")`：通过原生 `session/query` 向空闲存活会话执行 `/compact`。
- **严格单写互斥 + 只读并发**：同一时刻最多允许 **1 个修改任务**占用工作区写锁；期间可自由并发任意数量的 `mode="read-only"` 或 `role="recon"` / `role="verify"` 任务。
- **类型化校验与原地交互**：参数/类型/枚举错误返回标准 JSON-RPC `-32602`，运行期错误返回 `isError: true` 并附带可执行下一步建议；支持 `dsh_approve` / `dsh_answer` 原地处理审批与提问挂起。

---

## 环境要求

- **Python** 3.11+
- **DeepSeek Harness (`dsh`)** 已安装并位于 `PATH` 中（或通过 `--dsh-bin` 显式指定；已针对 `dsh 0.3.0-rc.2` 实机验证）
- **Git**（用于工作区根定位与增量变更摘要；非 Git 目录亦可运行，仅跳过 Git 级兜底 diff）
- **模型 API 凭据**：按 `dsh` 规范保存在本地 `$DSH_HOME/.credentials.yaml`（默认 `~/.dsh/.credentials.yaml`）中。

---

## 快速开始

### 1. 克隆仓库

```bash
git clone https://github.com/xxxSnack/dsh-subagent.git
cd dsh-subagent
```

### 2. 配置 MCP 客户端（stdio 默认模式）

在 Antigravity / Cursor / Claude Desktop / Codex 等客户端的 `mcp_config.json` 中添加：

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

### 3. 可选：Streamable HTTP + SSE 保活模式

适用于希望彻底摆脱 stdio 客户端固定超时的长任务场景：

```bash
python -u mcp_server.py --transport http --host 127.0.0.1 --port 0 --endpoint-file ./logs/endpoint.json
```

服务端会将 `{url, token, pid, transport}` 以 `0600` 权限写入 `endpoint.json`：
- `GET /health`：返回本地健康状态 JSON；
- `POST /mcp`：强制校验 `Authorization: Bearer <token>`（缺失或错误返回 HTTP `401`），对长耗时工具（`dsh_run`、`dsh_wait`、`dsh_approve`/`dsh_answer`）自动以 `text/event-stream` 保活推送进度与最终结果。

### 4. 命令行参数一览

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--dsh-bin` | 自动探测 `PATH` | 显式指定 `dsh` 可执行文件路径 |
| `--log-dir` | `./logs` | `.jsonl` 事件流、`.report.md` 正文与 `.stderr.log` 输出目录 |
| `--log-max-age-days` | `7` | 日志与孤立会话绑定最大保留天数（环境变量 `DSH_LOG_MAX_AGE_DAYS`，`0` 表示不限制） |
| `--log-max-mb` | `200` | 日志目录最大总容量 MB（环境变量 `DSH_LOG_MAX_MB`，`0` 表示不限制） |
| `--log-max-files` | `200` | 日志/孤立会话绑定最大保留文件数（环境变量 `DSH_LOG_MAX_FILES`，`0` 表示不限制） |
| `--repo-root` | 当前工作目录 | 默认工作区根目录（传入外部 `cwd` 时自动按目标目录探测 Git 根） |
| `--idle-ttl` | `600.0` | 空闲温进程保留秒数（标准回退模式下上限 `MAX_WARM_WORKERS=4`） |
| `--poll-cooldown` | `120.0` | 运行中任务重复 `dsh_manage list/status` 的冷却秒数 |
| `--progress-interval` | `25.0` | `dsh_run` / `dsh_wait` 发送 `notifications/progress` 心跳间隔秒数 |
| `--transport` | `stdio` | 传输模式：`stdio`（默认）或 `http`（本地 Streamable HTTP + SSE） |
| `--host` | `127.0.0.1` | HTTP 模式监听地址 |
| `--port` | `0` | HTTP 模式监听端口（`0` 由操作系统自动分配） |
| `--token` | 自动生成 | HTTP 模式 Bearer 令牌；省略时使用 `secrets.token_urlsafe(32)` 生成 |
| `--endpoint-file` | 无 | HTTP 模式写入连接信息的 JSON 路径（`0600` 权限） |
| `--sse-keepalive-sec` | `15.0` | HTTP SSE `: keep-alive` 心跳间隔秒数 |
| `--sse-delay-sec` | `10.0` | 普通工具升级为 SSE 流前的等待秒数 |
| `--no-companion` | `false` | 禁用单进程多会话 companion 模式，强制使用标准独立 `sdk-preset` 进程 |

---

## MCP 工具一览

服务提供 **8 个工具**。

| 工具 | 用途 |
| --- | --- |
| `dsh_run` | 同步运行或续跑单个任务，阻塞至完成、失败、交互挂起或超时（`stdio` 模式仅限 ≤ 2 分钟极短任务；HTTP/SSE 模式可直接使用） |
| `dsh_spawn` | 异步后台拉起任务并立即返回 `task_id` / `session_id`（用于并发与 `stdio` 长任务：常规 5–10 分钟 / 大型 15–20 分钟宿主定时器等待唤醒后查 `status`） |
| `dsh_wait` | 阻塞等待一个或多个后台任务（`wait_all=false` 等任一，`true` 等全部；遇审批/提问提前返回；**仅限 ≤ 2 分钟极短任务或 HTTP/SSE 模式**） |
| `dsh_models` | 无参数，查询启用的供应商、模型、默认值和各模型的推理等级 |
| `dsh_changes` | 零模型开销的旁路代码验收：`detail="summary"` 返回文件与符号摘要，`detail="diff"` 按 `path`/`symbol` 提取局部补丁 |
| `dsh_approve` | 响应 `status=needs_approval` 的权限审批挂起（`allow` / `reject` / `cancel`） |
| `dsh_answer` | 响应 `status=needs_input` 的子代理提问挂起 |
| `dsh_manage` | 任务管理与维护：`list`、`status`、`cancel`、`cancel_all`、`metrics`、`trace`（有界 `.jsonl` 轨迹，`tail`/`outline`）、`compact`（原生 `/compact`） |

---

## 运行模式（`agent_mode`）与思考强度（`reasoning_effort`）

运行模式独立于模型。推理强度由所选模型的 `reasoningEfforts` 限定。

| `agent_mode` | 定位与适用场景 |
| --- | --- |
| **`minimal`**（默认） | 日常纯编码、定位修 Bug、本地仓库操作主力 |
| **`standard`** | 需要查外部文档、调用 Skills 或使用网络搜索时显式指定 |
| **`ptc`** | 特种批处理：仅用于 50+ 文件批量改造、大体积日志过滤与数据聚合；**会话中途禁止切换权限 `mode`** |

### 选择供应商和模型

[`models.json`](models.json) 是唯一模型配置来源。以下为随仓库提供的初始配置，当前生效值可调用 `dsh_models({})` 查询。

| provider | model | 允许的 reasoning_effort | 默认 |
| --- | --- | --- | --- |
| opencode-go | deepseek-v4.1-flash | low、max | low（默认模型） |
| open-design | deepseek-v4.1-flash-1214 | low、max | low |
| open-design | kimi-k3.2-flash-eco | low、medium、high | low |
| open-design | kimi-k3.2-flash | low、medium、high | high |

`dsh_run` 和 `dsh_spawn` 都接受独立的 `provider` 和 `model`。例如：

```json
{
  "task": "Review the cache invalidation logic and report risks in English.",
  "mode": "read-only",
  "provider": "open-design",
  "model": "kimi-k3.2-flash",
  "reasoning_effort": "medium"
}
```

用户明确指定的选项必须通过工具参数传入。省略两个 ID 时新会话使用默认组合，只传一个 ID 时必须能唯一确定组合。不支持的等级、禁用的模型和歧义组合在派发前拒绝，禁止自动换模型或降级。续跑继承原组合和等级，可改为该模型允许的另一等级。换供应商或模型请新建会话。

> 同一 `session_id` 续跑时不允许切换 `agent_mode`（`session_id` 已内嵌模式标识），更换模式请新建会话。

---

## 并发与安全边界

- **单写互斥 + 只读并发**：
  - `role="recon"`（调研）与 `role="verify"`（验收）默认不占用工作区写锁，可与 1 个 `implement` 写任务及任意多个 `read-only` 任务安全并发；
  - 写任务取消期间继续保留写锁与会话占位直至底层进程/会话彻底停止，避免新写任务与未停稳的旧任务撞车。
- **权限与安全前提**：
  - 默认 `mode="danger-full-access"` 是为避免 Windows 沙箱 ACL 反复中断，前提是运行在可信本地环境并配合安全网 / 提示词路径约束及 `dsh_changes` 事后核对；如需严格沙箱隔离，请显式传 `mode="read-only"` 或 `mode="workspace-write"`（配合 `add_dirs`）。
  - HTTP 模式默认仅绑定回环地址 `127.0.0.1` 并强制 Bearer Token 鉴权，端点文件权限为 `0600`，请勿将其暴露到公网。
  - 自动注入 `DSH_SUBAGENT_ACTIVE=1` 阻止子代理递归调用自身；**严禁在任何配置或提示词中写入明文 API Key**。

---

## 项目结构与自定义模型

```text
dsh-subagent/
├── mcp_server.py                  # MCP 服务端主程序（纯 Python 标准库）
├── dsh_companion.mjs              # v2 单进程多会话伴生插件（纯 Node.js 内置模块）
├── all_presets.yml                # v2 合并预设补丁（minimal / standard / ptc）
├── models.json                    # 供应商、模型、默认值与推理等级
├── model_config.py                # 目录校验、模型选择与 Harness 补丁生成
├── sdk_subagent.yml               # SDK 轻量启动补丁（关闭桌面无关插件与启动等待）
├── minimal.yml                    # 标准回退模式：minimal 预设
├── standard.yml                   # 标准回退模式：standard 预设（含 fs-search / skill / web）
├── ptc.yml                        # 标准回退模式：ptc 批处理预设
├── test_mcp_server.py             # 零依赖单元测试套件（内置 Mock DSH 进程）
└── DeepSeek子代理MCP接口手册.md    # 详细接口协议参考
```

### 自定义配置

1. 编辑 `models.json`。也可用环境变量 `DSH_MODELS_CONFIG` 指向另一份完整 JSON 文件，启动时只读取选中的一份。文件缺失、重复 ID 或默认组合不可用时会报错。
2. 在 `providers` 下按供应商 ID 配置 `apiKeyEnv`，自定义接口可设置 `api` 与 `baseURL`。凭据存入 Harness 本地凭据库，配置中仅写环境变量名。供应商或模型可用 `"enabled": false` 停用。
3. 在 `models` 中用真实模型 ID 作为键，设置 `name`、`contextWindow`、`maxTokens`、`input` 和非空 `reasoningEfforts`。例如只开放低档时写 `"reasoningEfforts": ["low"], "defaultEffort": "low"`。省略 `defaultEffort` 时取第一项，显式默认值必须在列表内。
4. 顶层 `default` 指定默认 `provider` 和 `model`。保存后重启 MCP 并刷新客户端工具列表。初始化指令、工具参数和临时 Harness 补丁均从同一份配置生成。无需改动桌面端 profile。

会话选择保存在日志目录的 `sessions/` 中。重启后续跑会按当前配置重新校验。旧会话缺少绑定文件时请新建会话。

---

## 运行测试

项目内置零外部依赖单元测试（不消耗真实模型 Token）：

```bash
python -m unittest discover -s . -p "test_*.py" -v
```

完整覆盖：JSON-RPC 握手与 `initialize.instructions`、单写互斥与 `recon`/`verify` 并发、取消期写锁预留与锁外报告写盘、锁外 `dsh_changes` 与真正惰性归档缓存、v2 单进程多会话 companion 并发/单会话取消/自动回退、`dsh.cmd` 去壳、增量 Git 工作区 diff、审批/提问续跑、Token 细分遥测、`trace` 有界轨迹、`compact`、`-32602` 参数校验，以及本地 Streamable HTTP + Bearer 鉴权 + SSE Keep-Alive 流式传输。

---

## 许可证

[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)
