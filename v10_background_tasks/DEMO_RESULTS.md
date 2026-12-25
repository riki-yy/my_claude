# V10 验证记录

## 自动测试

环境：Windows，Python 3.12，复用现有 `v09_task_system/.venv/Scripts/python.exe`，在 `v10_background_tasks/` 执行 `-m pytest -q -rs`。

新增 `tests/test_background.py` 共 19 个测试：同步回归、即时返回、Worker 线程内 Popen、主线程继续、三个真实命令并发、并发上限与名额释放、异常和退出码、超时部分输出、工作目录和环境、输出截断、竞争收集、XML 转义、当前轮结束与下一轮交付、Checkpoint 失败重试、Checkpoint 后确认前中断、权限和参数、线程创建失败、Session 绑定、MicroCompact 占位保护、显式路由、延迟确认不丢新结果、孤立后台 Tool Use 的 Fake Recovery。部分场景在同一测试中组合验证。

初版后台机制验证：**299 passed, 2 skipped in 10.61s**，其中后台专项测试 **19 passed**。V09 复制过来的 280 个回归测试全部通过。

两个原有符号链接测试因 Windows 缺少创建链接权限（WinError 1314）跳过，不能视为通过。未执行 Linux/macOS 实机测试。

## Ctrl+C 退出清理验证

新增 `tests/test_background_shutdown.py`，专项结果 **11 passed in 8.35s**，不调用模型 API。

本轮最终完整回归结果：**310 passed, 2 skipped in 15.57s**。两个跳过项仍为上述 Windows 符号链接权限测试。

- 真实创建 Shell、Python 父进程、子进程和孙进程，命令原本睡眠 60 秒；shutdown 提前终止整树并等待 Worker，核对每个 PID 均已退出。
- 检查临时输出文件、Windows Job 句柄已关闭，退出码与 failed / `BACKGROUND_SHUTDOWN` 状态已保存到内存。
- 验证 Popen 启动中退出、Worker 尚未启动命令时退出、关闭后拒绝新任务、重复 shutdown、已完成结果不被改写。
- 模拟某个进程清理失败，确认其他进程仍会尝试终止，所有进程的终止尝试先于主线程 join。
- 在输入与 LLM 请求位置注入 KeyboardInterrupt，走真实 CLI 退出路径；模拟中断 Checkpoint 失败，确认仍先清理后台资源。
- 确认全部管理器先关闭提交，清理期间忽略重复 SIGINT，处理完恢复原 Handler；单个管理器异常不会阻断其他管理器清理。
- 额外启动独立 Python CLI 进程，通过 `_thread.interrupt_main()` 触发主线程 KeyboardInterrupt，确认整个 Runtime 以退出码 0 结束，后代进程均已终止。未模拟人工键盘按键或控制台广播信号。

当前受限环境中，taskkill 实际返回 `Access denied`。沙箱外测试申请的自动审批超时，未执行。实现改用自己持有的 Windows Job Object 后，真实进程树清理在原受限环境中通过，不依赖提权。taskkill 作为备用路径，其拒绝时的错误报告与 Shell 兜底由独立测试验证；本轮未重新验证 taskkill 成功路径。

本轮没有重新运行真实 API Demo；下述 API 记录是初版后台机制的实际历史结果。退出清理不增加 LLM 请求，也不增加任务持久化恢复。

## 真实 API Demo

命令：在 V10 目录，使用上述解释器运行 `demo_background.py`。该脚本使用根 `.env` 的现有配置，不输出密钥、不修改配置。产物存放在被 Git 忽略的 `demo_runs/`。Demo 使用真实模型、真实 Tool Use、真实子进程、真实 State Checkpoint；为了聚焦该功能，关闭完成后的 Memory Extract。没有模拟 API。

2026-12-25 实测通过；模型 `deepseek-ai/DeepSeek-V4-Flash`。

证据目录：`demo_runs/20261225T082302498195Z/`，包含 `results.json`、`events.jsonl`、`state.json`、工作目录和 Session 任务目录。

| 场景 | 实际结果 |
|---|---|
| 同步 Bash | 2 轮模型请求；输出 `V10_SYNC_OK`，exit_code=0，未创建后台任务 |
| 后台启动 + 主线程工作 | 2 轮；模型调用后台 Bash 和 read_file；读取 `V10_MAIN_THREAD_OK`，当前轮结束时后台仍 running |
| 完成事件 | Demo 放行命令后完成；Messages 未被 Worker 修改，也没有自动发起 LLM 请求 |
| 下一次用户输入 | 1 轮；模型从通知报告 `bg_01f9b694a8a54203a6c62e2c0357aee9`、`<result>&V10_BG_OK`、exit_code=0 |
| 后台失败提交 | 2 轮；返回 Started，原始占位结果未改写 |
| 失败通知 | 下一次用户输入 1 轮；报告 `bg_b937ab9cd47b4f86bd75d662c4b26880`、`V10_FAILURE_OUTPUT`、exit_code=7、`SHELL_NONZERO_EXIT` |

Demo 总用时约 36.5 秒，包括网络和模型推理时间。后台启动那一整轮约 13.4 秒，包含两次 API 请求，不能解释为命令提交耗时；Worker 即时返回另有事件屏障单元测试。Demo 命令通过 release 文件控制完成，验证当前轮结束不依赖命令完成。

另验证 XML 输出为 `&lt;result&gt;&amp;V10_BG_OK`、Started Tool Result 原样保留、结果只消费一次、State 可加载且工具配对合法。API 和命令的原始执行记录保留在上述证据目录中。

## 未验证范围

Linux/macOS 实机进程组清理、人工控制台按键广播、硬退出后的 OS 子进程行为、后台进程重启恢复、磁盘耗尽压力测试均未验证。后台重启恢复本身不在本版本支持范围。真实 API Demo 不覆盖 Memory Extract；自动测试保留对应原有测试。两个符号链接测试未执行，原因如上。
