---
name: examples
description: >
  This skill should be used when the user asks for an "example of the dev process", "walk me through the process on a
  real case", "show me how TDD choice and reviews work in practice", "example of a quick edit", "what does the
  Testing: line in a plan look like", "пример процесса разработки", "покажи на примере, как выбирается TDD и сколько
  ревью", "пример быстрой правки", or wants to see worked scenarios of the superpowers-ops rules before using them.
---

# Examples — the development process on real cases

Four short walkthroughs of the rules in `superpowers-ops:dev-process`. Every project, file and name in them is made up
(`demo-shop`, `Acme Corp`).

## Available Scenarios

| Scenario | What it shows | Reference |
|----------|---------------|-----------|
| **A layout change in three tasks** | No TDD, `Testing: no TDD`, one review of the whole branch at the end | [references/scenarios/layout-change.md](references/scenarios/layout-change.md) |
| **A bug fix in discount logic** | TDD without asking, only the tests of the change, one whole run at the end | [references/scenarios/bug-fix-tdd.md](references/scenarios/bug-fix-tdd.md) |
| **A risky change: a migration** | Risk beats size: every task reviewed, one re-review after a Critical finding | [references/scenarios/risky-migration.md](references/scenarios/risky-migration.md) |
| **A quick edit** | The first line, the mode named, no plan, commit by path | [references/scenarios/quick-edit.md](references/scenarios/quick-edit.md) |

## Reading the pattern

| Question | Answer in every scenario |
|----------|--------------------------|
| Does the agent ask about TDD? | No: it names the mode and the reason in one line |
| Which tests run while working? | Only the suites of what changed |
| When does the whole suite run? | Once, at the end of the whole work |
| Who reviews? | `superpowers-ops:code-reviewer`, on `opus` |
| Whose rule wins when they differ? | The project's own testing or review rule |
