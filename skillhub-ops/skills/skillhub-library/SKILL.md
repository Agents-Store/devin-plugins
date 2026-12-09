---
name: skillhub-library
description: >
  Operate a SkillHub skills registry with the agents-store CLI: publish a skill from any project folder,
  keep every project in sync with the library, add a library skill to a project, pin a version, give a
  person a read-only key, and check what is installed and what can be updated. Use when the user asks to
  "publish this skill", "push the skill to the library", "update the skill in all projects", "add a skill
  from the library", "which skills are installed", "give a colleague a key to the library", "what is on the
  shared shelf", "pin a skill version", or mentions a shelf, the skills repository or agents-store.
  Russian examples: «залей skill», «залей skill в библиотеку», «обнови skill во всех проектах»,
  «полка», «ключ библиотеки», «добавь skill из библиотеки в проект».
---

# SkillHub library

A SkillHub registry stores skills (folders with a `SKILL.md`) that many projects install. The default registry is the AGENTS.STORE library at https://skills.agents.store; a team can run its own. The `agents-store` CLI (npm package `agents-store`) installs and updates skills. This plugin adds the safe workflows around it: publishing through git, syncing projects from a list file, and a status report.

## The five concepts

| Concept | What it is |
|---|---|
| **Shelf** | A namespace of the registry with its own member list. One shared shelf holds what everyone may use; one shelf per client holds that client's skills. A skill is addressed as `<shelf>/<skill>`. |
| **Key** | An API token (`sk_...`) that carries its account's rights. It is issued at `<registry>/dashboard/tokens`, stored with `agents-store auth set <key> --registry <registry>` and can be read-only. Do not use `agents-store login`: in 0.2.0 its device flow can hang when no token is stored. A read-only key installs and updates skills but cannot publish. |
| **Visibility** | Skills are published `namespace-only`: members of the shelf see them, anonymous visitors get 403. Nothing here makes a skill public. |
| **Version** | Every publish is a new version. A project either follows the latest (`<shelf>/<skill>`) or pins one (`<shelf>/<skill>@<version>`). |
| **Skills repository** | A private git repository holding `shelves.json` (`{"shared": "...", "clients": [...]}`) and `skills/<shelf>/<skill>/`. It is the source of truth: a server timer publishes every **signed** change on its `main` to the registry. **Publishing = pushing a signed commit.** |
| **Signing key** | An SSH key whose public half is in the library's allowed-signers list. The publish signs its commit with it; the library publishes only commits signed by such a key, so anyone who can merely push to the repository cannot publish code into every project. Set as `signingKey` in the machine config. |

## Files and where they live

- Machine config `~/.config/agents-store/skillhub.json` (override the path with `SKILLHUB_CONFIG`): `registry`, `skillsRepo`, `checkout` and the optional `signingKey` (the path of an SSH key). Written by `/skillhub-ops:setup`. No repository URL is built into the plugin.
- Project list `<project>/.agents-store-skills.json`: `{"skills": ["<shelf>/<skill>", "<shelf>/<skill>@<version>"]}`. Commit it; it is how a project says what it uses.
- Installed skills `<project>/.claude/skills/<skill>/`. The CLI writes a marker `.skillhub/metadata.json` into each one. **A folder without the marker is the project's own skill and is never touched.**

## Commands

| Command | Use |
|---|---|
| `/skillhub-ops:setup` | First run on a machine: CLI, config, the signing key (reported, never created), how to store a key, `whoami` |
| `/skillhub-ops:publish <skill-dir>` | Copy a skill into the skills repository, commit (signed), push |
| `/skillhub-ops:sync` | Install and update the project's listed skills, showing what each update changes |
| `/skillhub-ops:add <shelf>/<skill>[@version]` | Add an entry to the list and sync |
| `/skillhub-ops:status` | Read-only report |

Every writer is a dry run first: it prints the plan (`TARGET`, `PRECHECK`, `CHANGE`, `BACKUP`, `IMPACT`, `VALIDATE`, `ROLLBACK`, `APPLY`) and changes nothing until it is re-run with `--yes`. Show the plan to the user and apply only after their yes.

## Workflows

