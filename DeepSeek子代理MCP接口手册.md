# DeepSeek 子代理 MCP 接口手册

仅大规模任务按 [dsh-delegate](../../.agents/skills/dsh-delegate/SKILL.md) 委派。服务端入口为 `tools/dsh/mcp_server.py`，配置见[多机器环境与辅助模型委派](多机器环境与辅助模型委派.md)。下文列出接口默认值。项目调用显式传 `timeout_sec=180`，超时后取消未完成任务并汇报。

## 1. 八个工具速览

| 工具 | 用途 |
| --- | --- |
| `dsh_models` | 无参数，返回 `default` 和已启用的 `models`，每项含 `provider`、`model`、`reasoning_efforts`、`default_effort` |
| `dsh_run` | 同步运行或续跑单个任务（`stdio` 模式仅限预计 ≤ 2 分钟极短任务；HTTP/SSE 模式可直接阻塞调用） |
| `dsh_spawn` | 异步拉起后台任务（用于并发与 `stdio` 长任务；派发后挂 5–10 / 15–20 分钟宿主定时器等待唤醒，再查 `status`） |
| `dsh_wait` | 阻塞等待后台任务完成或触发交互（**仅限预计 ≤ 2 分钟极短任务或 HTTP/SSE 模式**） |
| `dsh_changes` | 零模型开销的旁路代码变更摘要与局部 diff 查询 |
| `dsh_approve` | 响应权限审批挂起（`needs_approval`） |
| `dsh_answer` | 响应子代理提问挂起（`needs_input`） |
| `dsh_manage` | 管理后台任务与查看遥测指标（`list`、`status`、`cancel`、`cancel_all`、`metrics`） |

## 2. 派发参数、权限继承与单写互斥锁

