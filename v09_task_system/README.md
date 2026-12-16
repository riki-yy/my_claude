# V09：Persistent Task System & Recovery

V09 从 `v08_memory_system/` 复制 Runtime、Memory 模块、requirements 和测试，增量实现持久化任务与恢复；可以独立安装运行，不依赖跨版本核心包。本次 V09 开发没有修改 V01～V08、根 `.env`、`.env.example` 或 `PLAN.md`，没有创建 Git Commit。

开发顺序由用户主动调整：原 PLAN 的 V09 是单 Agent 软件工程闭环，本版本优先实现 Task System。原 PLAN 中的软件工程闭环及其他高级方向仍保留，后续版本的范围由用户另行决定。

设计参考：[learn-claude-code S10](https://github.com/shareAI-lab/learn-claude-code/blob/main/s10_task_system/README.zh.md)。增加 Session 隔离，按用户确认的设计仅为 `create_task` 增加原始 `tool_use_id` 幂等保护。

## 1. 解决的问题和变更范围

新增 `task_store.py`、`task_tools.py`，任务逐文件保存，支持依赖图、认领、完成、下游解锁及 Session 隔离。

修改 `agent.py` 的工具注册、System Prompt、State schema、Checkpoint、恢复和任务摘要展示；将原有工具生命周期提取成 `_run_tool_call`，普通执行与创建恢复共享相同的 Permission / PreToolUse / PostToolUse 流程，没有重写模型循环、API 客户端或工具分发。

删除 V09 中继承的 Todo 工具、Handler、全局列表、状态校验、Reminder、渲染、CLI/JSONL 专用分支、Checkpoint 同步、Resume 恢复与 Full Compact 专用注入。对应旧测试替换为 Task 和新恢复测试。九章节摘要的 Pending Tasks / Current Work 仍保留。

保留 Agent Loop、普通文件和 shell 工具、权限、Hooks、重试、Tool Result Budget、MicroCompact、Full Compact、压缩回滚和 Memory Pipeline。`memory_store.py` 与 V08 完全一致；`memory_pipeline.py` 仅删除 Extract Prompt 中的旧清单专用措辞。

## 2. 架构与文件

```text
agent.py: TOOLS + TOOL_HANDLERS + _execute_tool
  └─ task_tools.py: 六个 Handler，Runtime 注入 Session / 原始调用 ID
       └─ task_store.py: 校验、依赖、状态机、幂等查找与文件提交
            └─ .tasks/task_<8 hex>.json

state/<session_id>.json: messages / current_run / Memory cursor
logs/<session_id>.jsonl: 原有事件与统一工具摘要
```

Task JSON 是任务状态的唯一权威来源。没有第二份内存任务列表、State `task_ids`、执行记录目录或通用幂等框架。

新增文件：`task_store.py`、`task_tools.py`、`demo_cases.py`、三组 Task/Recovery 测试、本 README 和版本内 `.gitignore`。从 V08 复制后修改 `agent.py`、`memory_pipeline.py`、`tests/test_agent.py`、`tests/test_context_compact.py`；原样保留 `memory_store.py`、`requirements.txt`、`tests/test_memory.py`。没有复制 V08 运行数据、用户 Memory、日志、State 或业务文件。

## 3. Task JSON 示例

```json
{
  "id": "task_a1234567",
  "subject": "实现 API",
  "description": "实现并验证接口",
  "status": "pending",
  "owner": null,
  "blockedBy": ["task_b1234567"],
  "session_id": "runtime-session-id",
  "tool_use_id": "original-create-tool-use-id"
}
```

`session_id` 和 `tool_use_id` 来自 Runtime，不在模型工具输入 schema 中；模型自行传入会被拒绝。`tool_use_id` 只记录创建来源，后续认领/更新/完成不会改写它。

## 4. 持久化与创建幂等

创建先执行 `find_by_tool_use_id(session_id, tool_use_id)`。找到且 subject/description 相同就返回现有 Task 的当前状态；参数不同返回 `IDEMPOTENCY_CONFLICT`，不改原文件。description 缺省值与显式空字符串视为相同参数；不对 subject/description 作隐式归一化。

未找到时生成 `task_` + UUID 随机十六进制前 8 位。先以排他 `x` 模式写同目录临时文件并 flush/fsync，再用 `os.link` 排他、原子发布完整 JSON；目标已存在会重新生成 ID，不覆盖旧文件。更新仍使用临时文件和 `os.replace` 原子替换。失败不返回成功，临时文件在可捕获异常路径清理。

使用硬链接是为了同时满足最终文件不覆盖、发布原子性和无半截 JSON；目标文件系统须支持同目录硬链接。不会退化成可能覆盖目标的创建实现。突然断电的目录持久性不在本版本保证范围内。

幂等键是当前 Session 的原始工具调用 ID，不是跨模型请求的业务键。模型重新生成新 ID 时，即使标题相同也可以创建新任务；恢复必须优先处理 messages 中原调用。只对 `create_task` 实现这套机制，其他 Task 工具不要求提供调用 ID。

## 5. Session 隔离

所有 Session 共用 `.tasks/`；`list_tasks(session_id)` 每次读取文件并仅返回当前 Session 的任务。get/update/claim/complete 和每条依赖均验证归属。知道另一个 Session 的 ID 也不能读取或修改其任务，不实现跨 Session 接管。

恢复只依赖 `state["session_id"]` 找任务；任务不保存进 Checkpoint。TaskStore 成功写任务后，由普通 Tool Result 记录触发一次 Session Checkpoint，不另加任务专用 State 保存。

## 6. 六个工具

| 工具 | 模型参数 | 成功结果（JSON） |
|---|---|---|
| `create_task` | subject 必填，description 默认 `""` | 完整 Task，包含生成 ID |
| `update_task` | task_id、addBlockedBy 数组 | 完整 Task |
| `list_tasks` | 无 | id、subject、status、owner、blockedBy、未完成依赖摘要数组 |
| `get_task` | task_id | 完整 Task，含 description |
| `claim_task` | task_id，owner 默认 `"agent"` | 完整 Task，in_progress |
| `complete_task` | task_id，owner 默认 `"agent"` | 完整 Task，另含 unlocked Task 数组 |

错误沿用 Runtime 的 `(文本, is_error, error_code)`；普通业务校验为 `TASK_ERROR`，创建冲突为 `IDEMPOTENCY_CONFLICT`，文件操作异常为 `TOOL_EXECUTION_ERROR`。没有删除工具或第七个 can_start 工具。

## 7. 依赖与状态机

先创建所有任务，再添加依赖。目标必须 pending 且无人认领；检查目标和依赖存在、Session 一致、无自依赖、无循环。重复添加不产生重复边，整次校验通过后再落盘。

```text
pending --claim_task(owner)--> in_progress --complete_task(same owner)--> completed
```

`incomplete_dependencies` / `can_start` 是内部检查方法。依赖没有 completed、缺失或损坏时不能认领。完成后比较当前 Session 中完成前后的可执行任务，返回刚解锁的直接下游。重复完成同一 owner 的 completed 任务安全返回，unlocked 为空，不重复报告解锁；不引入额外工具调用幂等键。

## 8. State 与 Checkpoint 新规则

State 使用 `schema_version=2`，保留 session_id、messages、current_run、interruption_info、last_memory_message_index、updated_at。只允许已知字段；V08 schema 或额外字段显式报错，不静默丢弃或迁移。

删除四阶段 interruption 标记及其逐阶段完整写盘。`interruption_info` 仅为 null 或 `{"reason":"user_interrupt"}`，不再推断执行位置。

| 时机 | 保存内容 |
|---|---|
| CLI 新 Session | 初始 State |
| 用户消息追加 | messages + running Run |
| 完整 Assistant 响应 | 全部 Tool Use 或最终回复，先于任何工具执行 |
| 每个工具结果追加 | 当个 Tool Result；最后一个结果同时推进 round |
| Run 正常结束/失败 | 终态 |
| Ctrl+C | interrupted + 中断原因 |

沿用同目录临时文件 + fsync + `os.replace`，失败保留旧 State。API Retry 不单独保存。Compact 提交和 Memory cursor 提交仍保留其原有必要 Checkpoint。

## 9. Resume 与未知结果

`--resume state/<session_id>.json` 先校验结构和 Tool Use/Tool Result 协议，恢复同一个 Run ID 与 round。

已记录 Tool Result 的调用不再执行。对末尾批次逐个补齐缺失结果：

1. 原 `create_task` 经相同 Hooks 和权限流程重新执行，沿用原 session_id / tool_use_id；已有 Task 直接返回，结果追加后立即 Checkpoint。未授权不能视为成功。
2. 顺序执行时，第一个无结果的其他工具可能已经产生副作用。补充 `INTERRUPTED_TOOL_OUTCOME_UNKNOWN` 错误结果并要求模型检查相关实际状态，不盲目重放、不声明成功或失败。
3. 后续未执行的普通调用补充 `TOOL_NOT_EXECUTED_AFTER_INTERRUPTION`。后续缺失创建调用也走安全重放及权限检查。

补齐合法 Anthropic 消息配对，再继续模型请求。已保存最终 Assistant 文本但未提交 Run completed 时，直接提交完成，不再次调用主模型。恢复过程中的结果也逐个保存，二次中断仍可继续。

## 10. Compact 与 Memory

保留九章节摘要及压缩失败回滚，不将 Task JSON 永久加入每轮上下文，也不在 Full Compact 中注入任务存储快照。模型通过 list/get 获取最新事实，压缩不改变 TaskStore。

保留 Recall、Extract、Store、Consolidate、Memory cursor 与 cursor Checkpoint；Resume 不重新 Recall 的既有边界不变。Task 进度属于短期执行事实，Memory 不承担任务持久化。

## 11. 安装与运行

使用 Python 3.12，确保 `python` 命令指向该版本，不要求虚拟环境。在仓库根目录准备共享 `.env`，然后执行：

```powershell
cd v09_task_system
python -m pip install -r requirements.txt
python agent.py
python agent.py --resume state/<session_id>.json
python -m pytest tests -q -p no:cacheprovider
python demo_cases.py
```

macOS/Linux 若使用 `python3.12` 命令，将上述命令中的 `python` 替换为 `python3.12`。仍读取仓库根 `.env` 的 `ANTHROPIC_API_KEY`、`MODEL_ID`、可选 `ANTHROPIC_BASE_URL`，不更改现有配置约定。CLI 的 shell 工具沿用宿主 shell，命令需符合当前系统；自动测试改用便携的 Python 子进程命令。

## 12. 自动测试实际记录

2026-12-16，Windows，Python 3.12.14，pytest 9.2.0：

| 阶段 | 实际结果 |
|---|---|
| 直接复制 V08 的初始基线 | 278 passed / 7 failed |
| 修正 V09 测试的平台假设 | 283 passed / 2 skipped |
| 阶段一：Task 核心及工具 | 302 passed / 2 skipped |
| 阶段二：替换旧清单及集成 | 278 passed / 2 skipped |
| 阶段三：恢复和完整回归 | 281 passed / 2 skipped，最终运行 7.62s |

初始失败为两个符号链接权限测试、四个 POSIX shell 命令测试和一个路径分隔符断言。只修改 V09 的测试可移植性；本机缺少符号链接权限，两个测试标记明确 skip，未声称在此环境通过。旧功能专用测试和四阶段恢复测试随功能删除/替换，因此阶段数量不同。

新增验证包含：创建/唯一 ID/碰撞/重启读取/字段校验/写入失败、两 Session 隔离、所有 ID 访问边界、依赖约束/环/重复边/缺失文件、状态转换/owner/解锁、六工具集成、Compact 后状态、Resume 查询、创建重复及冲突、两种创建崩溃边界、恢复重新检查权限、多工具已完成不重放、未知副作用不重放、逐结果保存、Retry 不写盘和已持久化最终回复直接完成。

## 13. 真实 API Demo

运行 `demo_cases.py` 使用根 `.env` 的真实 Anthropic-compatible API。每次输出独立 `demo_runs/<UTC timestamp>/results.json`，保留 State、JSONL、Memory 与三案例共用的 `.tasks/`，便于复核，不把预期写成实测结果。Demo 只允许 Task 工具，普通文件/shell 工具通过原权限规则拒绝。

2026-12-16 18:26:58～18:31:07（Asia/Shanghai），根配置模型 `deepseek-ai/DeepSeek-V4-Flash` 的实际结果：

| 真实案例 | 实测 |
|---|---|
| 三任务依赖 | PASS：三个独立 JSON、两条依赖、提前认领失败、两次下游解锁、最终全部完成 |
| 双 Session 隔离 | PASS：共享目录、各自列表、A 重新加载后查询、四种跨 Session ID 操作全部拒绝 |
| 中断后恢复 | PASS：已有任务 in_progress，第三个创建落盘后中断；原调用重放返回原 Task，原 Run 继续，三个任务全部完成且无重复 |

详细 Session/Task ID 见 [DEMO_RESULTS.md](DEMO_RESULTS.md)，原始报告为 [results.json](demo_runs/20261216T102658Z/results.json)。自动化测试中的 Fake Model 和故障注入不冒充真实 API 测试。Case 3 使用真实模型发出的创建调用，在 Task 落盘后由 Hook 注入 KeyboardInterrupt，重新加载 State/TaskStore 后调用 Resume；这模拟主动中断边界，没有声称做了操作系统强制 kill 或断电测试。

## 14. 开发与调试记录

先确认 V08 结构和现有工作区改动，再复制必要文件，未复制用户运行数据。宿主初始没有 Python 命令，使用本地 uv 安装 Python 3.12.14 并创建 V09 独立虚拟环境，依赖按原 requirements 安装。

严格先跑复制后的基线，记录平台失败并修正版本内测试。每阶段测试通过后进入下一阶段。测试曾暴露 SimpleNamespace 类型的模型块不能直接 `.get()`，集成断言改用原 Runtime `_value`；没有因此修改业务行为。恢复测试由依赖 phase 的断言改为基于持久化消息配对及故障注入的行为检查。

最终校验对 V01～V08 的文件做前后 SHA-256 比较；根配置约定和用户已有变更均保留。没有自动提交、开发下一版本或增加 SubAgent/MCP/Workflow/Plugin 抽象。

2026-12-17 提交前清理：通过会话中的原始工具参数及 Memory Store 事件，确认 `schema.sql`、四个任务、该手动测试 Session 的 State/日志和两个生成的 Memory 均来自同一次手动测试，并清理这些临时产物及其 Memory 索引。正式测试与 `demo_runs/20261216T102658Z/` 的原始验收证据保留。V01～V08 的 130 个文件仍与开发开始时的快照一致；工作区相对 Git HEAD 已有的 V02 README、V08 Memory 等差异不属于本次 V09 改动，未清理或恢复。

## 15. 已知限制

- 单 Runtime 顺序执行，无多进程认领锁；同 Session 并发创建不在幂等保证范围内。
- 创建幂等扫描当前目录，复杂度随任务文件数增长；不增加数据库或独立执行日志。
- 共享目录中损坏的 Task JSON 使列表/创建扫描保守失败，需要检查文件，不静默忽略数据损坏。
- Task 发布需要文件系统硬链接支持；不保证突然断电的目录项持久性。进程强制终止可能留下点号临时文件，但不会将其列为 Task。
- 普通工具及其他 Task 工具的未知结果需模型检查实际状态；本版本不提供通用自动对账或执行重放框架。
- 模型新生成的 tool_use_id 不等价于原业务请求；Runtime 不按标题去重。
- owner 是当前单 Agent 工具参数，不是多 Agent 身份认证体系。
- Task 与 State 是独立提交；创建跨文件窗口用原调用 ID 解决，其他未知结果按保守协议处理。
- V08 Memory 的模型 JSON 输出不确定性、无多进程锁、Consolidate 窄窗口等限制继承；核心机制未扩展。
- 两个符号链接回归测试在本机因权限跳过；其他平台和突然断电未实测。

## 16. 为什么需要下一版本

本版本确立了可恢复的任务事实，但不会自动提供完整软件工程验收闭环、并发协作或业务级重复请求识别。原 PLAN 的高级方向仍有独立价值，下一版本应由实际需求确定。本轮到此停止。

建议提交信息：`feat(v09): add persistent session tasks and create-task recovery idempotency`