**Publish from any project folder.** The skill lives in the project it was written in (for example `.claude/skills/<name>/`). Run `/skillhub-ops:publish .claude/skills/<name>` (dry run), read the plan, then `--yes`. The script clones or fast-forwards the checkout (that happens locally even in a dry run), validates the skill, lists the file names it will add, change or delete, copies it to `skills/<shelf>/<name>/`, commits `feat(skills): <shelf>/<name>` signed with the `signingKey` of the config, verifies that signature against the key's public half, and pushes `HEAD:main`. Without a usable `signingKey`, `--yes` refuses before it touches anything and prints how to create one (`ssh-keygen -t ed25519 -f <path> -C <label>`); the dry run still works and says so. The registry shows the new version within a few minutes. A publish replaces the folder wholesale: when someone committed to it after your copy was installed, the PRECHECK warns "you are replacing someone's newer change" and `--yes` needs `--overwrite-newer`. Git keeps the history, so the old state can be restored, but git does not stop the overwrite.

**Improve once, updated everywhere.** Edit the skill, publish it (a new version), then run `/skillhub-ops:sync` in each project that follows the latest. The dry run shows what the new version changes (files added, removed, changed, and a diff) when a key is available: read it before saying yes. Projects that pin a version stay on it until the pin is changed with `/skillhub-ops:add <shelf>/<skill>@<new-version>`.

**Local edits inside a project.** One rule for every replace: the sync replaces an installed folder only when its files still match the hashes in its marker (`.skillhub/metadata.json`). An edited folder is blocked with "local changes — publish them or re-run with --force", whether the cause is an update, a pin that moved or a re-install. Publish the edit first so everyone gets it, or replace it with the library version using `--force`. Never choose `--force` for the user.

**A skill that came with `git clone`.** The marker is committed with the project, but this machine's inventory does not know the skill, so `skill update` cannot work on it. If the files are unchanged the sync re-installs the skill (`add --force`, logged as "re-installed: not in this machine's inventory"); if they were edited it is blocked as above.

**Give a person a read-only key.** A key carries the rights of the account that issued it, so access is decided by the shelf's member list, not by the key text. Add the person's account to the shelf as a member (or give the shelf a read-only role where the registry offers one). The person then opens `<registry>/dashboard/tokens`, issues a key there (read-only when the dashboard offers the choice), stores it with `agents-store auth set <key> --registry <registry>` in their own terminal and runs `/skillhub-ops:setup`. They can run `/skillhub-ops:add` and `/skillhub-ops:sync`, but not publish. Never ask for a key in chat and never write one into a file of a project.

**What is public and what is not.** Published skills are `namespace-only`. Anonymous visitors get 403, shelf members read. The skills repository is private. The shared shelf is for skills that mention no client: the publish script stops with exit 3 when a skill for the shared shelf names a client shelf, unless `--allow-client-names` is passed on purpose. That guard is a text check (whole words, case-insensitive, text files only): it catches slips, it is not a security boundary. The publish also refuses secret-looking files (`.env*` other than `.env.example`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `*.p12`, `node_modules/`, `.DS_Store`) unless `--allow-files` is passed.

**Where versions live.** In the registry (each publish is a version), in the marker of each installed skill (`.skillhub/metadata.json`, field `version`) and in the git history of the skills repository (one commit per publish). `/skillhub-ops:status` compares the installed version with the registry.

## Security notes

- A skill is instructions the agent follows, and a sync can change them. The sync dry run previews every update (version, files, diff) in a private temporary folder, never in the project and without touching this machine's CLI inventory; the `--yes` run prints the same for what it installed. Show the user that preview; the diff is capped and can hide later files (the lists of files, executables and scripts are complete), so for anything that matters have them read the downloaded files too, before the yes.
- The signing key is the publish's proof of origin. It is created by the user with `ssh-keygen`, never by these scripts; the private half is never printed, copied or put into a project. The public line (`<label> namespaces="git" <public key>`) is what the library administrator adds to the allowed-signers list.
- A key never goes into a command argument of these scripts (the registry is always `https://`, because the key is sent to it), a chat message, a commit or a project file. Scripts mask anything shaped like `sk_...` and credentials inside URLs in what they print.
- Install a skill only from a shelf you trust: a skill is instructions your agent follows. Read a new skill's `SKILL.md` before the first sync into a project.
- The CLI is run with no stdin, so it cannot prompt for or read anything from the session.
- A version in the list is validated (`^[0-9A-Za-z][0-9A-Za-z._-]*$`), so an entry cannot smuggle a flag into the CLI call.

## References

- [`references/workflows.md`](references/workflows.md) - step-by-step recipes and exit codes of the scripts.
- [`references/files-and-formats.md`](references/files-and-formats.md) - the config, the list file, `shelves.json` and the marker.
- [`references/troubleshooting.md`](references/troubleshooting.md) - symptom to cause.

For worked walkthroughs with demo data see the `examples` skill of this plugin.
