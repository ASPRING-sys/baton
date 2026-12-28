[Baton](../../README.md) · [简体中文](../zh-CN/registry.md)

# Model and harness registry

Use `baton pool --json` to see the installed profiles. Each ID identifies a harness and a model. A [bundled registry](../../src/baton/registry.json) provides the defaults. Add your entries to one `profiles` mapping in `~/.baton/config.yaml`.

## Upgrade a built-in model

Add a new ID to `profiles` in `~/.baton/config.yaml`. Point `replaces` at the original bundled ID. Substitute a model your CLI accepts for the example name.

```yaml
profiles:
  agy/next-model:
    replaces: agy/gemini-4-neon
    model_format: "{model}"
```

The new ID applies to default invocations, quota probes and takeover. Omit `model_format` to inherit the original effort suffix. You can also override `model`, `tier`, `billing`, `quota_group`, `capabilities` and `weights`. Keep the original `replaces` reference on subsequent upgrades. Omit it to register both versions side by side.

Native bindings load at process start. Restart long-running daemon and MCP processes, then check `profile_id` and `provider_model_arg` with `baton pool --json`. Historical IDs remain intact. Native overrides support agy, Codex and DSH. Use a command entry for other tools. Protocol changes can still require adapter work.

## Register models and tools in one table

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

## Thinking effort

Each vendor names models and thinking levels differently. Baton shows every model as `harness / model` and uses four universal thinking levels, translated to whatever each CLI actually supports:

| You say | DSH NEXT | Codex | Claude Code | Antigravity (`agy`) | Fixed-effort CLIs |
| --- | --- | --- | --- | --- | --- |
| `fast` | `low` | `low` | `low` | `low` | — |
| `balanced` | `low` | `medium` | `medium` | `medium` | — |
| `deep` | `high` | `high` | `high` | `high` | — |
| `extreme` | `max` | `xhigh` | `max` | `xhigh` (Neon/Helium/Hydrogen) | — |

Automatic failover never picks `extreme` on its own. Unsupported levels are rejected with the valid options listed. Old short names (`dsh`, `dsh_pro`, `codex`, `neon`, `opus-5.5`, …) still work.

## CLI compatibility

This table records the configurations tested during development. Check the active registry for current model names and flags.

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
