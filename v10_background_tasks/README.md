# V10 Background Tasks

V10 从 V09 复制源码和测试，增量加入普通 Bash 命令的后台执行。参考 [learn-claude-code S11](https://github.com/shareAI-lab/learn-claude-code/blob/main/s11_background_tasks/README.zh.md)。V01～V09、六字段 Task 对象、Session 任务目录和原有 Fake Tool Result Recovery 均保留。没有 SubAgent，也没有创建 Git Commit。

## 运行

使用已经安装依赖的 `python`，进入版本目录后直接运行；不需要每次创建环境或安装依赖，缺包时先检查并向用户确认。

```powershell
cd v10_background_tasks
python agent.py
python -m pytest -q -rs
python demo_background.py
```

Windows、Linux/macOS 的当前运行入口统一为上述 `python` 命令。请先进入版本目录，仓库根目录没有 `agent.py`。CLI 沿用根 `.env` 的模型配置方式，不依赖其他版本的解释器路径或跨版本核心模块。历史测试环境与结果见 `DEMO_RESULTS.md`，本次仅调整文档中的运行方式，没有重跑测试或 Demo。

## 文件和职责

| 文件 | V10 的变化 |
|---|---|
| `agent.py` | Bash Schema / System Prompt、显式参数路由、Session 管理器绑定、请求前通知、Checkpoint、MicroCompact 保留启动占位结果、Ctrl+C 退出清理 |
| `background_manager.py` | BackgroundTask、并发限制、Worker / Popen、状态查询、两阶段结果交付、XML 通知、进程树与 shutdown 生命周期管理 |
| `tests/test_background.py` | 新增 19 个后台任务测试，包含真实子进程、并发和保存失败注入 |
| `tests/test_background_shutdown.py` | Ctrl+C、真实进程树终止、启动竞态、Worker / 临时文件 / Job 句柄释放、退出时错误处理测试 |
| `tests/conftest.py` | 在原有任务目录隔离之外，每个测试隔离内存管理器注册表 |
| `demo_background.py` | 真实 API 与真实命令 Demo；仅允许固定命令和读取 Demo 文件 |
| `DEMO_RESULTS.md` | 实测证据、测试结果和未验证范围 |
| `memory_store.py` / `memory_pipeline.py` | 从 V09 原样复制 |
| `task_store.py` / `task_tools.py` | 从 V09 原样复制；Task 六字段和 Session 隔离不变 |
| `requirements.txt` / `.gitignore` | 从 V09 原样复制 |
| 其余 `tests/*.py` | 从 V09 原样复制，继续执行原有回归测试 |

没有复制 V09 的 State、日志、Memory 或 Task 运行数据。V10 的运行数据保存在自己的版本目录中。

## 同步与后台

```python
bash(command="...", run_in_background=False)  # 默认
bash(command="...", run_in_background=True)
```

工具名仍为 `bash`，`command` 和 `timeout_seconds` 参数继续保留。`run_in_background` 必须是真正的布尔值，缺省为 False；字符串 `"true"` 等非法输入返回 `INVALID_TOOL_INPUT`。

| 模式 | 执行方式 | 立即返回的内容 | 默认超时 |
|---|---|---|---|
| 同步 | 主线程原有 `subprocess.run()` | 实际 stdout + stderr 和 exit_code，非零码为原有错误 Tool Result | 10 秒 |
| 后台 | daemon Worker 内 `subprocess.Popen()` | `[Background task bg_<uuid hex> started]` | 无默认超时 |

两种模式显式传入 `timeout_seconds` 时，沿用原有大于 0、至多 30 秒的校验范围。同步超时仍返回 `SHELL_TIMEOUT`，不会转为后台。后台超时保留部分输出和实际退出码，状态为 failed；不自动重试。

模型根据任务上下文决定是否显式启用后台。耗时依赖安装、构建、长测试或其他可独立命令可以后台；短命令、简单查看、后续必须依赖其结果的命令适合同步。Runtime 不匹配命令关键词，不强制某种命令后台运行。

## 调用流程

```text
Tool Use 持久化
  -> 原有 PreToolUse / Permission
  -> 原有 Tool Dispatcher 绑定 Session TaskStore + BackgroundManager
  -> Bash 参数校验
       false -> 原同步 Handler -> 真实 Tool Result
       true  -> BackgroundManager.start -> 立即返回 bg_id
  -> 原有 PostToolUse
  -> 原始 tool_use_id 对应的 Tool Result -> Checkpoint

每次主 Agent 请求 LLM 前（包括 API retry）
  -> 协议校验；收集已完成结果的快照
  -> 追加独立 user 文本通知
  -> Checkpoint 成功
  -> 确认消费该批结果
  -> 原有 Context Budget / Compact
  -> 请求 LLM
```

主循环开头先注入并保存，再进入上下文准备，因此通知也能进入有必要执行的 Full Compact。实际请求前再次检查完成结果，覆盖准备上下文及 API retry 期间完成的任务；有新增通知时重新执行上下文预算。

当前轮可以正常结束。Runtime 不因存在 running 任务而等待或 join Worker。CLI 等待用户输入期间 Worker 可以继续运行；完成事件仅更新管理器。Worker 不修改 Messages，不运行 Agent Loop，也不调用 LLM。下一次用户发起对话，Agent Loop 准备请求时再统一交付待通知结果。同一轮后续已有工具循环请求也可以交付已完成任务。

Memory 的 Recall / Extract 调用维持原有流程，后台通知只送入主 Agent 的对话上下文；后台完成事件本身不会触发这些调用。

## 管理器、并发和生命周期

每个进程按 `(session_id, workspace)` 复用 BackgroundManager，不能在每轮结束时重建。模型无法指定 Session，也无法通过参数绑定别的管理器。

`BackgroundTask` 为不可变快照，包含 bg_id、command、status、created_at、completed_at、output、exit_code 和 error。生命周期为：

```text
登记 running -> 启动 daemon Thread -> Popen -> 等待外部命令
  -> 收集输出 / 退出码 -> completed 或 failed -> ready
  -> 主线程追加通知并 Checkpoint -> acknowledge
```

先加锁登记，再启动线程。Thread 启动失败会撤销登记并返回工具执行错误；Popen、等待或输出阶段的异常会进入 failed，仍然生成完成通知。非零码使用 `SHELL_NONZERO_EXIT` 语义，保留实际码和输出。

内部数据结构：

- `tasks`：注册表，也保存终态对象及实际结果，因此不另设重复的 `results` 字典。
- `ready`：完成后等待通知的 bg_id 列表。
- `lock`：保护任务状态、终态结果与 ready 的一致更新，以及结果收集和确认。
- `workers` / `_processes`：保存 Worker 与活动进程句柄，供退出时先终止进程树，再等待线程回收。Windows 进程句柄另外关联当前 Runtime 拥有的 Job Object。
- `_closing`：退出标志，关闭新提交并让正在启动或等待子进程的 Worker 转入清理。

每个管理器默认最多同时运行 4 个后台任务，构造函数 `max_concurrent` 可配置。超过限制时返回清晰的 `BACKGROUND_ERROR`，不排队、不创建额外 Worker。任务完成即释放运行名额，无需先消费通知；已完成结果仍保留供查询。不同 Worker 可并行，执行子进程期间不持管理器锁。

Thread 仅负责调度外部命令，真正的 Shell 由 Popen 启动。固定工作目录与同步 Bash 相同，提交时复制父进程环境。stdout 和 stderr 分别写入临时磁盘文件，完成后按原有顺序拼接（stdout 在前，stderr 在后），输出统一换行；读取并保留至多 12,000 字符，超限加截断标记。无输出为 `(no output)`。不使用 PIPE 等待，避免子进程输出塞满管道或把无限输出放进内存。

Windows 使用 `CREATE_NO_WINDOW`，不打开可见终端；Popen 后立即将 Shell 绑定到 Runtime 自己创建的 Job Object，清理时使用 `TerminateJobObject` 终止整个 Job。Job 绑定不可用或终止失败时回退 `taskkill /T /F`，再尝试 `kill()` 兜底 Shell。进程树回退失败会明确报告错误，不会将仅杀掉 Shell 当作整树成功。POSIX 使用独立 session / process group，完成、超时或 shutdown 时通过 `killpg` 清理原进程组并回收 Shell。临时捕获文件和 Job 句柄在退出 Worker 前关闭。

内部查询接口：

```python
manager.get_status(bg_id)  # running / completed / failed；未知 ID 返回 None
manager.get_result(bg_id)  # 终态 BackgroundTask；运行中或未知返回 None
manager.list_tasks()      # 当前 Session 所有任务的不可变快照列表
manager.collect()         # 原子收集并消费已完成结果；再次调用不重复
manager.shutdown()        # 禁止新任务、终止进程树、等待 Worker；返回清理警告列表
```

参考 S11 沿用 Bash 参数扩展方式，没有新增模型查询工具。以上查询提供给 Runtime、测试和嵌入方；模型从启动结果获得 bg_id，从后续通知获得真实结果。没有新增或复用 V09 Task 工具存储后台执行状态。

## Tool Result 与通知

启动成功只表示提交成功，返回普通 Tool Result，不设置 `is_error=True`，沿用原始 tool_use_id：

```json
{"type":"tool_result","tool_use_id":"toolu_001","content":"[Background task bg_01f9b694a8a54203a6c62e2c0357aee9 started]"}
```

最终结果是另一条 `role=user`、`content=str` 的消息，不包含 Tool Use / Tool Result，也不复用 tool_use_id：

```xml
<task_notification>
Background task bg_01f9b694a8a54203a6c62e2c0357aee9 completed.

Command: "...python.exe" background_probe.py

Output:
&lt;result&gt;&amp;V10_BG_OK

Exit code: 0
</task_notification>
```

失败时 status 为 failed，包含实际 exit_code，另附 `Error: SHELL_NONZERO_EXIT: exit_code=7`、`SHELL_TIMEOUT` 或 `SHELL_EXECUTION_ERROR` 等诊断。无法取得退出码时明确写 `unknown`。

命令、输出和异常文本均执行 XML 转义，XML 1.0 不允许的字符替换为 U+FFFD，防止输出闭合通知标签。System Prompt 也将通知明确标记为命令数据。

原始 Started Tool Result 不回填、不替换；MicroCompact 和 Tool Result Budget 跳过它。Full Compact 仍按原有设计整体归纳旧历史，持久化历史中的启动结果从未被后台完成事件改写。

## Checkpoint 与 Recovery

沿用 V09 `schema_version=2`、原子 State 保存、Tool Use / Tool Result 配对与孤立调用补偿。后台任务状态来自独立管理器，不从 Messages 反推，不写为 Task JSON，不修改 Session Store。

Runtime 使用 `collect(acknowledge=False)` 获取稳定快照，追加通知并 Checkpoint 后，再按该批 bg_id 调用 `acknowledge`。保存失败则回滚本次追加，ready 保留以便重试。确认只删除这批 ID，不删除保存期间新完成的结果。若 Checkpoint 后、确认前中断，恢复时识别已存在的完全相同通知，确认而不重复追加。

如果后台命令已提交，但启动占位结果没有可靠保存，仍由原有 Recovery 补一条错误 Fake Tool Result，表示执行结果未知；不自动重放命令。同一进程内仍在管理器中的结果可以另外交付通知。已经落盘的通知随着 State 恢复，不会因加载 State 就无条件重放。

## Ctrl+C 导致 CLI 退出

CLI 在捕获 `KeyboardInterrupt` 后，先对全部已注册管理器关闭新提交，再逐个调用 `shutdown()`。这个顺序先于原有中断状态 Checkpoint，因此保存 State 失败也不会跳过后台清理。清理期间暂时忽略再次按下的 Ctrl+C，完成后恢复原 SIGINT Handler。

`shutdown()` 是幂等的，按以下顺序工作：

1. 设置 `_closing`，新任务返回明确错误。
2. 取得活动子进程与 Worker 的快照，不持任务锁执行 OS 操作。
3. 尽力终止所有已登记的 Shell 及后代进程树，再 join Worker，不等待命令自然完成。
4. 尚未启动 Popen 的 Worker 看到退出标志后不再启动命令；已经进入 Popen、尚未登记句柄的 Worker 在返回后登记句柄，并立即执行终止清理。
5. Worker 回收 Shell、收集可用输出及实际退出码，关闭临时文件与 Windows Job 句柄。受中断影响的 running 任务变为 failed，error 带 `BACKGROUND_SHUTDOWN`；原先已经完成的任务保持原状。
6. CLI 保存原有中断状态，输出 `Session interrupted.`，正常结束。清理不请求 LLM、不改写原始 Tool Result，也不在退出时交付通知。

单次 taskkill 最长等待 5 秒；终止后的 Shell 回收有 5 秒等待及 kill 后 1 秒兜底；批量进程终止后，全部 Worker 共享 10 秒 join 期限。这些等待用于资源回收，避免退出时等长命令自然结束。OS 拒绝终止、异常的 Popen 阻塞或 Worker 超出回收期限时，会输出明确的清理警告并尽力继续其他任务的清理。

本次只接入 **Ctrl+C 导致整个 CLI 退出** 的路径，没有新增 `/ps`、`/stop` 等命令，没有增加任务持久化恢复，也没有在每轮对话结束时 shutdown。嵌入方需要主动调用 `shutdown()` 管理自己创建的管理器。

## 已知限制

- 管理器、ready 和未交付输出仅存在当前 Python 进程内；重启不会恢复运行线程、任务状态或未交付结果。仅已经写入 Messages 并完成 Checkpoint 的通知可恢复。
- Ctrl+C 通过显式 shutdown 尽力终止后台任务，不依赖 daemon Thread；强制杀掉 Python、断电、关闭窗口以及其他退出方式不在本次接入范围。没有后台任务的持久化恢复。保持 CLI 开启才能在下一轮接收内存结果。
- 没有单任务取消命令、分布式队列、后台完成自动唤醒、跨进程协调、执行幂等或模型查询工具。主 Agent 的消息操作仍要求单线程顺序调用；同一 Session 不支持两个并行 Agent Loop。
- 默认并发限制是每个 Session 管理器的限制。管理器注册表和已完成结果在进程存活期间保留，长期嵌入应用需由调用方管理 Session 生命周期。
- 完成结果与通知都截断到输出上限；临时文件防止 RAM 无界增长，但命令运行期间磁盘输出没有总量配额。无限写入或无限运行的命令仍需调用方设置合理超时或外部资源限制。
- 后台默认没有超时，显式超时沿用原工具最大 30 秒范围；等待独立结果的任务应在后续用户轮次查看通知。
- 进程组清理不是沙箱。POSIX 另建 session 的子进程、Windows 绑定 Job 之前已经启动或脱离 Job 的进程不保证被清理。权限限制也可能阻止清理。Windows Job Object 已在当前受限环境下实测终止 Shell 与三层 Python 后代；taskkill 在该环境返回 Access denied，回退失败有明确诊断。其他系统的实际进程组行为未实测。
- 实际 API Demo 聚焦 Bash / 通知，关闭了 Memory Extract；完整单元测试仍包含 Memory 与 Compact 回归。Linux/macOS 实机、进程硬退出与磁盘耗尽压力场景未验证。

自动测试与真实 API 的详细证据见 [DEMO_RESULTS.md](DEMO_RESULTS.md)。
