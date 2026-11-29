---
name: dev-process
description: >
  This skill should be used when planning or doing development work with the superpowers skills and the question is
  how to run it: whether to use TDD, how many code reviews, whether to dispatch subagents, which tests to run now,
  when to run the whole suite, whether a change is small enough for the quick lane, or which model a subagent runs on.
  Also on "should I write a test for this", "do we need a review", "how many reviews", "run the full test suite now",
  "which tests should I run", "нужен ли TDD", "сколько ревью", "какие тесты запускать", "когда гонять все тесты",
  "это быстрая правка или нет".
---

# Development process on top of superpowers

Rules for how a piece of development work is run: which tests, how many reviews, when to skip the ceremony.
Decide by these rules without asking the user. **A project's own testing, review or process rule always wins over this
skill**, and project instructions win over the superpowers skills (`superpowers:using-superpowers` → User
Instructions). Where a skill says «run the full suite», it means the suites of the task at hand; see
[Which tests run when](#which-tests-run-when).

## TDD by kind of work — do not ask

| Work | Mode |
|---|---|
| A bug fix, business logic, and all risky work (the list under [Reviews](#reviews-by-size-and-risk)) | TDD |
| Layout, any other code (scripts, glue, integrations without business logic) | no TDD |
| No code (a skill, a command, a rule, a doc, a plugin to enable, a setting) | no test, the one check of [What gets a test](#what-gets-a-test) |

- **Say it, do not ask:** one line before the implementation with the mode and the reason («No TDD: layout»). The user
  may change it; their own «with TDD» or «without TDD» wins over the table.
- **Plan header:** `Testing: TDD`, `Testing: no TDD` or `Testing: mixed`. With `mixed` every task takes its mode from
  the table and names it. A mode already written there stays.
- **TDD:** follow superpowers as is: the failing test first, watch it fail, then the code.
- **No TDD:** do not load `superpowers:test-driven-development`, even where a skill requires it. The plan has no
  failing-test steps; each task ends with a verification command and its expected output. Code still gets its test
  after the change, one that can fail (see [What gets a test](#what-gets-a-test)). Every implementer brief carries the
  `Testing:` line of its own task.

## What gets a test

- **Code gets a test:** a script, a hook, application code. Written after the code in no-TDD mode, first in TDD mode.
  The test must be able to fail: prove it with a mutant (break the code or a fixture on purpose and watch the test go
  red), then restore.
- **Text and settings get no test, one check instead,** done once and named in the report:
  - a skill or a command: one trial run on a real case, read-only where it could write;
  - a plugin enabled or installed: it installs and its skills or commands show up;
  - a setting: the thing it switches on works once (a hook fires, a permission stops asking);
  - a rule, a doc, a comment: nothing beyond the suites that read the file.
- **A test that only finds a line in a file is not a test:** it proves the source is the source. Test what a script or
  hook does: its output, exit code, side effect (`superpowers:test-driven-development` → testing anti-patterns).
- **No test for a change that cannot break one:** a change to docs, comments or rule text needs only the suites that
  read those files, or none.

## Which tests run when

- **While working,** after each change run **only the suites that cover it**: the suite of the code you changed, the
  suite you added, and the suites of whatever calls or imports it. Use your test runner's filter, or run the one file.
  Find the callers first: `grep` for the module or script name in the code and in the tests.
- **A test still has to be able to fail.** Targeted does not mean weaker.
- **Subagents get the same instruction:** a task brief names the suites of that task and says «no full run».
- **A reviewer does not re-run the suites the implementer ran.** It reads the code and the reported results, and runs
  one focused test or mutant only when the code raises a specific doubt that no reported run answers.
- **At the end of the whole work,** once, when every task is done and before the pull request or the push: the full
  run of the project's tests, plus the full suite of each package the work changed. A failure that also fails on the
  plain base branch is not this work's: name it in the report; it does not block.

Where a superpowers prompt says «run the full suite» (the implementer before its commit, the end-of-task run of
`superpowers:executing-plans`), it means the suites of that task. Only
`superpowers:finishing-a-development-branch`, or the end of the work, runs everything.

## Reviews: by size and risk

| Work | Runs | Review |
|---|---|---|
| A quick edit (see [Quick lane](#quick-lane)), never a risky one | directly | none: read your own diff |
| Up to 8 tasks, nothing risky | inline, `superpowers:executing-plans` | one, of the whole branch, at the end |
| More than 8 tasks, or anything risky | `superpowers:subagent-driven-development` | every task, and the whole branch at the end |

- **Risky:** money and payments, access rights and sign-in, database migrations, personal data, secrets, guard hooks.
  Risk wins over size: a small risky edit takes the normal process.
- **Re-review only after a Critical finding** (the reviewer's grade or your own re-grade, either is enough), at most
  one per task and one after the final review. Check every other fix yourself: read its diff and the output of its
  tests. This replaces the five-round fix loop of `superpowers:subagent-driven-development`; in
  `superpowers:executing-plans` it allows one re-review after a Critical finding.
- **A Critical finding still open, or new, after the re-review:** fix it yourself in the main session, with a test that
  reproduces it. If it still fails, stop and ask the user. Work with an open Critical finding is never done.
- **Every review runs as the `superpowers-ops:code-reviewer` agent** (model `opus` by its definition), with the prompt of
  the superpowers review template. Never as `general-purpose`, even where a template says so: that one runs on the
  default subagent model.

## Quick lane

A small, fully specified change skips the ceremony and keeps its safety floor.

**A change is quick when all of these hold:**

- one or two files, about a hundred changed lines at most;
- the request says what to do: there is no approach to choose and no design question open;
- it is not risky: no money or payments, access rights or sign-in, personal data;
- it touches none of these: a deploy or a push to the main branch, env or secrets, a guard hook, permissions or
  settings, a CI workflow, a database migration, a write to an external system.

**Who chooses:** the agent, by the list above; its first line says so: «Быстрая правка: <что меняю>» or its
equivalent in the user's language (for example «Quick edit: <what changes>»). The user, by `/superpowers-ops:quick <what to do>` or a message that starts with «быстро:» or
«швидко:». The user's «полный процесс» («full process») turns it off. A request that hits the exclusion list stays in
the normal process even when the user asked for the quick lane: say in one line which exclusion and go on normally,
unless the user insists.

**It skips:** brainstorming, a plan, a worktree, a work item in a tracker, the subagent review (read your own diff
instead), and the long report.

**It keeps:** the TDD choice when the edit has code, without a question (the line «Быстрая правка» names the mode and
the reason); a test of what changed, one that can fail; for text and settings the one check instead of a test; a
commit, staged by path, no push unless asked; every guard of the project.

**When it stops being quick:** a third file, a design choice, an exclusion found mid-way, or a test that shows the
change is bigger. Stop, say so in one line, and switch to the normal process.

## Pace

- A small, fully specified change (one or two files, no design choice, nothing risky): the quick lane.
- Work of up to 8 tasks without risk runs inline (`superpowers:executing-plans`); larger or risky work through
  `superpowers:subagent-driven-development`.
- Plans are saved in the project's plans folder; each starts with its `Testing:` line.

## Which model a subagent runs on

The line: **everything simple runs on `sonnet`; everything that takes judgement (review, design, architecture) runs on
`opus`.**

| Task | Model |
|---|---|
| The main session, the controller | the session's own model |
| **Any review:** of one task, repeated, final of the whole branch | `opus`, agent `superpowers-ops:code-reviewer` |
| Architecture, design, decomposition; multi-file integration; debugging; work from a description, not from finished code | `opus`, led by the main session |
| Implementation from an approved detailed plan | `sonnet` |
| Mechanical work: one or two files, a full specification, transcribing finished code | `sonnet` |
| Reading, searching, summarising, running tests and lint, analysing logs | `sonnet` |

The fork is simple: does the subagent produce a judgement, or execute a decision already made? A review produces one,
so it gets `opus`. Design and hard debugging stay in the main session. Work from a detailed brief executes, so it gets
`sonnet`.

- Do not go below `sonnet`: the cheapest models regularly take two to three times more steps on multi-step work and
  cost more in total. The number of turns costs more than the price of a token.
- **Do not pass `model` in the Agent call.** A subagent with no model of its own runs on the session's model. To give
  every such agent `sonnet`, set `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` in the `env` block of the settings. A model named
  in an agent's own definition (the `opus` of `code-reviewer`) still wins over that variable, **as long as
  `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` is unset**. With FORCE set, the forced model overrides the one in an agent's
  definition and every review silently runs on it: do not set it. Without the variable, subagents run on the
  session's model.
- **A project's own agent files** (`.claude/agents/*.md`) set `model:` in their frontmatter: `sonnet` by default, and
  `opus` for any agent whose job is review or design. With `inherit` an agent takes the session's model.
- The bar for the result does not move with the model: tests must be able to fail, access stays where the project
  keeps it. If a `sonnet` subagent returns work that does not hold the bar, take the task into the main session
  instead of lowering the bar.

## The subagent brief

Every brief that runs things locally says: «no full run, run only the suites of this task»; names the task's
`Testing:` mode; and warns about a shared machine: kill only the processes you started, by the PID you recorded, never
by name (`pkill -f`); use your own `mktemp -d` and never remove a shared scratch root; point tests that write or link
files at a decoy inside your own temp directory, never at a real system file.

## Where the rules are repeated

- The `SessionStart` hook of this plugin puts a short summary of these rules into every session.
- The `PostToolUse` hook on `Skill` repeats the TDD, test and review rules right after a superpowers skill that starts
  implementation loads (`writing-plans`, `executing-plans`, `subagent-driven-development`,
  `test-driven-development`, `systematic-debugging`), the review rule after `requesting-code-review`, and the one
  whole test run after `finishing-a-development-branch`.
- The `UserPromptSubmit` hook adds the quick-lane rule next to a message that starts with «быстро» or «швидко».

See `superpowers-ops:examples` for worked scenarios.
