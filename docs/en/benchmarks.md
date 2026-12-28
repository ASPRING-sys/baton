[Baton](../../README.md) · [简体中文](../zh-CN/benchmarks.md)

# Measured runs

## Three-module comparison

Both runs used the same task, lead model and 18 hidden acceptance tests. Each configuration ran once.

| Metric | Single agent | Baton | Change |
| --- | ---: | ---: | ---: |
| Tests passed | 18/18 | 18/18 | same pass count |
| Time | 94.0 s | 72.4 s | **23% less time** |
| Lead-model tokens observed | 185,037 tok | 52,870 tok | **71% less** |
| Total tokens | 185,037 | 170,362 | 8% less |
| Uncached start-up input | 5,136 | 14,699 | ⚠️ higher (orchestration overhead) |

Observed lead-model tokens fell by 71% (not subscription quota or cost), while total tokens fell by 8%. The higher uncached input shows part of the coordination overhead. These single-run figures do not establish a typical quota or cost reduction.

## Quota handoff during an SQL engine task

Codex started an in-memory SQL engine with about 10% of its reported quota left. It wrote 1,905 lines and 54 tests before reaching the limit. With monitoring configured and an eligible successor available, DeepSeek picked up 1,327 lines of unfinished work. The final checkout contained 4,089 lines in 13 files and passed all 101 tests. This separate run also exposed three Baton bugs that were subsequently fixed.

## Measure your own project

Use the same revision, acceptance tests and lead model. Record elapsed time, cache reads and per-model totals with `baton report`. Check whether the report includes Root usage before comparing totals. See [cost estimates](configuration.md).
