[Baton](../../README.md) · [简体中文](../zh-CN/configuration.md)

# Routing and usage

Baton reads machine-wide settings from `~/.baton/config.yaml`. Set `BATON_CONFIG_PATH` to select a different file. Check `baton config` and `baton doctor` before changing a shared machine.

## Routing strategy

The default `smart_hybrid` strategy prefers ready subscriptions for heavy tasks and DSH for bulk work. Use `baton config --routing-strategy subscription_first` to prefer subscriptions for leaf tasks too. An explicit `--heavy-model` or `--default-leaf` takes priority. Legacy configs cannot distinguish a manually selected DSH default from a generated one. To keep those pins, run `baton config --heavy-model dsh/deepseek-v4-pro --default-leaf dsh` once after upgrading. Use `baton config --heavy-model auto --default-leaf auto` to clear both pins.

Use `preserve_flagship` to prefer the configured heavy and leaf defaults. Disable Codex with `baton config --disable-codex`. The [registry guide](registry.md) covers new CLI entries and model upgrades.

## Cooldown and probes

- **Real reset times:** parses messages like `try again in 23 minutes`, `resets at 4:19 PM`, `Retry-After: 1800`, `将于 16:19 重置`. If no time is given, a short soft cooldown (15 min, exponential back-off) is used — never a blind 5-hour ban.
- **Zero-token checks:** startup and `baton pool` only read stored state.
- **Probe before downgrade:** if the replacement also runs out, Baton first sends a tiny probe to previously cooled, stronger models; if they've recovered, they take over again instead of falling back to a weaker model.

An explicit `baton pool --probe` can send inference requests on supported CLIs. A model without a probe can return after cooldown and prove availability on its next task.

## Usage and cost estimates

`baton report` includes each execution attempt and lists unclassified pre-handoff usage separately. Incompatible or incomplete cache counters make the hit rate unavailable. Merged nodes with at least 100 inserted plus deleted lines receive a non-blocking review suggestion. Adjust the threshold with `--review-lines 200`.

`baton report` shows per-model cache reads separately from fresh input. You can optionally pass `baton report --rates rates.json` with a JSON rates file such as `{"dsh/deepseek-v4-pro":{"input":1,"cached_input":0.1,"output":2}}`. These numbers are illustrative USD per million tokens, not built-in prices. Unknown rates or usage incompatible with the cache counters yield no cost estimate.

- DSH accept `spawn --context-budget 24000`. A tool step exceeding this input limit including cache stops the worker and preserves its checkout. The default is unlimited. Check `usage_warnings` in `report --json` for missing steps, conflicting usage and guard stops before using totals for billing.
