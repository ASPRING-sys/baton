[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://github.com/ASPRING-sys/baton"><img src="https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
  <a href="#"><img src="https://img.shields.io/badge/Windows-native%20(no%20tmux%2FWSL)-0078D6?logo=windows&logoColor=white" alt="Windows native"></a>
  <a href="#"><img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux"></a>
  <a href="#native-mcp-server-integration"><img src="https://img.shields.io/badge/MCP-supported-purple" alt="MCP supported"></a>
  <a href="#"><img src="https://img.shields.io/badge/version-0.17.0-orange" alt="Version: 0.17.0"></a>
</p>

# Baton

### Your AI ran out of quota halfway through the job? Pass the baton to the next one.

**Baton pools every AI coding tool you already pay for — DeepSeek, Codex, Claude, Gemini and more — into one team that works from a single terminal.** When one hits its usage limit, the closest available AI takes over the unfinished work on the spot, and the first one rejoins automatically when its quota resets.

```text
D:\my-app> baton chat
[dsh/DeepSeek-V4-Pro:high] you> Build a Markdown-to-HTML CLI with unit tests

... running codex/GPT-6.3-Astra:high
[Root Failover] codex:high -> dsh/deepseek-v4-pro:high (QUOTA_COOLDOWN)     <- usage limit hit, swapped in place
... running dsh/DeepSeek-V4-Pro:high
Done. 3 modules merged, 24/24 tests passing. Review with /report, apply with /finalize.
```

---

## Sound familiar?

- 😤 You're halfway through a task and get **"You've hit your usage limit. Try again at 4:19 PM."**
- 💸 You pay for **two or three AI subscriptions**, but use one at a time while the others sit idle.
- 🔥 Your **best (and scarcest) model** is burning quota on boilerplate and unit tests.
- 💥 You tried running several AI agents at once and **they overwrote each other's files**.
- 🪟 The multi-agent tools you found need `tmux` or WSL and **don't run natively on Windows**.

If you nodded at any of these, Baton is built for you.

## What Baton does

| Your problem | What Baton does |
| --- | --- |
| Quota runs out mid-task | Detects the limit, **reads the real reset time**, hands the half-done work to the closest available AI, and keeps going — in the same terminal. |
| Paying for several AIs, using one | **Auto-detects every AI CLI** on your machine and puts them all in one pool. |
| Flagship model wasted on easy work | Autonomous 3-level delegation (**Root → Manager → Leaf**): **strong models get the hard parts, fast/cheap models do tests and boilerplate**, in parallel. Managers only split when it's actually profitable. |
| Need images, video or audio too | Pools **code, image, video and audio** providers side by side, and checks every generated asset before you use it. |
| Agents trampling each other | Every AI works in **its own isolated copy of your repo** (Git worktree). Changes merge only after checks and tests pass. |
| Fear of an AI wrecking `main` | Nothing touches your main branch until **you approve it** (`/finalize`). |
| Waiting for quota to reset | Models that recover **rejoin the pool automatically**. No manual toggles. |

---

## Get started in 1 minute

```bash
pip install git+https://github.com/ASPRING-sys/baton.git

cd my-project          # any folder — even an empty one (Git is set up for you)
baton chat             # start chatting; the strongest available AI leads
```

Other ways in:

```bash
baton run "Add a /health endpoint with tests"       # one-shot: run a task and get a report
baton run --commander neon "..."                    # pick who leads (Gemini 4 Neon here)
baton pool                                          # see which AIs are ready (costs 0 tokens)
baton demo                                          # zero-API-key 10s interactive tour in your browser
```

Want images, video or audio too? Your pool can hold **code, image, video and audio** providers:

```bash
baton pool --modality all                            # show code + media providers
baton generate --modality image --out cabin.png "a cozy cabin at dusk"
baton verify-asset cabin.png                         # check the real file is valid
```

Each attempt writes to a temporary file. Baton checks its format and modality before replacing the destination. Offline placeholders require an explicit `--provider mock`. Built-in image generation respects `--disable-antigravity` and shares the agy cooldown.

The default `smart_hybrid` strategy prefers ready subscriptions for heavy tasks and DSH for bulk work. Use `baton config --routing-strategy subscription_first` to prefer subscriptions for leaf tasks too. An explicit `--heavy-model` or `--default-leaf` takes priority. Legacy configs cannot distinguish a manually selected DSH default from a generated one. To keep those pins, run `baton config --heavy-model dsh/deepseek-v4-pro --default-leaf dsh` once after upgrading. Use `baton config --heavy-model auto --default-leaf auto` to clear both pins.

Image generation works out of the box through `agy` (Nano-Banana). Add your own image / video / audio providers under `profiles` in `~/.baton/config.yaml`.

Inside `baton chat`:

| Type | What happens |
| --- | --- |
| `/pool` | Numbered list of every AI you can use, with live status |
| `/swap 3` | Switch the lead to row #3 of `/pool` (add `fast` / `balanced` / `deep` / `extreme` to set thinking depth) |
| `/tree` · `/report` | See progress, files changed, and tokens spent per model |
| `/finalize` | Merge the verified result and clean up this run's merged worktrees and temporary branches |

`baton tree` groups children under each parent. Both `baton tree --json` and the chat command `/tree` retain the original JSON order.

Use `baton finalize --keep-worktrees` or `/finalize --keep-worktrees` to retain the checkouts and branches. The HTTP endpoint accepts `POST /api/runs/{run_id}/finalize?cleanup=false`. The old `--cleanup` flag still works. Cleanup starts only after a successful merge. Baton reports any worktree it cannot safely remove in `cleanup_warnings`. Run history and metrics remain available.

After a successful turn, Commander checks the staged diff and commits direct edits in the isolated Root worktree. Run project tests separately. Review any pre-existing uncommitted changes before continuing.

## Testing existing projects (v0.16)

`baton init-run --goal "Fix regression" --verify-timeout 900` persists a per-command limit for merge and final checks across processes. The default is 600 seconds. The worker deadline uses `spawn --timeout` separately.

When a pytest suite already has failures, add the regression test to the original code and record that baseline. Run the comparison on the patched checkout with the same tests, environment and arguments. Run each command from the corresponding repository root, using a Python environment with both Baton and pytest. Substitute your test ID and an absolute path outside the worktrees.

```sh
baton pytest-gate --record /tmp/before.json -- -q tests
baton pytest-gate --baseline /tmp/before.json --require-red tests/test_api.py::test_limit -- -q tests
```

A successful recording means the suite ran to completion. Existing failures are allowed by ID. New failures, missing tests, passes or failures turning into skips, collection errors and incomplete runs block the comparison. Repeat `--require-red` for each test that must fail on the baseline and pass on the candidate. Check changes in failure reasons manually. Run single-process pytest without fail-fast, parallel plugins or collection-only mode. The comparison command can serve as a worker's `--verify-cmd`.

`finalize` replays merged workers' verification commands in merge order in a separate checkout, running each distinct command once. Add a combined check with `baton finalize --verify-cmd "python -m pytest -q"`. Use repeatable commands with available dependencies and no publishing side effects. Diverging branches require a verification command. Failed checks leave the target branch and task worktrees in place. A fast-forward without configured checks still performs Git checks only.

`baton report` includes each execution attempt and lists unclassified pre-handoff usage separately. Incompatible or incomplete cache counters make the hit rate unavailable. Merged nodes with at least 100 inserted plus deleted lines receive a non-blocking review suggestion. Adjust the threshold with `--review-lines 200`.

`baton report` shows per-model cache reads separately from fresh input. You can optionally pass `baton report --rates rates.json` with a JSON rates file such as `{"dsh/deepseek-v4-pro":{"input":1,"cached_input":0.1,"output":2}}`. These numbers are illustrative USD per million tokens, not built-in prices. Unknown rates or usage incompatible with the cache counters yield no cost estimate.

## Detached cross-harness takeover (v0.17)

The host that starts a task is already its Root. To opt into unattended succession, choose one of these entry points in the original repository. The observer does not start a second inference session for that Root.

```sh
# New run inside Codex with CODEX_THREAD_ID
baton init-run --root-agent codex --goal "Fix the failing import tests" --daemon

# Existing run with explicit successor order
baton daemon start --takeover --targets antigravity,dsh/deepseek-v4-pro
baton daemon status
baton daemon stop
```

- Codex automatically binds the current thread's active turn, or specify `--thread-id <UUID> --turn-id <UUID>`. Two consecutive samples must show blocked ordinary usage and the same ended, failed turn with `usageLimitExceeded`. Low quota, unknown state and an isolated `interrupted` do not qualify. Some Desktop versions omit terminal errors. Use manual takeover if necessary. Arm again after a completed or changed turn.
- To continue on host exit, pass `--host-pid <PID>` for the long-lived host process. PID alone ignores ambient Codex threads. Supply both PID and thread explicitly to monitor both. Never bind a temporary launcher shell. **Normal process exit also authorizes takeover.** Stop the daemon before intentionally abandoning a task.
- Other hosts can use PID mode. A trusted terminal hook may issue `baton daemon notify --instance <service.instance> --event quota_exhausted` only after the original model has stopped on quota failure. Only the current PID-only takeover instance accepts this event. No hooks are installed automatically.
- Each run has one observer. A repeated start returns the existing instance without replacing its binding. Stop it and wait for `running: false` before rebinding. Defaults are 24 hours, 5 seconds between PID-only checks and 30 seconds for thread monitoring. Configure seconds with `--duration` and `--interval`. Stop takes effect between observations or model turns. No system service is installed. Logoff, shutdown or a platform killing the process group can terminate the monitor.

The default order is `antigravity,dsh/deepseek-v4-pro,codex,dsh`. Only installed, enabled providers outside cooldown are eligible. A successor hitting quota can transfer to a different family. Already attempted families are excluded. Initial takeover waits for an eligible candidate, idle workers and settled merges. A dirty Root checkout stops takeover and preserves edits. Claimed transfers are never automatically replayed after a crash.

Successors get the existing tree, checkout and Baton journal, without importing the desktop transcript. Each successor gets up to three turns by default (`--max-turns 1..10`). Another turn requires both a changed commit and a final line of `[BATON_CONTINUE]`. Inspect `root_agent`, `last_action`, `journal` and `events` in `daemon status`. Finalization still requires human confirmation. This does not replace the desktop chat model.

For observation only use `baton daemon start`, or foreground `baton daemon once` and `baton daemon watch`. Foreground `watch --thread-id <UUID> --turn-id <UUID> --takeover` retains the original single Codex to agy Gemini turn. Codex App Server and `agy usage --json` provide passive usage checks without inference probes. Event logs omit prompts, account IDs and raw errors.

## Connect the AIs you already have

Baton uses the command-line tools you're already logged into — **no API keys needed for subscription accounts**. Install any of these once; Baton finds them automatically.

| AI | One-time setup | Notes |
| --- | --- | --- |
| **DeepSeek** (DSH NEXT: V4-Pro / V4.1-Flash) | Install the DSH NEXT desktop app and sign in. | Nothing else to do — auto-detected. |
| **Google Antigravity** (`agy`: Gemini 4 Neon / Carbon / Helium / Hydrogen, Claude Opus / Sonnet 5.5) | **Windows:** `irm https://antigravity.google/cli/install.ps1 \| iex` → open a **new** terminal → `agy login`<br>**macOS / Linux:** install `agy` from [antigravity.google](https://antigravity.google) → `agy login` | ⚠️ Personal Google accounts can no longer sign in to the old `gemini` CLI — use `agy`. |
| **OpenAI Codex** (GPT-6.3 Astra / GPT-6.2 Sol) | `npm install -g @openai/codex` → `codex login` | Uses your ChatGPT plan. |
| **Claude Code / Qwen Code / Kimi Code** | Install the CLI and log in once (`claude`, `qwen`, `kimi`). | Any other CLI can be added via `profiles` in `~/.baton/config.yaml`. |

Run `baton pool` afterwards to confirm everything was picked up. Media providers live under `profiles` in `~/.baton/config.yaml`; `agy` also brings built-in image generation.

---

### Upgrade a built-in model

Add a new ID to `profiles` in `~/.baton/config.yaml`. Point `replaces` at the original bundled ID. Substitute a model your CLI accepts for the example name.

```yaml
profiles:
  agy/next-model:
    replaces: agy/gemini-4-neon
    model_format: "{model}"
```

The new ID applies to default invocations, quota probes and takeover. Omit `model_format` to inherit the original effort suffix. You can also override `model`, `tier`, `billing`, `quota_group`, `capabilities` and `weights`. Keep the original `replaces` reference on subsequent upgrades. Omit it to register both versions side by side.

Native bindings load at process start. Restart long-running daemon and MCP processes, then check `profile_id` and `provider_model_arg` with `baton pool --json`. Historical IDs remain intact. Native overrides support agy, Codex and DSH. Use a command entry for other tools. Protocol changes can still require adapter work.

### Register models and tools in one table

In `dsh/deepseek-v4-pro`, DSH NEXT runs the model DeepSeek V4 Pro. Flash uses the same executable. Old commands, runs, cooldowns and rate files using `dsh_pro` still load. New records use the full name.

Add `profiles` to your machine's `~/.baton/config.yaml`. Replace these example commands and model IDs with ones your CLI supports.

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

- The native `dsh`, `agy` and `codex` adapters can select additional models directly. For other tools, supply a trusted noninteractive program and argument list. The program reads stdin by default, writes results to stdout and exits with 0 on success. For argv prompts set `stdin_mode: false` and optionally place a standalone `"{prompt}"`. You can also use `{workspace}`.
- The CLI must honor `{write_mode}` or `BATON_WRITE_MODE`. On failure, `quota_patterns` matches literal quota messages. Accurate usage and live quota probes depend on provider support.
- Check discovery with `baton doctor`, then run `baton run --commander local/small "Check the tests"`. Use the same ID for `spawn --model`, `handoff --to-model` or daemon `--targets`. Set `enabled: false` to disable an entry. Code is the default modality. Use image, video or audio as the modality for media rows. Legacy custom_providers and media_providers tables are read together. Duplicate registrations are rejected.

## How it works (in plain words)

1. **You describe the task once**, in one terminal.
2. **The work is organized as a 3-level tree — Root → Manager → Leaf** (or fewer levels when splitting isn't worth it). The Root leads, Managers can split their part further, and Leaves do the work. Managers only split when it's profitable: at least two substantial chunks with separate files and checks; small or tightly coupled work they just do themselves.
3. **Each AI works in its own sandbox copy** of your repo, so nobody overwrites anybody.
4. **Every piece must pass 4 checks** before it's combined: it only touched files it was allowed to, a savepoint was taken, it merges cleanly, and your tests pass.
5. **You review and approve.** Only then does anything land on your main branch.

If any AI runs out of quota at any point — **including the lead** — Baton swaps in the closest available model, keeps the unfinished work, and carries on. When the original model's quota resets, it comes back automatically.

---

## Does it actually help? (honest numbers)

**Same task, same lead model, with vs. without Baton** (3 modules, 18 hidden acceptance tests, one run):

| | Single AI | Baton | |
| --- | ---: | ---: | ---: |
| Tests passed | 18/18 | 18/18 | same quality |
| Time | 94.0 s | 72.4 s | **23% faster** |
| Flagship-model quota used | 185,037 tok | 52,870 tok | **71% less** |
| Total tokens | 185,037 | 170,362 | 8% less |
| Uncached start-up input | 5,136 | 14,699 | ⚠️ higher (orchestration overhead) |

**Live "run out of quota mid-task" test:** we started a large job (an in-memory SQL engine) on Codex with only ~10% of a ChatGPT Plus 5-hour quota left. Codex wrote 1,905 lines and 54 tests, then hit its real usage limit. Baton switched to DeepSeek on the spot, kept 1,327 lines of half-finished work, and finished: **13 files, 4,089 lines, 101/101 tests passing**. The test also exposed 3 real bugs in Baton itself, which we fixed.

> These are single runs, not benchmarks. Your mileage will vary — `baton report` shows recorded usage by model.

---

## FAQ

**Claude Code / Codex already have subagents. Why do I need this?**
Their subagents are all the same vendor and share the same quota — when it's gone, everything stops. Baton mixes vendors, so the team keeps working, and adds isolation plus merge checks on top. For a small one-file change, a single agent is perfectly fine.

**Will it mess up my repository?**
No AI writes to your main branch. Each works in a separate Git worktree, and the combined result only lands after you run `/finalize` (or `baton finalize`).

**Does coordinating several AIs cost extra tokens?**
A little start-up overhead, yes. In exchange, expensive models do much less of the work. Check `baton report` on your own tasks.

**Do I need API keys?**
No. Baton drives the CLIs you're already signed into with your subscriptions. `baton demo` needs nothing at all.

**Where does my code go?**
Baton runs entirely on your machine and only calls the AI tools you already use. The optional dashboard (`baton serve`) listens on localhost only.

**I prefer staying in my IDE chat.** <a id="native-mcp-server-integration"></a>
Baton also ships an MCP server, so Antigravity, Claude Code, Codex or Cursor can drive it:

```json
{ "mcpServers": { "baton": { "command": "baton", "args": ["mcp", "--repo", "."] } } }
```

`baton setup --install-mcp` registers it for Antigravity automatically. For Claude Code: `claude mcp add baton -- baton mcp --repo .`

---

## How it compares

| | **Baton** | AWS CLI Agent Orchestrator | Claude Squad / Vibe Kanban | Single-vendor subagents |
| --- | --- | --- | --- | --- |
| Mixes AIs from different vendors | ✅ | ✅ (static roles) | Manual | ❌ |
| Keeps going when one runs out of quota | ✅ automatic, keeps unfinished work | ❌ | ❌ | ❌ |
| Recovered models rejoin automatically | ✅ | ❌ | ❌ | ❌ |
| Isolated copies + tests before merge | ✅ 4 checks + your approval | Partial | ✅ worktrees | ❌ |
| Native Windows | ✅ no tmux/WSL | ❌ needs tmux | ✅ | ✅ |
| Per-model token report | ✅ measured | ❌ | ❌ | Vendor dashboard |

---

## For the curious (technical details)

<details>
<summary><b>Architecture</b></summary>

```mermaid
flowchart TB
    ME["Terminal: baton chat / baton run"] --> POOL
    IDE["IDE chat via MCP: baton mcp"] --> POOL
    POOL["Global AI pool (~/.baton/pool_state.json)<br/>HEALTHY -> COOLDOWN -> HALF_OPEN"] --> WT["Isolated Git worktrees<br/>(one per AI task)"]
    WT --> MB["4-gate merge buffer<br/>scope guard -> savepoint -> 3-way merge -> verify_cmd"]
    MB --> FIN["You approve: baton finalize -> main"]
    POOL -.-> GUI["Optional dashboard (baton serve / demo)"]
```

- Runs, nodes, events and savepoints are stored in SQLite (WAL). Worktrees are isolated; only the AI pool is shared across projects.
- Child changes flow upward through the merge buffer recursively (up to 3 levels).
- Process trees are killed cleanly via Windows Job Objects or POSIX process groups.

</details>

<details>
<summary><b>3-level autonomous delegation (Root → Manager → Leaf)</b></summary>

- **Root** owns the task and the final report. It can delegate to Managers and/or Leaves.
- **Managers** have their own Merge Buffer and autonomous delegation authority. They split only when profitable — at least two substantial modules with disjoint file boundaries and independent verify commands. For small or tightly coupled work (usually ≤2 files) they implement directly.
- **Leaves** execute their contract and are hard-blocked from spawning further agents.
- Every node runs inside its allowed paths in its own Git worktree and merges upward through the same 4-gate Merge Buffer. Tree depth is bounded by `max_depth` (default 3).

</details>

<details>
<summary><b>Multimodal support (code | image | video | audio)</b></summary>

- **One pool, four modalities:** code is the default; `baton pool --modality all` also lists image, video and audio providers.
- **Generate and check:** `baton generate --modality <image|video|audio> --out <path> "<prompt>"` creates an asset, and `baton verify-asset <file>` checks its real format, size and dimensions (PNG / JPEG / GIF / WebP / MP4 / WebM / WAV / MP3 / SVG) before anything downstream relies on it.
- **Bring your own providers:** declare them under `profiles` in `~/.baton/config.yaml` — HTTP endpoints (`http_openai_image`, `http_generic`), local CLIs (`cli`), or built-in `agy` image generation (`agy_image`, Nano-Banana). Older configs without `profiles` keep working unchanged.

</details>

<details>
<summary><b>Quota recovery (circuit breaker)</b></summary>

- **Real reset times:** parses messages like `try again in 23 minutes`, `resets at 4:19 PM`, `Retry-After: 1800`, `将于 16:19 重置`. If no time is given, a short soft cooldown (15 min, exponential back-off) is used — never a blind 5-hour ban.
- **Zero-token checks:** startup and `baton pool` only read stored state.
- **Probe before downgrade:** if the replacement also runs out, Baton first sends a tiny probe to previously cooled, stronger models; if they've recovered, they take over again instead of falling back to a weaker model.

</details>

<details>
<summary><b>One naming scheme for every model & thinking level</b></summary>

Each vendor names models and thinking levels differently. Baton shows every model as `harness / model` and uses four universal thinking levels, translated to whatever each CLI actually supports:

| You say | DSH NEXT | Codex | Claude Code | Antigravity (`agy`) | Fixed-effort CLIs |
| --- | --- | --- | --- | --- | --- |
| `fast` | `low` | `low` | `low` | `low` | — |
| `balanced` | `low` | `medium` | `medium` | `medium` | — |
| `deep` | `high` | `high` | `high` | `high` | — |
| `extreme` | `max` | `xhigh` | `max` | `xhigh` (Neon/Helium/Hydrogen) | — |

Automatic failover never picks `extreme` on its own. Unsupported levels are rejected with the valid options listed. Old short names (`dsh`, `dsh_pro`, `codex`, `neon`, `opus-5.5`, …) still work.

</details>

<details>
<summary><b>CLI compatibility (honest status)</b></summary>

| CLI | Headless invocation | Token & cache accounting | Status |
| --- | --- | --- | --- |
| DeepSeek DSH NEXT (V4.1-Flash / V4-Pro) | `--profile headless --patch <self-contained profile> --approval-policy never --json -` | ✅ measured | **Live-verified** |
| OpenAI Codex CLI | `codex exec [-m <model>] -c model_reasoning_effort=<e> --ephemeral --json -s <sandbox> -` | ✅ measured | **Live-verified** |
| Google Antigravity CLI (`agy`) | `agy --input-format stream-json --output-format stream-json --model <id>-<effort> --effort <e> --mode <plan\|auto>` | ✅ measured | **Live-verified** |
| Claude Code CLI | `claude -p --output-format json --permission-mode <acceptEdits\|plan>` | ✅ parsed | Flag-aligned & unit-tested |
| Gemini CLI (API key / Vertex) | `gemini -p "" --output-format json [--yolo]` | ✅ parsed | Flag-aligned & unit-tested |
| Qwen Code | `qwen -p "" --output-format json [--yolo]` | ✅ parsed | Flag-aligned & unit-tested |
| Kimi Code CLI | `kimi --print --output-format stream-json [--auto]` | JSONL / estimate fallback | Flag-aligned & unit-tested |

**Live-verified** = exercised end-to-end against the real binary with measured tokens. **Flag-aligned & unit-tested** = matches the vendor's documented headless flags and is covered by tests, but not yet run end-to-end. Estimated numbers are always labeled as estimates in reports.

</details>

<details>
<summary><b>Reliability details</b></summary>

- `--keep-wip` commits unfinished edits as a savepoint during handoff; `--clean-rollback` discards them; `--timeout` bounds the wait.
- `baton resume` recovers crashed runs: skips live workers, preserves interrupted files, rolls back unfinished merge trials, cleans stale locks; `--root-agent` swaps the lead.
- To continue in a different host, check `root_agent` in `baton report --repo . --json`. From the incoming host run `baton resume --repo . --run-id <id> --root-agent antigravity --expect-root codex` to transfer the existing tree to agy Gemini. The default is `MANUAL_HANDOFF`. Use `--reason QUOTA_EXHAUSTED` for a confirmed quota failure. Opening another chat alone does not change ownership.
- For `VERIFY_FAILED`, use `repairs` to fix only the scoped child checkout. From the repo run `baton merge --repo . --child <id> --retry-verify` to checkpoint edits and rerun all gates, counting the execution once. If the host cannot edit that checkout, use `delegate_repair` to start a new attempt inside the child and merge normally after `READY_TO_MERGE`. Both executions remain metered.
- DSH accept `spawn --context-budget 24000`. A tool step exceeding this input limit including cache stops the worker and preserves its checkout. The default is unlimited. Check `usage_warnings` in `report --json` for missing steps, conflicting usage and guard stops before using totals for billing.
- Transient network errors retry on the same model with jitter; quota/deprecated-model errors trigger failover.
- Windows: Job Object process-tree termination, short worktree paths for `MAX_PATH`, safe junction cleanup, UTF-8 everywhere, `GIT_TERMINAL_PROMPT=0` so no agent hangs on a Git prompt.

</details>

<details>
<summary><b>Full command reference</b></summary>

| Command | Purpose |
| --- | --- |
| `baton chat` | Interactive session in one terminal (auto Git init, auto-detects AIs, live failover) |
| `baton run "<task>"` | One-shot task with a final report |
| `baton pool [--modality all] [--probe] [--reset] [--json]` | Show / probe / reset the AI pool (add `--modality all` for code + media providers) |
| `baton generate --modality image\|video\|audio --out <path> "<prompt>"` | Generate a media asset with the best available provider |
| `baton verify-asset <file>` | Verify a generated asset's real format, size and dimensions |
| `baton setup [--install-mcp]` | Detect CLIs, write `~/.baton/config.yaml`, optionally register MCP |
| `baton demo` · `baton serve` | Zero-key demo · local dashboard |
| `baton mcp --repo .` | MCP server for IDE chats |
| `baton init-run` · `spawn` · `merge` · `handoff` · `resume` · `finalize` | Low-level orchestration primitives |
| `baton report` · `tree` · `metrics` | Progress, token ledger, efficiency trend |
| `baton prune` · `escalate` · `config` · `doctor` · `session` | Control, escalation, configuration, diagnostics |

Run `baton --help` for every flag.

</details>

---

## Acknowledgments

Baton builds on ideas from [`awslabs/cli-agent-orchestrator`](https://github.com/awslabs/cli-agent-orchestrator) (MCP orchestration, multi-CLI hub), [`smtg-ai/claude-squad`](https://github.com/smtg-ai/claude-squad) (worktree isolation), [`BloopAI/vibe-kanban`](https://github.com/BloopAI/vibe-kanban) (human-in-the-loop review), and the open [`kimi-code`](https://github.com/MoonshotAI/kimi-code) / [`qwen-code`](https://github.com/qwenLM/qwen-code) CLIs. Thank you.

Baton was also dogfooded and co-built using its own multi-CLI workflow across **GPT (OpenAI Codex)**, **Gemini (Google Antigravity)**, **DeepSeek (DSH NEXT)**, and **Claude** — including live quota-wall handoffs during development.

## License

**MIT** © 2026 Baton Contributors. See [LICENSE](LICENSE).

⭐ If Baton saved you from a usage-limit wall, a star helps others find it.
