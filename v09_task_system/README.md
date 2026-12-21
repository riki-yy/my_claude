# V09：Persistent Task System & Recovery

V09 从 `v08_memory_system/` 复制 Runtime、Memory 模块、requirements 和测试，增量实现持久化任务与恢复；可以独立安装运行，不依赖跨版本核心包。本次 V09 开发没有修改 V01～V08、根 `.env`、`.env.example` 或 `PLAN.md`，没有创建 Git Commit。

开发顺序由用户主动调整：原 PLAN 的 V09 是单 Agent 软件工程闭环，本版本优先实现 Task System。原 PLAN 中的软件工程闭环及其他高级方向仍保留，后续版本的范围由用户另行决定。

设计参考：[learn-claude-code S10](https://github.com/shareAI-lab/learn-claude-code/blob/main/s10_task_system/README.zh.md)。V09 的任务记录用于持久化规划、状态、负责人和依赖。创建任务只写入一条规划记录，实际工作由 Agent 按计划使用相应工具完成。

## 1. 解决的问题和变更范围

新增 `task_store.py`、`task_tools.py`，任务逐文件保存，支持依赖图、认领、完成、下游解锁及 Session 隔离。

修改 `agent.py` 的工具注册、System Prompt、State schema、Checkpoint、恢复和任务摘要展示；将原有工具生命周期提取成 `_run_tool_call`，执行工具时继续使用相同的 Permission / PreToolUse / PostToolUse 流程，没有重写模型循环、API 客户端或工具分发。

删除 V09 中继承的 Todo 工具、Handler、全局列表、状态校验、Reminder、渲染、CLI/JSONL 专用分支、Checkpoint 同步、Resume 恢复与 Full Compact 专用注入。对应旧测试替换为 Task 和新恢复测试。九章节摘要的 Pending Tasks / Current Work 仍保留。

保留 Agent Loop、普通文件和 shell 工具、权限、Hooks、重试、Tool Result Budget、MicroCompact、Full Compact、压缩回滚和 Memory Pipeline。`memory_store.py` 与 V08 完全一致；`memory_pipeline.py` 仅删除 Extract Prompt 中的旧清单专用措辞。

## 2. 架构与文件

```text
agent.py: TOOLS + TOOL_HANDLERS + _execute_tool
  └─ task_tools.py: 六个 Handler，复用 Runtime 绑定的 TaskStore
       └─ task_store.py: 校验、依赖、状态机与文件提交
            └─ tasks/<session_id>/task_<8 hex>.json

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
  "blockedBy": ["task_b1234567"]
}
```

Task JSON 只包含以上六个字段。Session State 继续保存 `session_id`，Anthropic 消息、Hooks 和日志继续使用工具调用 ID 来关联调用与结果。

## 4. 持久化

每次 `create_task` 生成一条新任务，即使标题和描述相同。ID 仍采用 `task_` 加 UUID 随机十六进制前 8 位。创建时先以排他 `x` 模式写入同目录临时文件并 flush/fsync，再以 `os.link` 排他发布完整 JSON。ID 冲突时重新生成，更新使用临时文件和 `os.replace` 原子替换。目标文件系统需支持同目录硬链接。

## 5. Session 目录隔离

Runtime 的 `TASKS_ROOT` 默认为 V09 目录下的 `tasks/`。创建或恢复 Session 时，根据 State 中的 `session_id` 解析 `task_dir = TASKS_ROOT / session_id` 并初始化目录。六个工具共用绑定该目录的 TaskStore 实例。工具参数沿用原 schema，Session ID 和任务目录由 Runtime 决定。工具缺少绑定时返回错误。

`list_tasks()` 只扫描绑定目录，`get_task(task_id)` 直接读取同目录的合法任务文件。更新、认领、完成和依赖检查都以该目录为边界，其他 Session 的任务 ID 返回不存在。恢复时继续使用原 Session 目录，Session State 不需要保存 `task_ids`。

旧版扁平 `.tasks/` 和包含旧字段的八字段 JSON 与新 TaskStore 不兼容。旧用户任务、State 和 Demo 数据保留，Runtime 只从 `tasks/<session_id>/` 读取六字段任务。使用旧 State 恢复会话仍可读取原消息，但旧任务不会自动出现在新目录。本次不自动迁移。

## 6. 六个工具

| 工具 | 模型参数 | 成功结果（JSON） |
|---|---|---|
| `create_task` | subject 必填，description 默认 `""` | 完整 Task，包含生成 ID |
| `update_task` | task_id、addBlockedBy 数组 | 完整 Task |
| `list_tasks` | 无 | id、subject、status、owner、blockedBy、未完成依赖摘要数组 |
| `get_task` | task_id | 完整 Task，含 description |
| `claim_task` | task_id，owner 默认 `"agent"` | 完整 Task，in_progress |
| `complete_task` | task_id，owner 默认 `"agent"` | 完整 Task，另含 unlocked Task 数组 |

错误沿用 Runtime 的 `(文本, is_error, error_code)`；普通业务校验为 `TASK_ERROR`，未由 TaskStore 转换的执行异常为 `TOOL_EXECUTION_ERROR`。没有删除工具或第七个 can_start 工具。

## 7. 依赖与状态机

先创建所有任务，再添加依赖。目标必须 pending 且无人认领；检查目标和依赖存在、Session 一致、无自依赖、无循环。重复添加不产生重复边，整次校验通过后再落盘。

```text
pending --claim_task(owner)--> in_progress --complete_task(same owner)--> completed
```

`incomplete_dependencies` / `can_start` 是内部检查方法。依赖没有 completed、缺失或损坏时不能认领。完成后比较当前 Session 中完成前后的可执行任务，返回刚解锁的直接下游。重复完成同一 owner 的 completed 任务安全返回，unlocked 为空。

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

1. 第一个没有结果的调用可能已产生副作用。补充 `INTERRUPTED_TOOL_OUTCOME_UNKNOWN` 错误结果，要求模型先核实相关状态。
2. 若未知调用是 `create_task`，错误会明确提示模型先用 `list_tasks` 检查当前已持久化的任务，再决定是否需要创建。
3. 后续调用按顺序执行语义补充 `TOOL_NOT_EXECUTED_AFTER_INTERRUPTION`。恢复过程只补结果，不执行这些工具。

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
| 初版 V09：恢复和完整回归 | 281 passed / 2 skipped，最终运行 7.62s |
| 本次 Session 目录调整 | 277 passed / 2 skipped，最终运行 7.95s |

初始失败为两个符号链接权限测试、四个 POSIX shell 命令测试和一个路径分隔符断言。只修改 V09 的测试可移植性；本机缺少符号链接权限，两个测试标记明确 skip，未声称在此环境通过。旧功能专用测试和四阶段恢复测试随功能删除/替换，因此阶段数量不同。

本次验证覆盖六字段 JSON、Session 目录和六工具隔离、非法 ID、缺少绑定时的行为、同标题新建、旧 JSON 兼容边界，以及已保存和未保存工具结果的恢复。原有依赖、状态机、原子写入、Checkpoint、CLI、Hooks、API Retry、Compact 和 Memory 回归继续执行。

## 13. 真实 API Demo

`demo_cases.py` 使用根 `.env` 的 Anthropic-compatible API，每次输出 `demo_runs/<UTC timestamp>/results.json`，并保留 State、JSONL、Memory 与各 Session 独立的 `tasks/<session_id>/`。依赖案例检查提前认领失败和解锁。隔离案例通过真实模型调用检查两个列表及跨 Session 访问。恢复案例在真实模型的第三次创建落盘后注入 KeyboardInterrupt，验证结果按未知处理，模型查询任务并继续同一 Run。

本次真实模型验收的依赖、Session 隔离和持久化恢复三项均通过。恢复返回未知结果，模型用 `list_tasks` 找到已落盘的三个任务并继续，未重复执行原创建调用。两版实测分别记录在 [DEMO_RESULTS.md](DEMO_RESULTS.md)，本次 [原始结果](demo_runs/20261221T084433Z/results.json) 可在本地复核。历史 [20261216T102658Z 的结果](demo_runs/20261216T102658Z/results.json)仍使用原扁平任务目录和旧恢复行为。

## 14. 开发与调试记录

先确认 V08 结构和现有工作区改动，再复制必要文件，未复制用户运行数据。宿主初始没有 Python 命令，使用本地 uv 安装 Python 3.12.14 并创建 V09 独立虚拟环境，依赖按原 requirements 安装。

严格先跑复制后的基线，记录平台失败并修正版本内测试。每阶段测试通过后进入下一阶段。测试曾暴露 SimpleNamespace 类型的模型块不能直接 `.get()`，集成断言改用原 Runtime `_value`；没有因此修改业务行为。恢复测试由依赖 phase 的断言改为基于持久化消息配对及故障注入的行为检查。

最终校验对 V01～V08 的文件做前后 SHA-256 比较；根配置约定和用户已有变更均保留。没有自动提交、开发下一版本或增加 SubAgent/MCP/Workflow/Plugin 抽象。

2026-12-17 提交前清理：通过会话中的原始工具参数及 Memory Store 事件，确认 `schema.sql`、四个任务、该手动测试 Session 的 State/日志和两个生成的 Memory 均来自同一次手动测试，并清理这些临时产物及其 Memory 索引。正式测试与 `demo_runs/20261216T102658Z/` 的原始验收证据保留。V01～V08 的 130 个文件仍与开发开始时的快照一致；工作区相对 Git HEAD 已有的 V02 README、V08 Memory 等差异不属于本次 V09 改动，未清理或恢复。

## 15. 已知限制

- 单 Runtime 顺序执行，跨进程认领没有加锁。
- 列表与下游解锁只扫描本 Session 的任务文件。目录中存在损坏文件时，列表会报告错误。
- Task 发布需要文件系统硬链接支持；不保证突然断电的目录项持久性。进程强制终止可能留下点号临时文件，但不会将其列为 Task。
- 普通工具及其他 Task 工具的未知结果需模型检查实际状态；本版本不提供通用自动对账或执行重放框架。
- 创建不做语义去重。极端中断后，如果模型未识别已存在的任务，再创建就可能重复。
- owner 是当前单 Agent 工具参数，不是多 Agent 身份认证体系。
- Task 与 State 独立提交。创建写入但结果未记录时，恢复依赖任务列表核查。
- V08 Memory 的模型 JSON 输出不确定性、无多进程锁、Consolidate 窄窗口等限制继承；核心机制未扩展。
- 两个符号链接回归测试在本机因权限跳过；其他平台和突然断电未实测。

## 16. 为什么需要下一版本

本版本确立了可恢复的任务事实，但不会自动提供完整软件工程验收闭环、并发协作或业务级重复请求识别。原 PLAN 的高级方向仍有独立价值，下一版本应由实际需求确定。本轮到此停止。

建议提交信息：`refactor(v09): bind task stores to session directories`
