# Baton

[English](README.md) · [简体中文](README.zh-CN.md) · [MIT](LICENSE) · [v0.18.0](https://github.com/ASPRING-sys/baton/tree/v0.18.0)

**一个任务，多家 AI 接力完成。**

Baton 让你已经在用的编程智能体在独立的 Git 工作树里并行开发。一个智能体额度耗尽时，另一个可以接着它的进度继续做。

## 一次真实的接力

在开发内存 SQL 引擎的测试中，Codex 用完了额度。DeepSeek 在同一份工作区里接手了未完成的代码。

```text
Codex     ── 编写代码 ── 额度耗尽
                          │ 保留 1,327 行未完成代码
DeepSeek                  └── 接手开发 ── 101/101 项测试通过
```

[查看测试经过和适用范围](docs/zh-CN/benchmarks.md)

## Baton 负责什么

- **选择模型**。在一份本地配置中注册模型和命令行工具。
- **并行开发**。智能体可以拆分独立任务，在各自的工作树中验证改动。
- **中途接力**。接班人继承任务树、已保存的工作和 Baton 日志。
- **合入前审查**。先看改动和 Token 消耗，再决定是否合入。

Windows 原生运行，无需 WSL 或 tmux。也支持 macOS 和 Linux。

## 快速上手

准备好 Python 3.12 及以上版本和 Git，至少登录一个受支持的编程 CLI。

```sh
python -m pip install git+https://github.com/ASPRING-sys/baton.git
cd my-project
baton pool
baton chat
```

如果只安装了 Codex，先执行 `baton config --enable-codex` 允许调度。
如果列表为空，请[检查安装和登录状态](docs/zh-CN/getting-started.md)。

### 在终端里使用

进入 `baton chat` 后，可以直接这样描述任务。

> 修复导入失败的测试，跑一下相关用例，然后把改动给我看。

| 对话命令 | 用途 |
| --- | --- |
| `/pool` | 查看可用模型和冷却状态 |
| `/swap 2` | 切换到列表中的第 2 个模型 |
| `/tree` · `/report` | 查看进度、改动和用量 |
| `/finalize` | 合入基础分支，清理本次已合入的工作树 |

只执行一轮时，也可以直接运行 `baton run "修复导入失败的测试"`。

<a id="native-mcp-server-integration"></a>

### 在现有编程助手里使用

运行 `baton setup`，给检测到的宿主安装 Root 技能。也可以[通过 MCP 接入](docs/zh-CN/getting-started.md#mcp)。

在原来的聊天框里说“用 Baton 完成这个任务”，当前宿主就可以负责调度。
如果希望在宿主退出或额度耗尽后自动接管，请提前[启用后台监控](docs/zh-CN/handoff.md)。
监控本身不会再启动一份当前智能体。

## 能省多少额度？

一次三模块对照测试中，两种方案都通过了全部 18 项隐藏测试。
Baton 让**主力模型的 Token 用量下降了 71%**，总 Token 用量下降了 8%。
未命中缓存的输入量有所增加。[查看完整数据和测试条件](docs/zh-CN/benchmarks.md)。

## 使用指南

| 想做什么 | 文档 |
| --- | --- |
| 安装 CLI 或接入 IDE | [上手指南](docs/zh-CN/getting-started.md) |
| 选择路由策略、查看用量 | [配置与计量](docs/zh-CN/configuration.md) |
| 添加工具、升级模型 | [统一注册表](docs/zh-CN/registry.md) |
| 额度耗尽或宿主退出后继续任务 | [换帅与后台接管](docs/zh-CN/handoff.md) |
| 查找命令和参数 | [命令速查](docs/zh-CN/cli-reference.md) |
| 理解任务树、隔离与合并检查 | [运行架构](docs/zh-CN/architecture.md) |
| 查看实测数据 | [对照测试](docs/zh-CN/benchmarks.md) |
| 生成和校验媒体文件 | [多媒体工具](docs/zh-CN/multimodal.md) |
| 定位失败原因、恢复工作 | [故障排查](docs/zh-CN/troubleshooting.md) |

## 致谢与许可

感谢[这些项目](docs/zh-CN/architecture.md#credits)提供的设计启发。Baton 采用 [MIT 许可证](LICENSE)。
