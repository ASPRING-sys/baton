# Baton

[English](README.md) · [简体中文](README.zh-CN.md) · [MIT](LICENSE) · [v0.18.0](https://github.com/ASPRING-sys/baton/tree/v0.18.0)

**省着用高阶额度，任务永不中断。**

Baton 把复杂任务从高阶主力模型**动态拆分并分层派发**给不同梯队的编程智能体，在各自隔离的 Git 工作树里用窄上下文并行完成实现与测试——让昂贵的高阶额度只花在架构规划与把关上；当某个模型额度耗尽时，再由其他模型无缝接力。

## 1. 动态分层派发 & Token 效率

单模型一把梭时，高阶模型要拖着整个仓库和几十轮调试日志不断滚大上下文；Baton 按任务复杂度动态拆包，把编码、测试和重复性工作下放给更合适的模型，每个子代理只加载窄范围文件与干净上下文：

```text
Root（高阶主力） ── 规划、拆分契约、门禁验收与合入
                     ├── 模块 A    ──► 匹配梯队模型（独立工作树 + 窄上下文）
                     ├── 模块 B    ──► 匹配梯队模型（独立工作树 + 窄上下文）
                     └── 批量/测试 ──► 轻量低价模型（保护高阶订阅 5 小时限额）
```

一次三模块对照实测（相同任务、相同高阶主力、18 项隐藏验收测试）：

| 指标 | 单高阶模型直出 | Baton 动态派发 | 变化 |
| --- | ---: | ---: | ---: |
| 隐藏测试通过率 | 18/18 | 18/18 | 质量持平 |
| 高阶主力模型消耗 | 185,037 tok | 52,870 tok | **下降 71%** |
| 总耗时 | 94.0 s | 72.4 s | **缩短 23%** |
| 总 Token 消耗 | 185,037 | 170,362 | **下降 8%** |

注：该组数据为单次对照实测，编排阶段会增加一定未命中缓存的启动输入。[查看完整数据和测试条件](docs/zh-CN/benchmarks.md)。

## 2. 额度耗尽，跨商无缝接力

即使某个模型做到一半还是撞了额度上限，接班模型也会继承完整的任务树、已保存的工作树提交和运行日志，直接接着往下做：

```text
Codex     ── 编写代码 ── 额度耗尽
                          │ 保留 1,327 行未完成代码
DeepSeek                  └── 接手开发 ── 101/101 项测试通过
```

[查看接力实测经过](docs/zh-CN/benchmarks.md)

## Baton 负责什么

- **动态分层派发**。高阶模型聚焦架构、拆任务与终审，按复杂度和计费模式把具体实现、测试和大批量样板派给最合适的模型（`smart_hybrid` 策略默认核心走订阅池、重复大批量任务走低价高缓存模型）。
- **隔离工作树与窄上下文**。每个子代理在独立 Git 工作树与隔离 Python/测试环境中运行，只看契约允许的文件，防止上下文膨胀和互踩代码。
- **跨商中途接力**。某个厂商触发冷却或宿主退出时，接班模型继承任务树、进度提交和日志继续推进。
- **合入前门禁与用量审计**。通过路径范围和测试门禁后再合入，并用 `baton report` 审查分模型 Token、缓存命中拆分与可选费用估算。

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

进入 `baton chat` 后，可以直接下发多模块任务：

> 重构解析器、补全边界测试，跑通测试套件后把改动和用量报告给我看。

| 对话命令 | 用途 |
| --- | --- |
| `/pool` | 查看可用模型、梯队与冷却状态 |
| `/swap 2` | 切换到列表中的第 2 个模型 |
| `/tree` · `/report` | 查看任务树分派、代码改动和分模型用量 |
| `/finalize` | 合入基础分支，清理本次已合入的工作树 |

只执行一轮时，也可以直接运行 `baton run "修复导入失败的测试"`。

<a id="native-mcp-server-integration"></a>

### 在现有编程助手里使用

运行 `baton setup`，给检测到的宿主安装 Root 技能。也可以[通过 MCP 接入](docs/zh-CN/getting-started.md#mcp)。

在原来的聊天框里说“用 Baton 完成这个任务”，当前宿主就可以负责调度。
如果希望在宿主退出或额度耗尽后自动接管，请提前[启用后台监控](docs/zh-CN/handoff.md)。
监控本身不会再启动一份当前智能体。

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
