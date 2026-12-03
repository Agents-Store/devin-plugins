---
name: examples
description: >
  Worked walkthroughs of the skillhub-ops plugin with demo data: first setup of a machine, publishing a
  skill to the shared shelf, improving a skill once and updating it in every project, and handling a
  client-name refusal or a local-changes conflict. Use when the user asks for "an example of publishing
  a skill", "show me how the skill library works step by step", "walk me through the sync", or «покажи
  пример, как залить skill в библиотеку», «пример обновления skill во всех проектах».
---

# skillhub-ops examples

All names are demo data: shelves `library` and `acme-corp`, project `demo-project`, registry `https://skills.example.com`.

| Scenario | What it shows | Reference |
|---|---|---|
| First setup | A new machine: CLI, config, key, `whoami` | [`first-setup.md`](references/scenarios/first-setup.md) |
| Publish to the shared shelf | Dry run, the plan, `--yes`, rollback | [`publish-shared-skill.md`](references/scenarios/publish-shared-skill.md) |
| Improve once, update everywhere | A new version, two projects, one pinned | [`improve-once-update-everywhere.md`](references/scenarios/improve-once-update-everywhere.md) |
| When the script says no | Client-name guard (exit 3), local changes, an own skill with the same name | [`when-the-script-refuses.md`](references/scenarios/when-the-script-refuses.md) |

Each walkthrough shows the command the user types, the part of the output that matters and what the agent says next. The commands are always dry runs first.
