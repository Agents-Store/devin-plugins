# skillhub-ops (Devin plugin)

Operate a SkillHub skills registry with the agents-store CLI: publish a skill from any project folder through the skills repository, keep every project in sync with the library, add a library skill to a project, give a person a read-only key, and check what is installed and what can be updated.

## Install

Copy this directory's contents into your Devin plugin directory. The manifest (`.devin-plugin/plugin.json`) is metadata only — Devin discovers `skills/` from disk, not from a manifest pointer.

## Skills (2)

- `examples` — Worked walkthroughs of the skillhub-ops plugin with demo data: first setup of a machine, publishing a skill to the shared shelf, improving a skill once and updating it in every project, and handling a client-name refusal or a local-changes conflict. Use when the user asks for "an example of publishing a skill", "show me how the skill library works step by step", "walk me through the sync", or «покажи пример, как залить skill в библиотеку», «пример обновления skill во всех проектах».

- `skillhub-library` — Operate a SkillHub skills registry with the agents-store CLI: publish a skill from any project folder, keep every project in sync with the library, add a library skill to a project, pin a version, give a person a read-only key, and check what is installed and what can be updated. Use when the user asks to "publish this skill", "push the skill to the library", "update the skill in all projects", "add a skill from the library", "which skills are installed", "give a colleague a key to the library", "what is on the shared shelf", "pin a skill version", or mentions a shelf, the skills repository or agents-store. Russian examples: «залей skill», «залей skill в библиотеку», «обнови skill во всех проектах», «полка», «ключ библиотеки», «добавь skill из библиотеки в проект».


## Not carried over

- 5 command(s) — Devin plugins do not support commands

## Source

Canonical: https://github.com/agents-store/claude-public-plugins/tree/main/plugins/skillhub-ops