- **共用参数**：
  - `task`（必填英文指令）、`label`（可选简短标签）、`cwd`（工作目录，默认仓库根目录）；
  - `mode`：可选 `read-only`、`workspace-write`、`danger-full-access`（不会自动升级权限）；
  - `agent_mode` 可选 `minimal`（默认）、`standard`、`ptc`。续跑沿用原模式。
  - `provider` 和 `model` 使用 `dsh_models` 返回的原始 ID。用户指定时按要求设置参数，不能只写在任务描述中。新会话省略两项使用默认组合，只传一项时组合必须唯一。
  - `reasoning_effort` 严格匹配该组合允许的等级，省略时使用模型默认值。工具的公共枚举为所有启用模型的并集，各组合由 Schema 和服务端校验。无效组合不会启动任务。
  - 续跑继承供应商、模型及等级，只允许调整等级。报告头的 `provider`、`model`、`effort` 标识本次派发参数。配置及示例见 [README](README.md#选择供应商和模型)。
  - `role`：角色预设，包括 `recon`（锁定 `read-only`）、`implement`（默认 `workspace-write`）、`verify`（默认 `read-only`）。传入 `role` 时服务端自动追加英文思考/汇报约束；不传时 `task` 原样转发；
  - `add_dirs`：额外可写目录列表，仅在 `workspace-write` 下生效，传入 `[]` 可撤销；
  - `session_id`：续跑同一会话时传入（须等上一轮结束），同一会话每轮都会生成新的 `task_id`。
- **`dsh_run` 专用参数**：`timeout_sec` 范围 10–900 秒（默认 900）；`max_final_chars` 默认 0 表示不截断，设为正数时限制返回正文长度（完整正文仍保存在 `.report.md`）。
- **权限继承规则**：新任务若未指定 `mode` 和 `role`，默认使用 `workspace-write`；续跑时省略权限或目录会沿用已缓存配置；若服务重启或缓存失效，未知会话默认按 `read-only` 处理（建议显式指定）。修改权限或目录会重启子进程并恢复会话。
- **严格单写互斥锁**：同一时刻整个服务端最多允许 **1 个**修改任务处于活动状态（包括 `running`、`needs_approval`、`needs_input`）。在该修改任务结束前，再次派发修改任务会被立即拒绝；期间允许并发派发任意数量的 `read-only` 只读任务。

## 3. 等待、旁路审查、交互与管理协议

- **阻塞等待（`dsh_wait`）**：
  - **超时约束**：`stdio` 模式下客户端单次调用通常约 3 分钟硬超时，仅预计 ≤ 2 分钟的极短任务或 HTTP/SSE 模式才允许直接使用 `dsh_wait`；编码/调研/测试等长任务应使用 `dsh_spawn` 并挂宿主定时器（常规 5–10 分钟 / 大型 15–20 分钟），醒来后调用 `dsh_manage(action="status")` 收取结果。
  - `task_ids` 为必填非空数组（未知或已过期 ID 会报错）；`timeout_sec` 范围 180–900 秒（默认 900）；
  - `wait_all` 默认 `false`（任一任务结束即返回），设为 `true` 时等待全部结束；两种模式下只要遇到审批或提问都会立即提前返回，超时仅中止本次等待而不会杀掉任务；
  - 客户端请求携带 `_meta.progressToken` 时，`dsh_run` 与 `dsh_wait` 每 25 秒推送一次 `notifications/progress` 轻量心跳；
  - 返回末行固定为 `[dsh] pending_task_ids=[...]`，下一轮只需继续等待该数组及交互恢复后的任务 ID，为空数组时停止等待。
- **旁路审查（`dsh_changes`）**：
  - 写任务结束后补查仓库内 Git 跟踪及未忽略的新文件。`source=workspace` 表示期间观察到的变化，可能含并发编辑。忽略文件、仓库外目录和取消任务需另行核对。大文件或二进制文件可能只有路径。
  - 活动任务与已归档任务（最多保留 128 条 / 1 小时）均可查询；`task_id` 必填；
  - `detail` 默认为 `summary`（返回改动文件、增删行数、多语言符号变更（Python/GDScript、Rust、JS/TS/Vue/Svelte、Go、Java/Kotlin/C#/Swift/Scala、C/C++、Ruby、PHP、Lua、Shell、SQL）、是否触及持久化或公开 API，并在旧文件 ≥30 行且删除占比 ≥80% 时标记 `rewritten: true`），工作区 diff 自动做 CRLF/LF 归一化并标注 hunk 所属声明；设为 `diff` 时可配合 `path`、`symbol`（按函数/类/变量/信号名做符号级切片，覆盖大 hunk 与整文件新增）与 `max_chars`（默认 12000，0 表示不截断）提取局部变更。
- **挂起交互（`dsh_approve` / `dsh_answer`）**：
  - 遇到 `needs_approval` 或 `needs_input` 时先请用户确认，再按报告中的 `request_id` 调用对应接口原地续跑；
  - `dsh_approve` 的 `decision` 可选 `allow`、`reject`、`cancel`；`dsh_answer` 传入 `answers=[{"id":"q1","selected":["A"],"custom":"..."}]`（或设 `cancelled=true` 取消）；
  - 两者的 `wait` 参数默认 `true`（等待上限 900 秒）；若同时处理多个挂起任务，请设 `wait=false`，全部处理后再统一调用 `dsh_wait`。
- **任务管理与冷却保护（`dsh_manage`）**：
  - 支持 `list`（查看活动任务的 `phase`、读写与重复读次数、改动文件数及 `usage`）、`status`（查询当前或已归档任务报告）、`cancel`（取消指定任务，不会回滚已写入文件）、`cancel_all`（取消全部活动任务）、`metrics`（查看 control/dispatch/wait 三类线程池活跃数、`max_queue_wait_ms` 及写锁状态）、`trace`（有界读取 `.jsonl` 高信号轨迹 `tail`/`outline`，工具参数优先保留 `description` 并为 `tool/call` 配对 `ok` 状态，不含思考链与结果体，不受冷却限制）；
  - **防轮询冷却**：任务处于 `running` 状态时，连续调用 `list` 或对同一运行中任务连续调用 `status` 会触发 120 秒冷却（`stdio` 模式提示挂 5–15 分钟宿主定时器等待唤醒后查 `status` 或使用 `trace`，`http` 模式提示改用阻塞式 `dsh_wait`）；终态查询、`cancel`、`cancel_all`、`trace` 和 `metrics` 永不受冷却限制；
  - 客户端发送 `notifications/cancelled` 取消等待中的 `dsh_run` 时会一并取消关联任务；取消 `dsh_wait` 时只会中止等待。

## 4. 报告元数据与进程回收

- **元数据首行字段**：`task_id`、`status`、`phase`、`session_id`、`elapsed_sec`、`last_event_age_sec`、`mode`、`steps`、`tool_calls`、读写统计（`read`/`write`/`files_modified`）、Token 细分（`tokens`/`uncached_in`/`cache_read`/`out`/`peak_ctx`/`compactions`）、原始日志 `log=.jsonl`、干净正文 `report=.report.md`。
- **缓存与回收**：服务端每 60 秒清理一次空闲超过 600 秒的进程（最多保留 4 个温进程）；内存中的归档结果与变更快照最多保留 128 条或 1 小时，服务重启后清空。磁盘上的 `.jsonl`/`.report.md`/`.stderr.log` 与孤立 `sessions/*.json` 按保留策略自动 GC（默认 `--log-max-age-days=7`、`--log-max-mb=200`、`--log-max-files=200`，均支持同名环境变量 `DSH_LOG_MAX_*` 覆盖，`0` 表示不限制；活跃 worker 与会话始终受保护）。临时补丁与子进程 `TEMP`/`TMP` 集中收口于惰性目录 `dsh_sub_<pid>_*`，退出时清理并在启动时回收死 PID 孤儿。
