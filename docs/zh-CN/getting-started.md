[Baton](../../README.zh-CN.md) · [English](../en/getting-started.md)

# 上手指南

准备好 Python 3.12 及以上版本和 Git。登录一个编程 CLI，然后在项目目录中运行以下命令。新目录默认会自动初始化 Git。

```sh
python -m pip install git+https://github.com/ASPRING-sys/baton.git
cd my-project
baton doctor
baton pool
```

发现命令只能确认可执行文件和本地配置。请在运行 Baton 的用户账号与终端环境下完成登录，另行确认可用额度。

| 工具 | 准备工作 |
| --- | --- |
| DSH NEXT | 安装桌面应用并登录。两款 DeepSeek 模型共用同一个程序。 |
| Antigravity | 从 [Antigravity](https://antigravity.google) 安装 `agy`，新开终端运行 `agy login`。`antigravity` 指向该宿主，`gemini` 指向独立的 Gemini CLI。 |
| Codex | 安装 CLI，运行 `codex login`，再用 `baton config --enable-codex` 允许自动调度。 |
| Claude Code、Qwen Code、Kimi Code | 安装并登录 `claude`、`qwen` 或 `kimi`。 |

## 第一个任务

交互使用 `baton chat`。只执行一轮可用 `baton run "修复导入失败的测试"`。也可用 `--commander` 指定 `baton pool` 中的注册 ID。没有账号时，运行 `baton demo` 查看模拟任务。

| 输入 | 效果 |
| --- | --- |
| `/pool` | 打印带编号的本机可用 AI 列表与实时冷却状态 |
| `/swap 3` | 直接切到 `/pool` 里的第 3 号模型（后面可加 `fast` / `balanced` / `deep` / `extreme` 调思考深度） |
| `/tree` · `/report` | 查看任务进度、改了哪些文件、每个模型花了多少 Token |
| `/finalize` | 确认合入基础分支后，自动清理本次已合入的工作树和临时分支 |

`baton tree` 按父节点分组显示子任务。`baton tree --json` 和对话中的 `/tree` 保留原有 JSON 顺序。

Commander 直接写入的文件会在成功退出后通过 Git 差异检查，并提交到隔离的 Root 工作树。项目测试需要单独执行。遇到已有的未提交修改，先检查并处理这些文件，再继续。

先审查结果，再执行 `/finalize`。项目测试与合并失败的处理方式见[验证与恢复](troubleshooting.md)。

## 从现有编程助手发起任务

执行 `baton setup`，把 Root 技能安装到检测到的技能目录。也可用 `--skill-dir <目录>` 指定位置。让宿主使用 Baton 后，在仓库里运行 `baton session` 核对任务。宿主可以直接担任 Root，无需重复启动 CLI 会话。存在可验证的 Codex 活跃轮次（`CODEX_THREAD_ID`）或显式传入长生命周期 `--host-pid` 时，`baton init-run` 与 `atree_init_run` 默认启用[无人值守接管](handoff.md)（`--no-daemon` / `daemon: false` 关闭，`--daemon` / `daemon: true` 为严格模式）；手动 `daemon start` 和 `daemon watch` 仍需显式启用接管。

只安装或刷新技能可用 `baton setup --skills-only`，它不会改模型配置或注册 MCP。默认检查 `~/.agents/skills`、`~/.codex/skills`、`~/.claude/skills` 以及 [Antigravity 共享目录](https://antigravity.google/docs/skills/?tab=ide) `~/.gemini/config/skills`。其他宿主可用 `--skill-dir` 指定技能目录。

升级后首次启动新版 CLI 时，Baton 会更新已安装的托管副本，包括通过新版 setup 登记的自定义目录。识别到原版 `agent-tree-root` 后，先写入 `baton-root`，再把旧入口改名为 `SKILL.md.baton-backup`。手工修改的内容会保留并提示。设置 `BATON_SKILL_AUTO_SYNC=0` 可关闭自动同步。若宿主缓存技能，请新开对话或重新加载。

在已有 Baton 任务里，可直接说“合入，打上 v1.2.3 标签，推送并发布 Release”。宿主需已加载新版技能或能调用下方的 MCP 工具。只说“合入”时不会打标或发布。

## MCP

可以！Baton 内置了 MCP Server，可以直接挂进 Antigravity、Claude Code、Codex 或 Cursor：

```json
{ "mcpServers": { "baton": { "command": "baton", "args": ["mcp", "--repo", "."] } } }
```

运行 `baton setup --install-mcp` 可一键为 Antigravity 写好配置；Claude Code 用户执行 `claude mcp add baton -- baton mcp --repo .` 即可。

客户端从项目目录外启动时，请把 `--repo` 的值换成项目绝对路径。Baton 在本机调度，各智能体仍可能按自身配置向服务商发送代码和提示词。
