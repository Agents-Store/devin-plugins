# superpowers-ops (Devin plugin)

A development process on top of the superpowers plugin: TDD chosen by the kind of work without asking, reviews by size and risk, a re-review only after a Critical finding, the tests of what changed while working and the whole run once at the end, a quick lane for small edits, and a code-reviewer agent on `opus`. Adds a short summary of the rules to every session and reminds the rules right after a superpowers skill loads.

## Install

Copy this directory's contents into your Devin plugin directory. The manifest (`.devin-plugin/plugin.json`) is metadata only — Devin discovers `skills/` from disk, not from a manifest pointer.

## Skills (3)

- `dev-process` — This skill should be used when planning or doing development work with the superpowers skills and the question is how to run it: whether to use TDD, how many code reviews, whether to dispatch subagents, which tests to run now, when to run the whole suite, whether a change is small enough for the quick lane, or which model a subagent runs on. Also on "should I write a test for this", "do we need a review", "how many reviews", "run the full test suite now", "which tests should I run", "нужен ли TDD", "сколько ревью", "какие тесты запускать", "когда гонять все тесты", "это быстрая правка или нет".

- `examples` — This skill should be used when the user asks for an "example of the dev process", "walk me through the process on a real case", "show me how TDD choice and reviews work in practice", "example of a quick edit", "what does the Testing: line in a plan look like", "пример процесса разработки", "покажи на примере, как выбирается TDD и сколько ревью", "пример быстрой правки", or wants to see worked scenarios of the superpowers-ops rules before using them.

- `quick` — Make a small, fully specified edit by the quick lane, with no brainstorming, plan, tracker item or subagent review.

## Not carried over

- 1 agent(s) — Devin plugins do not support agents
- hooks — Devin plugins do not support hooks

## Source

Canonical: https://github.com/agents-store/claude-public-plugins/tree/main/plugins/superpowers-ops
