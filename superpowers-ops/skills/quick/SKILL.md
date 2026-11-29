---
name: quick
description: Make a small, fully specified edit by the quick lane, with no brainstorming, plan, tracker item or subagent review.
argument-hint: "<what to change>"
disable-model-invocation: true
model: sonnet
effort: low
---

The user chose the quick lane for this request (rule: `superpowers-ops:dev-process` → Quick lane):

$ARGUMENTS

1. Check the request against «A change is quick when all of these hold» in that skill. If it hits an exclusion, say
   which one in one line and go on with the normal process instead.
2. First line: «Быстрая правка: <что меняю>» or its equivalent in the user's language (for example «Quick edit: <what
   changes>»). If the edit has code, do not ask about TDD: add
   «С TDD» or «Без TDD» with the reason, chosen by `superpowers-ops:dev-process` → TDD by kind of work. Text or
   settings only: no mode.
3. With «С TDD», write the failing test first and watch it fail. Make the change. No brainstorming, no plan, no
   worktree, no tracker item, no subagent review: read your own diff.
4. Code: a test of what changed, run with only its suites (the project's test runner with a filter, or the one test
   file). Text or settings: no test, the one check of `superpowers-ops:dev-process` → What gets a test.
5. Commit by path, one commit with a conventional subject; do not push.
6. If it grows past two files or a design choice appears, stop, say so in one line and switch to the normal process.

Report in two lines: what changed, and the commit. Nothing more.
