# V09 真实 API 验收记录

## 历史记录：初版 V09

以下记录对应 2026-12-16 的共享任务目录和创建重放实现。原始验证数据保留，当前设计和实测见本文末尾。

执行时间：2026-12-16 18:26:58～18:31:07（Asia/Shanghai）。

命令：`v09_task_system/.venv/Scripts/python.exe v09_task_system/demo_cases.py`，退出码 0。

配置沿用根 `.env`，实际模型 `deepseek-ai/DeepSeek-V4-Flash`。三个案例均由真实模型发出工具调用，经原 Runtime 分发执行。未更改根配置、Permission 或 Memory 的生产实现。Demo 单独配置拒绝普通 workspace 工具，防止演示创建业务文件；Task 工具仍走统一权限和 Hooks。

原始证据目录：[demo_runs/20261216T102658Z](demo_runs/20261216T102658Z/)，含共享 `.tasks`、Session State、JSONL、Memory 和 [results.json](demo_runs/20261216T102658Z/results.json)。运行数据由版本内 `.gitignore` 排除，保留在本地供复核；可通过 `demo_cases.py` 重新生成。

## Case 1：依赖与解锁 — PASS

Session：`3460bf03-c035-45e0-af52-4d9ab3bec0a6`。

Run：`3ef78b10-4707-4b77-be11-f524bb44912a`，completed，11 轮。

创建的三个 Task：`task_7cc7f069`、`task_97981c37`、`task_e53b7354`。

脚本直接检查三个独立 JSON、API 依赖数据库表、测试依赖 API。JSONL 中存在下游任务提前 claim 的错误，随后两个 complete 结果各自报告下游解锁，最终三个任务全部 completed。

## Case 2：Session 隔离 — PASS

Session A：`5e2845fe-642c-452b-8f90-76a60e2367ab`，任务 `task_2d3362ed`。

Session B：`40b21944-756d-4ccc-a3d2-15154fab9e90`，任务 `task_c2ca29aa`。

两个 Session 的任务共存于同一个 TaskStore 目录。重新加载 A State 后，真实模型再次调用 list_tasks；随后分别尝试 get/update/claim/complete B 的 ID，四个操作均产生失败事件。脚本确认两个 Session 的任务列表和状态均保持原样。

## Case 3：创建窗口中断与恢复 — PASS

Session：`55eab778-a27d-403d-95d6-68f3e0c1fb50`。

原 Run ID：`807814cd-9199-432e-b51c-3abe09dba1aa`。

中断的原始创建调用 ID：`01a27e67495ea27f7e8ec22e05d400d8`，对应已落盘任务 `task_9bdcc688`。

真实模型先创建 A/B 并认领 A，再创建 C。PostToolUse Hook 在 C 的 Task JSON 提交后、Tool Result 追加前抛出 KeyboardInterrupt。脚本保存 interrupted State，确认三个任务存在且其中一个 in_progress，同时确认原调用没有结果。

重新读取 State、重新构建 TaskStore，调用 Resume；Runtime 沿用原调用 ID，create_task 找到 `task_9bdcc688` 并返回。真实模型继续查询和完成现有任务。恢复前后 Task ID 集合完全相同：

- `task_5ebafedd`
- `task_94fd562e`
- `task_9bdcc688`

最终三个任务全部 completed，Run ID 保持不变，持久化消息协议校验通过。

这是实际模型 + 确定性 KeyboardInterrupt 故障注入的恢复验收，没有模拟操作系统强制 kill 或断电。参数冲突、磁盘写失败、未授权恢复等分支由自动化故障测试验证，未标记为真实 API 故障验收。

## 自动测试与遗留限制

完整命令：`v09_task_system/.venv/Scripts/python.exe -m pytest v09_task_system/tests -q -p no:cacheprovider`。

最终实际输出：`281 passed, 2 skipped in 7.62s`。两个 skip 是本机缺少 Windows 符号链接权限的既有回归测试，未声称通过。

TaskStore 为顺序单 Runtime 设计，创建幂等仅覆盖同 Session 的原始 tool_use_id；新模型调用 ID 不承担业务去重。创建文件的原子排他发布需要支持硬链接的文件系统。完整限制见 README。

## Session 目录调整后的真实 API 验收

执行时间为 2026-12-21 08:44:33～08:48:18 UTC，模型为 `deepseek-ai/DeepSeek-V4-Flash`。从仓库根目录运行 `v09_task_system/.venv/Scripts/python.exe v09_task_system/demo_cases.py`，退出码为 0。证据目录包含四个独立 Session 任务目录，八个 Task JSON 的字段均为六字段格式。[原始结果](demo_runs/20261221T084433Z/results.json)

| 案例 | 实测结果 |
|---|---|
| 创建、依赖与解锁 | PASS。创建三个任务并建立两条依赖。提前认领被拒绝，完成前置任务后两次解锁，最终全部完成。 |
| Session 目录隔离 | PASS。两个 Session 的列表各只返回一个本地任务，恢复 A 后仍然如此。尝试用 B 的任务 ID 查询、更新、认领和完成均失败，两个目录的任务保持原状。 |
| 创建结果缺失后的恢复 | PASS。第三个任务落盘后注入 KeyboardInterrupt，原调用没有 Tool Result。恢复时补充未知结果和 `list_tasks` 提示，模型查询原任务并完成原 Run。三个任务 ID 完全一致，原创建调用只执行一次。 |

- 依赖案例 Session 为 `d08f4b0a-4d01-4e97-9870-f6be8942e4b9`。任务 ID 为 `task_5e138fe4`, `task_d7571774`, `task_f7174a6e`。
- 隔离案例 Session 分别为 `9738b83d-d9b1-48d2-8561-ffda9bb0bc59`, `f9433b06-585f-40a4-9e52-6bf88c759ad4`。任务 ID 分别为 `task_a54f25a0`, `task_f49b26bb`。
- 恢复案例 Session 为 `1e8ce8a6-c389-4a78-9f35-f1d02841b28e`，Run 为 `501e9c6a-3050-4591-ae57-c3270d3217ef`。中断的 Anthropic 调用 ID 为 `01a297c8516f3b31b168cdfaaf1e641a`，已落盘的任务为 `task_d7480093`。恢复后的消息配对校验通过。

中断通过 Hook 注入，验证的是任务文件已提交、Tool Result 尚未记录的窗口。自动回归最终结果为 `277 passed, 2 skipped in 7.95s`。两个跳过项为当前 Windows 环境缺少权限的符号链接测试。
