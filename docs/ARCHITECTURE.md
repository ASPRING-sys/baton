# Baton 维护者架构图 · v0.19.0

[使用指南](zh-CN/architecture.md) · [运行协议](PROTOCOL.md) · [命令](zh-CN/cli-reference.md)

## 一次任务怎么走

1. CLI 和 MCP 将参数交给 `TreeRuntime`。对话由 `CommanderSession` 组织回合。宿主里的 Root 直接使用当前会话，监控进程只观察归属和失败信号。
2. `state_machine.py` 校验节点状态、深度和写入范围。`store/sqlite_store.py` 在事务中保存节点和事件。进程管理由 `supervisor/` 负责，Git 操作集中在 `worktree/git_manager.py`。
3. 子节点提交到独立工作树。合并到父缓冲区前检查路径、保存父提交，再试合并和验证。Git 操作与 SQLite 不能共享事务，未完成的试合并会阻止最终合入，恢复时根据保存点处理。
4. `reports.py` 为 CLI 和 MCP 提供同一份自检、待裁决事件、变更和就绪判断。报告是快照，执行时仍由运行时复查。诊断使用公开配置，不能输出完整命令和环境变量。
5. 用户授权后，CLI、对话和 MCP 经 `finalization.py` 发起合入。发布步骤由 `delivery.py` 记录，恢复时先核对已有结果。合入默认清理已合入的工作树。

## 换帅如何避免重复执行

前台监控和独立进程共用 `relay.py` 的接管逻辑。先验证任务、Root 和代次，按父缓冲区、任务的顺序取锁，检查活跃写入和未完成合并。预检后复查归属，同一轮次只能创建一次接管记录。切换后由持有执行租约的会话继续工作。

接管记录只证明归属已改变。接班宿主仍可能拒绝工具调用。遇到无界面模式无法确认的请求，保留当前 Root 和检查点，检查任务日志后再决定如何恢复。详见[换帅与恢复](zh-CN/handoff.md)。

## 接口边界与升级注意事项

- 交互入口为 CLI、对话和 MCP。原有本地页面、配套服务和演示命令已移除。旧会话文件仍可读取，新握手只写当前字段。
- 先用 `baton report --json` 查看待裁决事件，获得用户明确决定后用 [`baton resolve`](zh-CN/cli-reference.md) 记录。同一事件只能处理一次，未解决事件继续阻止合入。
- Root 指引以包内 `src/baton/skills/baton-root/SKILL.md` 为唯一模板。安装器从注册表填入目标，源码和发行包使用相同内容。
- 模型名称、能力和默认路由由注册表与用户配置提供。新宿主若有独特的额度信号、流式用量或者进程协议，仍需实现相应解析和测试。当前专用逻辑包括 Codex 和 agy 的额度来源，以及 DSH 的逐步预算检查。

## 审计后仍需关注

| 边界 | 风险 | 验证位置 |
| --- | --- | --- |
| 执行与恢复 | `supervisor/runner.py` 仍同时协调进程、存储与 Git。修改锁顺序可能造成交接和合并互等。 | `test_e2e_hardening.py`、`test_root_supervision.py` |
| 宿主与调度 | 真实额度、进程退出和工具拒绝是不同信号。模拟测试无法覆盖各宿主的所有版本。 | `test_daemon.py`、`test_detached.py`、`test_takeover.py` |
| 发布与安装 | 只在源码目录运行可能漏掉包内资源缺失。 | `test_distribution.py`、`test_skill_sync.py` |
| 测试隔离 | Windows 清理遗留 Git 锁前会检查全机 Git 进程。其他仓库的 Git 活动也可能让清理暂缓。 | `test_worktree_manager.py`、`test_e2e_hardening.py` |
