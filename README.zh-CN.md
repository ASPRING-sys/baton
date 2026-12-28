[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://github.com/ASPRING-sys/baton"><img src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/Windows-原生支持（无需%20tmux%2FWSL）-0078D6?logo=windows&logoColor=white" alt="Windows 原生支持"></a>
  <a href="#"><img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux"></a>
  <a href="#native-mcp-server-integration"><img src="https://img.shields.io/badge/MCP-已支持-purple" alt="MCP 已支持"></a>
  <a href="#"><img src="https://img.shields.io/badge/version-0.17.0-orange" alt="Version: 0.17.0"></a>
</p>

# Baton

### 写代码写到一半 AI 没额度了？立刻把接力棒交给下一个 AI。

**Baton 把你电脑上已经付过费的 AI 编程工具——DeepSeek、Codex、Claude、Gemini 等——合成一支能在一个终端里干活的队伍。** 哪一个额度用完了，能力最相近的另一个 AI 当场接手半成品继续写；等原来的额度恢复了，它还会自动归队。

```text
D:\my-app> baton chat
[dsh/DeepSeek-V4-Pro:high] you> 帮我写一个带单元测试的 Markdown 转 HTML 命令行工具

... running codex/GPT-6.3-Astra:high
[Root Failover] codex:high -> dsh/deepseek-v4-pro:high (QUOTA_COOLDOWN)     <- 额度撞墙，同窗口原地换人
... running dsh/DeepSeek-V4-Pro:high
完成。3 个模块已合并，24/24 测试全绿。输入 /report 看详情，输入 /finalize 写入主分支。
```

---

## 这些场景你是不是很眼熟？

- 😤 代码改到一半，突然弹出 **“你的使用额度已用完，将于 16:19 重置”**，被迫停工干等。
- 💸 买了 **两三家 AI 会员**，平时却只能开一个用，另外几家的额度白白浪费。
- 🔥 最贵、最稀缺的**旗舰模型额度**，全花在了写样板代码、补单元测试这种杂活上。
- 💥 想同时开几个 AI 并行写代码，结果**互相覆盖文件、把仓库改得一团糟**。
- 🪟 搜了一圈多 Agent 工具，动不动就要 `tmux` 或 WSL，**Windows 上根本没法直接用**。

只要你中了上面任何一条，Baton 就是为你写的。

## Baton 能帮你做什么

| 你的痛点 | Baton 的做法 |
| --- | --- |
| 写到一半额度撞墙 | 自动识别限额、**解析真实恢复时间**，把半成品原地交给能力最接近的 AI 接着写——全程留在同一个终端里。 |
| 买了多家 AI 却各自孤立 | **自动扫描本机已安装的 AI 命令行工具**，全部收入同一个算力池。 |
| 旗舰额度被杂活烧光 | 真正的三层自主分权（**Root → Manager → Leaf**）：**难活给强模型，样板和测试给快/省模型**，并行干完；Manager 只在真的划算时才拆任务。 |
| 图片、视频、音频也想顺手做 | 同一个池子里同时管理**代码、图片、视频、音频**供应商，生成后还会先校验素材再交付。 |
| 多 AI 并行互相踩文件 | 每个 AI 都在**自己独立的仓库副本**（Git Worktree）里干活，必须通过范围检查和测试才能合并。 |
| 怕 AI 把 `main` 改炸 | 任何 AI 都不会直接碰你的主分支，**只有你点头确认（`/finalize`）** 才会合入。 |
| 额度恢复还要手动切回来 | 冷却到期后**自动归队**；替补也撞墙时还会先轻探测强模型有没有提前恢复，全程免手动开关。 |

---

## 1 分钟上手

```bash
pip install git+https://github.com/ASPRING-sys/baton.git

cd my-project          # 任意文件夹都行——哪怕是刚建的空目录（会自动初始化 Git）
baton chat             # 直接开聊，自动挑本机最强的可用 AI 挂帅
```

其他常用入口：

```bash
baton run "加一个带测试的 /health 接口"       # 一行直跑：下完任务直接等你收汇报
baton run --commander neon "..."            # 手动点将（例如指定 Gemini 4 Neon 挂帅）
baton pool                                  # 查看本机哪些 AI 处于可用状态（0 Token 消耗）
baton demo                                  # 无需任何账号/Key，10 秒在浏览器看交互演示
```

图片、视频、音频也可以进同一个池子（**代码 | 图片 | 视频 | 音频**）：

```bash
baton pool --modality all                            # 查看代码 + 多媒体供应商
baton generate --modality image --out cabin.png "黄昏时分的小木屋"
baton verify-asset cabin.png                         # 校验生成文件真的可用
```

每次生成先写入临时文件，格式和模态校验通过后才替换目标文件。离线占位素材需显式指定 `--provider mock`。内置图片生成遵守 `--disable-antigravity` 开关，并与 agy 共用额度冷却状态。

默认的 `smart_hybrid` 策略优先把重任务交给可用的订阅模型，批量任务优先用 DSH。运行 `baton config --routing-strategy subscription_first` 可让叶子任务也优先使用订阅。显式指定的 `--heavy-model` 和 `--default-leaf` 优先级最高。旧配置无法区分自动生成的 DSH 默认值和手动指定的同名模型。如需固定使用原来的 DSH 组合，升级后执行一次 `baton config --heavy-model dsh/deepseek-v4-pro --default-leaf dsh`。运行 `baton config --heavy-model auto --default-leaf auto` 恢复自动选择。

图片生成开箱即用：`agy` 自带 Nano-Banana 图像生成。想接自己的图片 / 视频 / 音频服务，在 `~/.baton/config.yaml` 的 `profiles` 里声明即可。

进入 `baton chat` 后的 4 个高频指令：

| 输入 | 效果 |
| --- | --- |
| `/pool` | 打印带编号的本机可用 AI 列表与实时冷却状态 |
| `/swap 3` | 直接切到 `/pool` 里的第 3 号模型（后面可加 `fast` / `balanced` / `deep` / `extreme` 调思考深度） |
| `/tree` · `/report` | 查看任务进度、改了哪些文件、每个模型花了多少 Token |
| `/finalize` | 确认合入主分支后，自动清理本次已合入的工作树和临时分支 |

`baton tree` 按父节点分组显示子任务。`baton tree --json` 和对话中的 `/tree` 保留原有 JSON 顺序。

需要保留现场时，使用 `baton finalize --keep-worktrees` 或 `/finalize --keep-worktrees`。HTTP 接口使用 `POST /api/runs/{run_id}/finalize?cleanup=false`。旧脚本的 `--cleanup` 仍然有效。合入失败时不清理。无法安全移除的工作树会列在 `cleanup_warnings` 中。任务历史和统计数据始终保留。

Commander 直接写入的文件会在成功退出后通过 Git 差异检查，并提交到隔离的 Root 工作树。项目测试需要单独执行。遇到已有的未提交修改，先检查并处理这些文件，再继续。

## 验证已有项目（v0.16）

`baton init-run --goal "修复回归" --verify-timeout 900` 将每条验证命令的超时写入任务，跨进程生效。默认 600 秒。它和模型执行时限 `spawn --timeout` 分开计算。

对于本来就有失败项的 pytest 项目，先在旧版上放入回归测试，记录基线。然后在含修复和同一批测试的工作树里对照。两个命令要在各自仓库的根目录运行，使用相同的测试环境和参数。把示例改为自己的用例 ID 和工作树外的绝对路径，并使用装有 pytest 和 Baton 的 Python 环境。

```sh
baton pytest-gate --record /tmp/before.json -- -q tests
baton pytest-gate --baseline /tmp/before.json --require-red tests/test_api.py::test_limit -- -q tests
```

记录基线成功仅表示测试运行完整，可以包含失败。比较时按用例 ID 容许原有失败，拒绝新增失败、漏跑、通过或失败变成跳过、收集错误和不完整执行。可重复指定 `--require-red`，指定用例必须在基线失败并在本次通过。比较的是结果状态，同一用例失败原因的变化仍需人工复核。使用普通单进程 pytest，避免 `-x`、并行插件和只收集模式。比较命令可直接用作节点的 `--verify-cmd`。

`finalize` 在独立工作树中按合并顺序重跑已合入节点的验证命令，相同命令只运行一次。用 `baton finalize --verify-cmd "python -m pytest -q"` 追加联合验证。确认命令可重复执行、依赖可用，且没有发布等外部副作用。若目标分支已分叉且没有验证命令，Baton 会暂停并要求提供命令。测试失败不会推进目标分支或清理任务树。目标分支可快进且没有配置命令时，仍然只做 Git 检查。

`baton report` 按每次执行计量，单列交接前尚未判定用途的消耗。不同供应商的缓存口径无法对齐时，命中率显示不可用。默认提示审查增删合计至少 100 行的已合入节点，可用 `--review-lines 200` 调整。提示不阻断合并。

`baton report` 会按模型分别列出缓存读取和全新输入。也可以选择传入 `baton report --rates rates.json` 指定费率 JSON，例如 `{"dsh/deepseek-v4-pro":{"input":1,"cached_input":0.1,"output":2}}`。这些数字只是示意性的每百万 Token 美元单价，并非内置价格。遇到未知费率或与缓存口径不兼容的用量时，不给出费用估算。

## 跨宿主后台接管（v0.17）

在当前宿主里发起任务时，宿主本身就是 Root。需要无人值守接力时，在原仓库选择下面一种启动方式。后台进程只负责观察，不会再启动一份当前 Root 做推理。

```powershell
# 新任务，Codex 环境提供 CODEX_THREAD_ID
baton init-run --root-agent codex --goal "修复失败的导入测试" --daemon

# 已有任务，限制接班顺序
baton daemon start --takeover --targets antigravity,dsh/deepseek-v4-pro
baton daemon status
baton daemon stop
```

- Codex 模式自动绑定当前线程的活跃轮次。也可指定 `--thread-id <UUID> --turn-id <UUID>`。连续两次确认常规额度受阻，且同一轮已结束、状态为 `failed`、原因为 `usageLimitExceeded`，才会触发。低额度、未知状态、单独的 `interrupted` 均不会触发。部分 Desktop 版本缺少最终错误，遇到这种情况可手动接手。完成或换轮后，需为新轮次重新启动观察。
- 若要在关闭宿主后继续，在启动命令上加 `--host-pid <PID>`，绑定真实的长生命周期宿主进程。只传 PID 时按进程身份监控，不自动绑定环境中的 Codex 线程。需要同时监控时显式传入线程和 PID。不要绑定临时 shell 或启动命令本身。**正常退出也代表授权接手**，有意中止时先执行 `baton daemon stop`。
- 其他宿主可用 PID 模式。若宿主有可靠的终止钩子，仅在原模型已经因额度失败停止时，才让钩子调用 `baton daemon notify --instance <service.instance> --event quota_exhausted`。仅接受本次启用接管的纯 PID 监控实例。不会自动安装钩子。
- 同一任务只运行一个观察进程。重复 start 返回现有实例，不覆盖绑定。更改绑定先 stop，等待 status 的 `running` 变为 false。默认监控 24 小时，纯 PID 间隔 5 秒，线程监控间隔 30 秒，可配置 `--duration`、`--interval`（秒）。stop 在采样或模型轮次之间生效。关闭系统、注销或平台强制终止进程组时不保证存活，不安装系统服务。

默认按 `antigravity,dsh/deepseek-v4-pro,codex,dsh` 顺序选择已启用、已安装且不在冷却期的模型。跳过已尝试的模型及其同族，接班模型再遇额度失败时可继续顺序移交。没有可用接班人、工作进程忙或合并未完成时，首次接管会等待。Root 工作树有未提交内容时停止并保留现场。已认领的交接不会在崩溃后自动重放。

接班人使用原任务树、工作区和 Baton 日志，不读取桌面聊天全文。每位接班人默认最多执行三轮（`--max-turns 1..10`）。只有提交发生变化，且回复以单独一行 `[BATON_CONTINUE]` 结束才会继续。查看 `daemon status` 的 `root_agent`、`last_action`、`journal` 和 `events` 了解结果，合入仍由用户确认。原聊天窗口不会自动切换模型。

只观察可用 `baton daemon start`，前台模式仍可用 `baton daemon once`、`baton daemon watch`。前台 `watch --thread-id <UUID> --turn-id <UUID> --takeover` 保留原有 Codex 到 agy Gemini 单轮接管行为。额度查询使用 Codex App Server 和 `agy usage --json`，不发模型探测请求。事件日志不保存提示词、账号 ID 或原始错误。

## 把你已有的 AI 账号连进来

Baton 直接驱动你电脑上已登录的官方 CLI —— **订阅账号不需要再去扣 API Key**。装好并登录一次，Baton 会自动发现：

| AI 工具 | 一次性准备 | 说明 |
| --- | --- | --- |
| **DeepSeek**（DSH NEXT：V4-Pro / V4.1-Flash） | 安装 DSH NEXT 桌面软件并登录。 | **不用做任何 CLI 配置**——自动发现、开箱即用。 |
| **Google Antigravity**（`agy`：Gemini 4 Neon / Carbon / Helium / Hydrogen，Claude Opus / Sonnet 5.5） | **Windows PowerShell：** 运行 `irm https://antigravity.google/cli/install.ps1 \| iex` → **新开终端** → `agy login`<br>**macOS / Linux：** 从 [antigravity.google](https://antigravity.google) 安装 `agy` → `agy login` | ⚠️ Google 已停止个人账号登录旧版 `gemini` CLI，个人 Gemini 账号请用 `agy`。 |
| **OpenAI Codex**（GPT-6.3 Astra / GPT-6.2 Sol） | `npm install -g @openai/codex` → `codex login` | 直接复用你的 ChatGPT 订阅。 |
| **Claude Code / Qwen Code / Kimi Code** | 安装对应 CLI 并登录一次（`claude`、`qwen`、`kimi`）。 | 其他任意命令行 AI 也可通过 `~/.baton/config.yaml` 的 `profiles` 接入。 |

运行 `baton pool` 查看本机发现的目标。能发现命令并不保证账号已登录或有可用额度。多媒体供应商写在 `~/.baton/config.yaml` 的 `profiles` 中；`agy` 同时提供内置图像生成能力。

---

### 升级内置模型

在 `~/.baton/config.yaml` 的 `profiles` 下写新 ID，用 `replaces` 指向安装包里的原始 ID。下面的 `next-model` 是示例，请换成 CLI 实际支持的名称。

```yaml
profiles:
  agy/next-model:
    replaces: agy/gemini-4-neon
    model_format: "{model}"
```

这行配置会同时更新默认调用、额度探针和后台接管。若 CLI 仍要求在型号后拼接推理档位，可省略 `model_format` 继承原格式。可以覆盖 `model`、`tier`、`billing`、`quota_group`、`capabilities` 和 `weights`。再次升级时只改新 ID 和相关参数，保留原来的 `replaces`。需要保留两个版本供选择时，新增一行并省略 `replaces`。

原生绑定在进程启动时读取。修改后重新运行 CLI，重启常驻 Daemon 或 MCP 服务。用 `baton pool --json` 核对 `profile_id` 和 `provider_model_arg`。历史记录保留原 ID。此方式适用于支持显式选模的 agy、Codex 和 DSH。新工具可按下节填写命令，协议变化时仍需更新适配器。

### 用一张表注册模型和运行工具

`dsh/deepseek-v4-pro` 的前半段是运行工具 DSH NEXT，后半段才是模型。它和 Flash 共用一个程序。旧任务、冷却记录、费率表和命令中的 `dsh_pro` 仍能读取，新记录使用完整名称。

在本机的 `~/.baton/config.yaml` 中添加 `profiles`。下面用占位名称演示两种接法，请替换成真实可用的命令和模型 ID。

```yaml
profiles:
  dsh/extra:
    model: my-deepseek-model
    tier: 2
  local/small:
    command: ["my-agent", "--model", "{model}", "--effort", "{effort}", "--mode", "{write_mode}"]
    model: vendor/model-small
    tier: 2
    billing: subscription
    quota_patterns: ["daily ceiling"]
```

- `dsh`、`agy` 和 `codex` 支持直接复用原生选模参数。其他新工具提供非交互式命令，默认从标准输入读提示词，向标准输出写结果。需要参数传入时设 `stdin_mode: false`，可单独放置 `"{prompt}"`。还支持 `{workspace}`。
- `command` 是本机信任的程序和参数列表。工具需自行遵守 `{write_mode}` 或 `BATON_WRITE_MODE`。成功时退出码为 0，失败时可用 `quota_patterns` 匹配额度错误文本。没有用量或额度探针的工具不会凭空获得精确计量或实时监控。
- `baton doctor` 检查发现结果，`baton run --commander local/small "检查测试"` 运行一次任务。同一 ID 可用于 `spawn --model`、`handoff --to-model` 和守护进程 `--targets`。用 `enabled: false` 停用。编程模型默认使用 modality=code。图片、视频、音频也可填入同一张表，分别指定 modality 为 image、video、audio。旧表 custom_providers 和 media_providers 会按注册名合并读取，重名会报错。

## 它是怎么工作的（说人话版）

1. **你只在一个终端里把需求说清楚。**
2. **整棵任务树最多三层：Root → Manager → Leaf**（不划算时就不拆）。Root 总负责，Manager 可以把自己的部分继续拆给 Leaf 执行。Manager 只在真的划算时才拆——至少有两块彼此独立、文件不重叠、能分别验证的实质工作；小活或强耦合的活（通常 ≤2 个文件）直接自己动手。
3. **每个 AI 在各自的隔离副本里写代码**，互不干扰，谁也覆盖不了谁。
4. **交活前必须过 4 道硬检查**：没改不该碰的文件 → 做好回滚保存点 → 合并无冲突 → 跑通你的测试命令。
5. **你验收满意再点头**，成果才会正式合入主分支。

全过程里无论哪个 AI 额度见底——**哪怕是总负责人自己**——Baton 都会原地换上最相近的可用模型、保留已写好的半成品继续干；等原模型额度恢复，再自动接回池子里。

---

## 真的有用吗？（实测数据，不吹不黑）

**同一道题、同一个主帅模型，开不开 Baton 对比**（3 个模块、18 项隐藏验收测试，单次实测）：

| 指标 | 单个 AI 硬写 | 用 Baton | 变化 |
| --- | ---: | ---: | ---: |
| 隐藏验收测试 | 18/18 | 18/18 | 质量持平 |
| 总耗时 | 94.0 秒 | 72.4 秒 | **快了 23%** |
| 旗舰模型额度消耗 | 185,037 tok | 52,870 tok | **省了 71%** |
| 总 Token 消耗 | 185,037 | 170,362 | 少了 8% |
| 冷启动未缓存输入 | 5,136 | 14,699 | ⚠️ 偏高（多 Agent 编排开销） |

**“干到一半真没额度”实弹测试：** 我们趁 ChatGPT Plus / Codex 的 5 小时额度只剩约 10% 时，直接下发了一个不可能靠这点额度写完的大任务（手写一个内存事务型 SQL 引擎）。Codex 写完 1,905 行代码和 54 个测试后当场撞上真实限额；Baton 原地自动切换到 DeepSeek，保留了中途 1,327 行未完成代码继续收尾，最终交付 **13 个文件、4,089 行代码、101/101 测试全绿**。这次真机测试也顺手帮我们抓出并修掉了 3 个隐藏 Bug。

> 以上是单次实测，不代表所有任务都能省钱——用 `baton report` 可以随时看你自己在每个模型上的用量记录。

---

## 常见问题

**Claude Code / Codex 自己就能开子代理，为什么还要用 Baton？**
它们自带的子代理只能用**同一家厂商、共享同一份额度**，一撞墙全军覆没。Baton 能把不同厂商的模型揉进一个池子接力干活，还加上了文件隔离与测试合并门禁。当然，如果只是改一两个文件的小活，直接用单个 AI 就够了。

**会不会把我的代码仓库搞乱？**
不会。所有 AI 都在独立 Git Worktree 里写代码，**在您亲自输入 `/finalize`（或 `baton finalize`）之前，主分支一行都不会动**。

**多 AI 协作会不会反而更费 Token？**
会有少量启动和交接开销，但换来的是把高价/稀缺模型的消耗大幅压低，同时避免因额度中断返工。每次跑完敲 `baton report` 就能直接看到已记录的模型用量。

**必须配 API Key 吗？**
不需要。直接复用你平时登录的各家订阅 CLI 即可；体验 `baton demo` 更是连账号都不用。

**我的代码会被上传到别的地方吗？**
Baton 完全在你本机运行，只调用你自己装好的 AI 工具。可选的网页大屏（`baton serve`）也只监听 `localhost`。

**我更习惯留在 IDE 聊天框里用，可以吗？** <a id="native-mcp-server-integration"></a>
可以！Baton 内置了 MCP Server，可以直接挂进 Antigravity、Claude Code、Codex 或 Cursor：

```json
{ "mcpServers": { "baton": { "command": "baton", "args": ["mcp", "--repo", "."] } } }
```

运行 `baton setup --install-mcp` 可一键为 Antigravity 写好配置；Claude Code 用户执行 `claude mcp add baton -- baton mcp --repo .` 即可。

---

## 和同类工具怎么比

| 能力 | **Baton** | AWS CLI Agent Orchestrator | Claude Squad / Vibe Kanban | 单厂商原生子代理 |
| --- | --- | --- | --- | --- |
| 混用多家不同厂商的 AI | ✅ | ✅（静态角色） | 手动派发 | ❌ |
| 额度用完自动换人接力（保留半成品） | ✅ 全自动 | ❌ | ❌ | ❌ |
| 额度恢复后自动归队 | ✅ | ❌ | ❌ | ❌ |
| 隔离副本 + 测试通过才能合并 | ✅ 4 道门禁 + 人工确认 | 部分支持 | ✅ Worktree | ❌ |
| Windows 原生运行 | ✅ 无需 tmux / WSL | ❌ 依赖 tmux | ✅ | ✅ |
| 分模型实测 Token 账单 | ✅ | ❌ | ❌ | 仅单厂商后台 |

---

## 给想看技术细节的开发者

<details>
<summary><b>整体架构</b></summary>

```mermaid
flowchart TB
    ME["单终端入口：baton chat / baton run"] --> POOL
    IDE["IDE 聊天入口（MCP）：baton mcp"] --> POOL
    POOL["全局活体算力池（~/.baton/pool_state.json）<br/>熔断状态机：HEALTHY -> COOLDOWN -> HALF_OPEN"] --> WT["隔离 Git Worktrees<br/>（每个 AI 任务独立副本）"]
    WT --> MB["四道闸门递归 Merge Buffer<br/>越界检查 -> 保存点 -> 三方合并 -> verify_cmd"]
    MB --> FIN["人工确认合入：baton finalize -> main"]
    POOL -.-> GUI["可选本机可视化大屏（baton serve / demo）"]
```

- Run、节点、事件、保存点全部落盘在 SQLite（WAL）。Worktree 按仓库隔离，只有全局算力池跨项目共享。
- 子节点改动通过 Merge Buffer 递归向上汇合（支持最多 3 层）。
- 进程树通过 Windows Job Object 或 POSIX 进程组级联终止，不留僵尸子进程。

</details>

<details>
<summary><b>三层自主分权（Root → Manager → Leaf）</b></summary>

- **Root** 对整件事和最终汇报负责，可以派发 Manager 和/或 Leaf。
- **Manager** 拥有自己的 Merge Buffer 和自主拆解权，但只在划算时才拆：至少要有两块文件边界不重叠、各自有独立验证命令的实质模块；小活或强耦合的活（通常 ≤2 个文件）直接自己实现。
- **Leaf** 只负责执行契约，被 Runtime 硬性禁止再派生下级。
- 每个节点都在自己的 Git Worktree 和允许路径内干活，再通过同一套四关 Merge Buffer 逐级向上汇合；树深受 `max_depth` 限制（默认 3）。

</details>

<details>
<summary><b>多模态支持（代码 | 图片 | 视频 | 音频）</b></summary>

- **一个池子，四种模态：** 默认是代码；`baton pool --modality all` 会把图片、视频、音频供应商也一并列出。
- **生成 + 校验：** `baton generate --modality <image|video|audio> --out <path> "<提示词>"` 生成素材，`baton verify-asset <文件>` 检查真实的格式、大小和尺寸（PNG / JPEG / GIF / WebP / MP4 / WebM / WAV / MP3 / SVG），确认没问题再往下游用。
- **自带或自接供应商：** 在 `~/.baton/config.yaml` 的 `profiles` 里声明——支持 HTTP 接口（`http_openai_image`、`http_generic`）、本地 CLI（`cli`）以及内置的 `agy` 图像生成（`agy_image`，Nano-Banana）。旧配置里没有 `profiles` 也完全兼容。

</details>

<details>
<summary><b>额度恢复机制（三态熔断 + 唤醒探针）</b></summary>

- **解析真实重置时间**：自动识别中英文报错里的 `try again in 23 minutes`、`resets at 4:19 PM`、`Retry-After: 1800`、`将于 16:19 重置`、`25分钟后再试` 等提示；没有给时间则进入短周期软冷却（默认 15 分钟指数退避），不再盲封 5 小时。
- **0 Token 启动体检**：启动和 `baton pool` 只读本地状态文件，不发废话请求烧额度。
- **降级前先唤醒**：如果替补模型也撞墙，会先向此前冷却的同级/更强模型发一次极轻探针；若已恢复就立刻迎回池子，避免白白降级。

</details>

<details>
<summary><b>统一模型命名与 4 档思考深度翻译</b></summary>

各家模型和思考档位叫法五花八门。Baton 统一展示为 `软件 / 模型`，并用 4 个通用档位自动翻译成目标 CLI 真实支持的参数：

| 你输入的档位 | DSH NEXT | Codex | Claude Code | Antigravity (`agy`) | 不支持调档的 CLI |
| --- | --- | --- | --- | --- | --- |
| `fast` | `low` | `low` | `low` | `low` | — |
| `balanced` | `low` | `medium` | `medium` | `medium` | — |
| `deep` | `high` | `high` | `high` | `high` | — |
| `extreme` | `max` | `xhigh` | `max` | `xhigh`（Neon/Helium/Hydrogen） | — |

自动换帅绝不会私自选用 `extreme` 防止过度思考超时；传入不支持的原生档位会当场拦下并列出合法选项。老简称（`dsh`、`dsh_pro`、`codex`、`neon`、`opus-5.5` 等）全部继续兼容。

</details>

<details>
<summary><b>CLI 兼容矩阵（100% 如实标注）</b></summary>

| CLI | 无头调用参数 | Token 与缓存统计 | 状态 |
| --- | --- | --- | --- |
| DeepSeek DSH NEXT（V4.1-Flash / V4-Pro） | `--profile headless --patch <自包含配置> --approval-policy never --json -` | ✅ 实测 | **实测验证** |
| OpenAI Codex CLI | `codex exec [-m <model>] -c model_reasoning_effort=<e> --ephemeral --json -s <sandbox> -` | ✅ 实测 | **实测验证** |
| Google Antigravity CLI（`agy`） | `agy --input-format stream-json --output-format stream-json --model <id>-<effort> --effort <e> --mode <plan\|auto>` | ✅ 实测 | **实测验证** |
| Claude Code CLI | `claude -p --output-format json --permission-mode <acceptEdits\|plan>` | ✅ 解析 | 参数对齐 & 单测覆盖 |
| Gemini CLI（API Key / Vertex） | `gemini -p "" --output-format json [--yolo]` | ✅ 解析 | 参数对齐 & 单测覆盖 |
| Qwen Code | `qwen -p "" --output-format json [--yolo]` | ✅ 解析 | 参数对齐 & 单测覆盖 |
| Kimi Code CLI | `kimi --print --output-format stream-json [--auto]` | JSONL / 估算回退 | 参数对齐 & 单测覆盖 |

**实测验证** = 已在真实二进制上跑通完整任务并拿到实测 Token；**参数对齐 & 单测覆盖** = 参数与官方文档一致且单测覆盖，尚未做端到端真机跑分。缺失实测值时的估算数字会在报表里明确标出「估算」。

</details>

<details>
<summary><b>可靠性与 Windows 专项细节</b></summary>

- `--keep-wip` 在交接时自动将未完成改动存为保存点；`--clean-rollback` 丢弃未完成改动；`--timeout` 限制单次等待时长。
- `baton resume` 用于崩溃恢复：跳过仍在运行的节点、保留中断文件、按父保存点回滚未完成合并、清理陈旧锁；`--root-agent` 可直接更换总负责人。
- 跨宿主接手已有任务时，先用 `baton report --repo . --json` 核对 `root_agent`。在新宿主执行 `baton resume --repo . --run-id <id> --root-agent antigravity --expect-root codex`，将同一棵树交给 agy 的 Gemini。手动切换默认记录为 `MANUAL_HANDOFF`，确认额度耗尽时可加 `--reason QUOTA_EXHAUSTED`。打开另一个聊天窗口不会自动转移所有权。
- 遇到 `VERIFY_FAILED`，按 `repairs` 在子工作树契约范围内修复，然后从仓库根目录运行 `baton merge --repo . --child <id> --retry-verify`。它会保存修改并重跑全部门禁，成功后原执行只计一次。若宿主不能直接写子工作树，改用 `delegate_repair` 命令在原节点启动新执行，等到 `READY_TO_MERGE` 后正常合并。两次独立执行分别计量。
- DSH 可加 `spawn --context-budget 24000`。单步输入（含缓存）超过限额且仍有工具调用时停止，保留现场。默认不限额。`report --json` 的 `usage_warnings` 会提示缺步、用量冲突或超限，缺失用量不作精确账单。
- 临时网络波动会在同模型上带抖动短重试；额度耗尽或模型不可用则触发换帅/切池。
- Windows 原生优化：Job Object 进程树清理、`BATON_WORKTREES_ROOT` 短路径防 `MAX_PATH`、安全的 `mklink /J` 目录联接清理、全链路 UTF-8、`GIT_TERMINAL_PROMPT=0` 防交互卡死。

</details>

<details>
<summary><b>完整命令速查</b></summary>

| 命令 | 用途 |
| --- | --- |
| `baton chat` | 单终端交互式会话（自动 `git init`、自动发现 AI、同窗口活体换帅） |
| `baton run "<任务>"` | 一行直跑任务并输出最终汇报 |
| `baton pool [--modality all] [--probe] [--reset] [--json]` | 查看 / 主动探测 / 重置全局算力池（加 `--modality all` 可看代码 + 多媒体供应商） |
| `baton generate --modality image\|video\|audio --out <path> "<提示词>"` | 用当前最合适的供应商生成图片 / 视频 / 音频素材 |
| `baton verify-asset <文件>` | 校验生成素材的真实格式、大小与尺寸 |
| `baton setup [--install-mcp]` | 扫描本机 CLI、生成 `~/.baton/config.yaml`、可选注册 MCP |
| `baton demo` · `baton serve` | 零 Key 互动演示 · 本机可视化大屏 |
| `baton mcp --repo .` | 供 IDE 聊天接入的 MCP Server |
| `baton init-run` · `spawn` · `merge` · `handoff` · `resume` · `finalize` | 底层编排与事务控制原语 |
| `baton report` · `tree` · `metrics` | 进度摘要、Token 账单、效率趋势 |
| `baton prune` · `escalate` · `config` · `doctor` · `session` | 子树控制、升级上报、配置与自检 |

运行 `baton --help` 可查看每个命令的详细参数。

</details>

---

## 致谢

Baton 汲取了 [`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator)（MCP 编排与多 CLI 枢纽）、[`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad)（Worktree 隔离）、[`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban)（人工验收流）以及 [`kimi-code`](https://github.com/MoonshotAI/kimi-code) / [`qwen-code`](https://github.com/qwenLM/qwen-code) 的优秀思路，特此致谢。

同时，Baton 本身也是通过自身多 CLI 接力工作流自举开发出来的——特别致谢全程轮流接棒的 **GPT（OpenAI Codex）**、**Gemini（Google Antigravity）**、**DeepSeek（DSH NEXT）** 与 **Claude**。

## 许可证

**MIT** © 2026 Baton Contributors。详见 [LICENSE](LICENSE)。

⭐ 如果 Baton 曾帮你在额度撞墙时救过场，欢迎点个 Star 让更多人看到。
